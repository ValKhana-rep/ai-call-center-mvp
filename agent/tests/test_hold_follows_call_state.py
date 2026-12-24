"""The state table decides the AI's hold: a staff member who joins and leaves before the handover
is complete does not give the AI its voice back while the caller waits for the next one.

The rig of ``test_held_ai_floor`` (the real entrypoint, ``AgentSession``, ``RoomIO``,
``ConversationHold``, ``CallSupervisor`` and its room adapter) with the handoff enabled, so the
real ``HandoffRuntime`` watches the same room and talks to the synthetic server. A staff
microphone exists only while the server's permission allows it, and a removed person leaves.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from livekit import rtc

from receptionist import agent, call_state
from receptionist import call_contract as cc
from receptionist.config import ApiCredential, HandoffSettings
from receptionist.handoff import (
    COMPLETE_METHOD,
    STATUS_INSTRUCTIONS,
    ConversationHold,
    HandoffRuntime,
    guard_notify,
    server_order,
)
from receptionist.secrets import Secret
from tests.contract_fake import FakeSite
from tests.fake_realtime import _audio_frame
from tests.grant_support import past_the_hold_limit
from tests.handoff_support import (
    OTHER_STAFF,
    STAFF_USER,
    FakeMinter,
    add_staff,
    live_mic,
    release_grant,
    request_grant,
)
from tests.test_held_ai_floor import Rig, _person, _until

HOLD_S = 0.2  # the live audio before ``handoff.complete``: time to leave in between


class StaffRig(Rig):
    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        site: FakeSite,
        credential: ApiCredential,
        trusted_credential: ApiCredential,
    ) -> None:
        super().__init__(monkeypatch, site, credential, trusted_credential)
        self.site = site
        self.handoff: Any = None
        self.clients: list[Any] = []
        self.releases = 0  # those that ended a hold
        self.told: list[tuple[str, bool, str]] = []  # note, AI held, state
        self.connections = 0
        self.token = ""
        self.ticket = ""
        self.failing_grants = False
        self.silent_frames = 0  # given to the track up to the last look at the silence
        add_staff(site, STAFF_USER, OTHER_STAFF)
        rig = self
        entry: Any = agent  # with the rig's stand-ins
        settings = entry.load_settings()
        settings.handoff = HandoffSettings("127.0.0.1", 0, (), Secret("k"), Secret("s"))
        client = entry.FrappeClient

        class Hold(ConversationHold):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                rig.hold = self

            def release(self) -> None:
                before = self.held
                super().release()
                rig.releases += before and not self.held

        class Runtime(HandoffRuntime):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(
                    *args,
                    **kwargs,
                    hold_seconds=HOLD_S,
                    retry_seconds=0.0,
                    expiry_poll_seconds=0.02,
                    clock=lambda: site.now,
                )
                rig.handoff = self

        def new_client(*args: Any, **kwargs: Any) -> Any:
            self.clients.append(client(*args, **kwargs))
            return self.clients[-1]

        def guarded(hold: ConversationHold, notify: Callable[[str], None]) -> Callable[[str], None]:
            def tell(text: str) -> None:
                self.told.append((text, hold.held, self.state))
                notify(text)

            return guard_notify(hold, tell)

        async def no_listener(*_args: Any, **_kwargs: Any) -> None:
            return None

        for name, value in {
            "ConversationHold": Hold,
            "HandoffRuntime": Runtime,
            "FrappeClient": new_client,
            "guard_notify": guarded,
            "livekit_minter": lambda settings: FakeMinter(),
            "acquire_handoff_endpoint": no_listener,
        }.items():
            monkeypatch.setattr(agent, name, value)
        monkeypatch.setattr("receptionist.supervisor.RELEASE_RETRY_PAUSE_S", 0.05)
        self.job.api.room.remove_participant.side_effect = self._removed

    async def _permission(self, request: Any) -> None:
        if request.permission.can_publish and self.failing_grants:
            raise RuntimeError("synthetic: not granted")
        await super()._permission(request)
        person = self.room.remote_participants.get(request.identity)
        if person is None:
            return
        if request.permission.can_publish:
            person.track_publications["TR_mic"] = live_mic()
            self.room.emit("track_subscribed", None, None, person)
        elif person.track_publications.pop("TR_mic", None):
            self.room.emit("track_unpublished", None, person)

    async def _removed(self, request: Any) -> None:
        if request.identity in self.room.remote_participants:
            asyncio.get_running_loop().call_soon(self.leave, request.identity)

    # -- the staff -----------------------------------------------------------------------------

    async def up(self) -> None:
        await super().up()
        await _until(lambda: self.handoff)

    async def escalate(self, row: str = "T32") -> None:
        """The committed escalation and its ticket, then the table's hold."""
        outcome = await self.clients[0].call(
            "ticket.escalate", {"request_type": "warm_transfer", "summary": "Caller wants a person"}
        )
        self.ticket = str(outcome.data["ticket_id"])
        order = server_order(outcome.operation_id, outcome.data)
        self.handoff._warm_tickets().add(self.ticket, order)
        await super().escalate(row)

    async def staff_present(self, identity: str = STAFF_USER) -> None:
        """A grant is taken and the person joins, with no microphone yet."""
        if self.token:
            release_grant(self.site, self.token)
        self.token = await request_grant(self.site, self.ticket, identity)
        assert await self.handoff.present(self.token) is not None
        self.connect(identity)

    def connect(self, identity: str) -> None:
        self.connections += 1
        person = _person(identity)
        person.sid = f"PA_{identity}_{self.connections}"
        self.room.remote_participants[identity] = person
        self.room.emit("participant_connected", person)

    async def speaking(self, identity: str = STAFF_USER) -> None:
        """Up to the live staff microphone and the runtime's own hold."""
        granted = self.events.count("grant")
        await self.staff_present(identity)
        await _until(lambda: self.events.count("grant") > granted or self.sup.machine.ended)
        assert self.sup.machine.ctx.end_reason is None
        assert self.handoff._held

    def leave(self, identity: str = STAFF_USER, reason: Any = None) -> None:
        person = self.room.remote_participants.pop(identity, None)
        if person is not None:
            person.disconnect_reason = reason or rtc.DisconnectReason.CLIENT_INITIATED
            self.room.emit("participant_disconnected", person)

    def mute(self, muted: bool, identity: str = STAFF_USER) -> None:
        person = self.room.remote_participants[identity]
        person.track_publications["TR_mic"].muted = muted
        self.room.emit("track_muted" if muted else "track_unmuted", person, None)

    # -- what must be true ---------------------------------------------------------------------

    def assert_silent(self) -> None:
        assert self.hold.held and self.releases == 0
        assert self.session.output.audio_enabled is False
        assert self.session.input.audio_enabled is False

    async def assert_stays_silent(self, state: str = cc.STATE_INITIAL_HOLD) -> None:
        """Held, asked for nothing, and a turn the provider starts itself is not heard."""
        await _until(lambda: self.state == state or self.sup.machine.ended)
        self.assert_silent()
        asked, frames = self.provider.generate_reply_calls, self.events.count("frame")
        audio = self.provider.speak()
        audio.send_nowait(_audio_frame(0.1))
        audio.close()
        await asyncio.sleep(0.2)
        await _until(lambda: self.quiet)
        self.assert_silent()
        assert self.state == state and self.told == []
        assert self.provider.generate_reply_calls == asked
        assert self.events.count("frame") == frames
        self.silent_frames = frames

    async def assert_back_with_the_ai(self, *notes: str) -> None:
        """Released once, on the same track, and heard; each note is told once, after that."""
        await _until(lambda: self.state == cc.STATE_AI_ACTIVE or self.sup.machine.ended)
        assert self.sup.machine.ctx.end_reason is None
        await _until(lambda: self.events.count("frame") > self.silent_frames)
        await asyncio.sleep(0.2)  # some rounds of a release that waits
        assert self.releases == 1 and not self.hold.held
        assert self.session.output.audio_enabled and self.session.input.audio_enabled
        assert list(self.tracks) == ["TR_1"] and len(self.models) == 1
        assert self.told == [(note, False, cc.STATE_AI_ACTIVE) for note in notes]
        assert not self.handoff._held and not self.handoff._ai_held

    async def assert_transfers(self, identity: str) -> None:
        await self.staff_present(identity)
        await _until(lambda: self.state == cc.STATE_TRANSFERRED or self.sup.machine.ended)
        assert self.sup.machine.ctx.end_reason is None
        assert self.site.transfers == 1 and self.handoff.completed_staff_user == identity
        await _until(lambda: self.sup.ai_session is None and not self.tracks)
        assert self.releases == 0 and self.told == []


@pytest.fixture
async def rig(
    monkeypatch: pytest.MonkeyPatch,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> AsyncIterator[StaffRig]:
    made = StaffRig(monkeypatch, site, credential, trusted_credential)
    yield made
    await made.close()


class _Answers:
    """The trusted client; the answer to ``handoff.complete`` waits for ``go``."""

    def __init__(self, rig: StaffRig) -> None:
        self._real = rig.handoff._trusted
        self.sent, self.go = asyncio.Event(), asyncio.Event()
        rig.handoff._trusted = self

    async def call(self, method: str, body: Any, **kwargs: Any) -> Any:
        outcome = await self._real.call(method, body, **kwargs)
        if method == COMPLETE_METHOD:
            self.sent.set()
            await self.go.wait()
        return outcome


# --- 1. an admission that ends before the handover ----------------------------------------------


async def _leaves(rig: StaffRig) -> None:
    rig.leave()


async def _mutes_then_leaves(rig: StaffRig) -> None:
    rig.mute(True)
    await rig.assert_stays_silent(cc.STATE_STAFF_ADMITTING)
    rig.leave()


async def _refused(rig: StaffRig) -> None:
    """The server refuses the completion: the person is removed."""
    for grant in rig.site.grants.values():
        grant.status = "revoked"
    await _until(lambda: STAFF_USER not in rig.room.remote_participants)


async def _expires(rig: StaffRig) -> None:
    rig.site.now += timedelta(minutes=6)
    await _until(lambda: STAFF_USER not in rig.room.remote_participants)


@pytest.mark.parametrize("next_one", [OTHER_STAFF, STAFF_USER])
@pytest.mark.parametrize("over", [_leaves, _mutes_then_leaves, _refused, _expires])
async def test_the_ai_stays_held_and_the_next_staff_member_takes_the_call(
    rig: StaffRig, over: Callable[[StaffRig], Awaitable[None]], next_one: str
) -> None:
    await rig.up()
    await rig.escalate()
    await rig.speaking()
    await over(rig)
    await rig.assert_stays_silent()
    await rig.assert_transfers(next_one)


async def test_a_grant_refused_by_the_second_check_holds_the_ai_again(rig: StaffRig) -> None:
    """Something lets the AI go between the good check and the grant: ``withdraw_ungranted``."""
    await rig.up()
    await rig.escalate()
    verify = rig.sup._floor.verify_silent

    async def then_released(role: str, timeout_ms: int) -> bool:
        ok: bool = await verify(role, timeout_ms)
        rig.sup._floor.verify_silent = verify
        rig.hold.release()
        return ok

    rig.sup._floor.verify_silent = then_released
    await rig.staff_present()
    await _until(lambda: STAFF_USER not in rig.room.remote_participants)
    assert "grant" not in rig.events and rig.releases == 1
    rig.releases = 0
    await rig.assert_stays_silent()
    await rig.assert_transfers(OTHER_STAFF)


# --- 2. back with the AI ------------------------------------------------------------------------


@pytest.mark.parametrize("over", [_leaves, _refused])
async def test_the_hold_limit_releases_once_after_an_admission_that_ended(
    rig: StaffRig, over: Callable[[StaffRig], Awaitable[None]]
) -> None:
    """T31. The status of a refused completion is told then, and only then."""
    await rig.up()
    await rig.escalate()
    await rig.speaking()
    await over(rig)
    await rig.assert_stays_silent()
    await past_the_hold_limit(rig.sup)
    await rig.assert_back_with_the_ai(*[STATUS_INSTRUCTIONS["refused"]] * (over is _refused))
    rig.releases, rig.told = 0, []
    await rig.escalate()  # and a second escalation goes through
    await rig.assert_transfers(OTHER_STAFF)


async def test_the_hold_limit_of_a_muted_staff_member_releases_once(rig: StaffRig) -> None:
    """T47, then T61: still in the room without a sound at the limit."""
    await rig.up()
    await rig.escalate()
    await rig.speaking()
    rig.mute(True)
    await rig.assert_stays_silent(cc.STATE_STAFF_ADMITTING)
    await past_the_hold_limit(rig.sup)
    await rig.assert_back_with_the_ai()
    assert STAFF_USER not in rig.room.remote_participants


async def test_a_mute_and_an_unmute_complete_the_same_admission(rig: StaffRig) -> None:
    await rig.up()
    await rig.escalate()
    await rig.speaking()
    rig.mute(True)
    await rig.assert_stays_silent(cc.STATE_STAFF_ADMITTING)
    rig.mute(False)
    await _until(lambda: rig.state == cc.STATE_TRANSFERRED)
    assert rig.releases == 0 and rig.events.count("grant") == 1


async def test_a_commit_after_the_staff_member_left_releases_once(rig: StaffRig) -> None:
    """T34, then T61."""
    await rig.up()
    answers = _Answers(rig)
    await rig.escalate()
    await rig.speaking()
    await answers.sent.wait()
    rig.leave()
    await rig.assert_stays_silent()
    answers.go.set()
    await rig.assert_back_with_the_ai()


@pytest.mark.parametrize("row", ["T64", "T66"])
async def test_a_way_back_that_fails_is_tried_again_and_ends_with_an_ai_that_speaks(
    rig: StaffRig, monkeypatch: pytest.MonkeyPatch, row: str
) -> None:
    """Nobody else comes after a refusal, and at the hold limit the release itself fails: a new
    session starts (T64). With T66 that start hangs, and the next one is made."""
    monkeypatch.setattr("receptionist.supervisor.RECOVERY_RETRY_PAUSE_MS", 20)
    rig.settings |= {"recovery_start_ms": 300, "recovery_start_attempts": 3}
    await rig.up()
    await rig.escalate()
    await rig.speaking()
    await _refused(rig)
    await rig.assert_stays_silent()
    release, start = rig.hold.release, rig.sup._ports.start_ai_session
    starts: list[str] = []

    def fails() -> None:
        rig.hold.release = release
        raise RuntimeError("synthetic: not released")

    async def hangs_once() -> Any:
        starts.append(row)
        if row == "T66" and len(starts) == 1:
            await asyncio.Event().wait()
        return await start()

    rig.hold.release, rig.sup._ports.start_ai_session = fails, hangs_once
    await past_the_hold_limit(rig.sup)
    await _until(lambda: rig.state == cc.STATE_AI_ACTIVE or rig.sup.machine.ended)
    assert rig.sup.machine.ctx.end_reason is None and len(starts) == (2 if row == "T66" else 1)
    assert rig.releases == 1 and not rig.hold.held
    assert rig.session.output.audio_enabled and rig.session.input.audio_enabled
    await _until(lambda: rig.told)
    assert rig.told == [(STATUS_INSTRUCTIONS["refused"], False, cc.STATE_AI_ACTIVE)]


def test_every_row_that_leaves_the_ai_silent_has_a_way_on() -> None:
    """The table itself: a hold always has its limit, and a recovery always a release, a start or
    a silence check with a timer; a failed one is tried again or ends the call."""
    rows = json.loads(Path(call_state.__file__).with_name("call_state.json").read_text())[
        "transitions"
    ]
    holds, limit = {cc.STATE_INITIAL_HOLD, cc.STATE_STAFF_ADMITTING}, "initial_hold_max"
    recovery = {"release": "ai.release_hold", "start": "ai.session_start:seeded"}
    limits = {
        state: row["to"]
        for row in rows
        for state in row["from"]
        if row["event"] == f"timer.{limit}" and row["guard"] is None
    }
    assert limits == dict.fromkeys(holds, "ai_recovery")
    for row in rows:
        name, to = row["id"], row["to"]
        if to in holds and row["from"] != ["escalation_requested"]:
            assert set(row["from"]) <= holds, name
        if to in holds or (to == "=" and holds & set(row["from"])):
            assert limit not in row["timers"].get("cancel", []), name
        if to in cc.RECOVERY_STATES:
            checked = "floor.verify_silent:staff" in row["effects"]
            assert checked == ("floor_verify" in row["timers"].get("start", [])), name
            assert checked or recovery["release"] in row["effects"], name
    failed = {
        (row["event"], row["to"], recovery["start"] in row["effects"])
        for row in rows
        if row["event"] in ("recovery.failed", "timer.recovery_start")
    }
    assert failed == {
        (event, to, to == "=")
        for event in ("recovery.failed", "timer.recovery_start")
        for to in ("=", "ended")
    }


async def _gone(rig: StaffRig) -> None:
    rig.leave()


async def _lost(rig: StaffRig) -> None:
    rig.leave(reason=rtc.DisconnectReason.SIGNAL_CLOSE)


async def _returned(rig: StaffRig) -> None:
    await rig.sup.capability("cap.return_to_ai", rig.sup.machine.ctx.epoch)


async def _hold_runs_out(_rig: StaffRig) -> None:
    return None


@pytest.mark.parametrize(
    ("on_hold", "how"),
    [
        pytest.param(False, _gone, id="T54"),
        pytest.param(False, _lost, id="T57"),
        pytest.param(False, _returned, id="T52"),
        pytest.param(True, _gone, id="T75"),
        pytest.param(True, _lost, id="T78"),
        pytest.param(True, _returned, id="T71"),
        pytest.param(True, _hold_runs_out, id="T74"),
    ],
)
async def test_after_the_staff_had_the_call_a_new_session_is_not_held(
    rig: StaffRig, on_hold: bool, how: Callable[[StaffRig], Awaitable[None]]
) -> None:
    """Each of these rows, then T60 and T62."""
    rig.settings |= {
        "staff_grace_ms": 200,
        "staff_hold_soft_ms": 300,
        "staff_hold_hard_max_ms": 600,
    }
    await rig.up()
    await rig.escalate()
    await rig.assert_transfers(STAFF_USER)
    if on_hold:
        await rig.sup.capability("cap.hold", rig.sup.machine.ctx.epoch)
        assert rig.state == "staff_hold"
    await how(rig)
    await _until(lambda: rig.state == cc.STATE_AI_ACTIVE or rig.sup.machine.ended)
    assert rig.sup.machine.ctx.end_reason is None and len(rig.models) == 2
    assert rig.releases == 1 and not rig.hold.held
    assert rig.session.output.audio_enabled and rig.session.input.audio_enabled
    await _until(lambda: rig.provider.generate_reply_calls)


async def test_a_note_that_comes_after_a_failed_grant_is_told_when_the_ai_speaks(
    rig: StaffRig,
) -> None:
    """The person leaves during the completion and joins again, the microphone grant fails (the
    admission is withdrawn), and only then the server refuses the completion."""
    await rig.up()
    answers = _Answers(rig)
    await rig.escalate()
    await rig.speaking()
    await _refuse_next(rig, answers)
    rig.leave()
    await _until(lambda: rig.state == cc.STATE_INITIAL_HOLD)
    rig.failing_grants = True
    rig.connect(STAFF_USER)
    await _until(lambda: rig.handoff._admission is None and rig.state == cc.STATE_INITIAL_HOLD)
    answers.go.set()
    await rig.assert_stays_silent()
    await past_the_hold_limit(rig.sup)
    await rig.assert_back_with_the_ai(STATUS_INSTRUCTIONS["refused"])


async def _refuse_next(rig: StaffRig, answers: _Answers) -> None:
    for grant in rig.site.grants.values():
        grant.status = "revoked"
    await answers.sent.wait()


async def test_staff_heard_during_the_recovery_do_not_leave_the_ai_held(rig: StaffRig) -> None:
    """T31 has released and ``recovery.ready`` is on its way. The runtime holds for a person who
    can be heard and lets go when they leave: no row releases again, so its release is paid."""
    await rig.up()
    await rig.escalate()
    go = asyncio.Event()
    signal = rig.sup._signal_recovery

    async def late(*args: Any) -> None:
        await go.wait()
        await signal(*args)

    rig.sup._signal_recovery = late
    await rig.speaking()
    rig.leave()
    await _until(lambda: rig.state == cc.STATE_INITIAL_HOLD)
    await past_the_hold_limit(rig.sup)
    await _until(lambda: rig.state == "ai_recovery" and rig.releases == 1)
    rig.connect(STAFF_USER)
    rig.room.remote_participants[STAFF_USER].track_publications["TR_mic"] = live_mic()
    rig.room.emit("track_subscribed", None, None, rig.room.remote_participants[STAFF_USER])
    assert rig.hold.held
    await _until(lambda: STAFF_USER not in rig.room.remote_participants)  # refused: removed
    assert rig.hold.held and rig.releases == 1  # not in the recovery
    go.set()
    await _until(lambda: rig.state == cc.STATE_AI_ACTIVE)
    await _until(lambda: not rig.hold.held)
    assert rig.releases == 2 and rig.session.output.audio_enabled
