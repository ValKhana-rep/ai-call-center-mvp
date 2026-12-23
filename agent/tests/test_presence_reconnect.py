"""P-363: a full reconnect of the worker reports everybody as gone. The pinned ``rtc.Room``, the
real supervisor, ``HandoffRuntime`` and ``LiveKitAPI`` on a local socket."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from receptionist import call_contract as cc
from receptionist.config import ApiCredential
from receptionist.handoff import ConversationHold
from receptionist.presence import RoomPresence
from tests.contract_fake import FakeSite
from tests.grant_support import GUEST, Call, server, until
from tests.handoff_support import STAFF_USER, Harness
from tests.livekit_socket import SocketServer
from tests.real_room import DOWN, HUNG_UP, LOST, UP, RealRoom, wire_room
from tests.test_grant_completion import _wired
from tests.test_grant_withdraw import _Session

__all__ = ["server"]
PAST_THE_WAIT = 0.8


class Rig:
    def __init__(self, call: Call, h: Harness, real: RealRoom, presence: RoomPresence) -> None:
        self.call, self.h, self.real, self.presence = call, h, real, presence
        self.session = _Session()
        self.hold = ConversationHold(self.session)
        self.ended: list[str] = []

    @property
    def state(self) -> str:
        return self.call.state


@asynccontextmanager
async def rig(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted: ApiCredential,
    *,
    state: str,
) -> AsyncIterator[Rig]:
    call = Call(server)
    real = RealRoom()
    real.join(GUEST, "g1")
    presence = RoomPresence(real.room)
    call.ports._room = call.ports.floor._room = presence  # type: ignore[assignment]
    tasks: set[asyncio.Task[Any]] = set()
    wire_room(presence, call.sup, call.ports, GUEST, tasks)
    async with _wired(call, site, credential, trusted) as h:
        r = Rig(call, h, real, presence)

        async def ai_hold(_name: str) -> None:
            r.hold.hold()

        async def ai_release_hold(_name: str) -> None:
            r.hold.release()

        call.ports._effects.update({"ai.hold": ai_hold, "ai.release_hold": ai_release_hold})
        h.handoff.detach()
        h.handoff.attach(presence)
        h.handoff._on_hold = r.hold
        h.handoff._caller_present = lambda: GUEST in presence.remote_participants
        h.handoff._hold = 30 if state == "staff_admitting" else 0.05
        if state != "initial_hold":
            real.join(STAFF_USER, "s1")
            if state == "staff_admitting":
                await until(lambda: r.hold.held and call.sup.machine.ctx.floor == cc.FLOOR_STAFF)
            else:
                await until(lambda: h.handoff.transferred)
        if state == "staff_hold":
            await call.sup.capability(cc.EVENT_CAP_HOLD, call.sup.machine.ctx.epoch)
            real.mute(STAFF_USER)  # as the staff client does on a hold
        await h.settle(0.2)
        assert r.state == state
        yield r
    await call.close()


def _picture(r: Rig) -> tuple[Any, ...]:
    ctx = r.call.sup.machine.ctx
    return (
        r.state,
        dict(ctx.timers),
        r.hold.held,
        dict(r.session.on),
        r.call.log.count("ai.session_start"),
        r.call.log.count("ai.release_hold"),
        r.h.handoff.transferred,
    )


STATES = ("initial_hold", "staff_admitting", "transferred", "staff_hold")


@pytest.mark.parametrize("direct", [False, True], ids=["usual", "direct"])
@pytest.mark.parametrize("state", STATES)
async def test_a_full_reconnect_changes_nothing(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    state: str,
    direct: bool,
) -> None:
    async with rig(server, site, credential, trusted_credential, state=state) as r:
        before, sent = _picture(r), len(server.requests)
        there = r.real.lose_everybody(direct=direct)
        await r.h.settle(PAST_THE_WAIT)
        assert _picture(r) == before
        assert "RemoveParticipant" not in server.methods()[sent:]
        r.real.come_back(there)
        await r.h.settle(PAST_THE_WAIT)
        assert _picture(r) == before
        assert "RemoveParticipant" not in server.methods()[sent:]


@pytest.mark.parametrize("direct", [False, True], ids=["usual", "direct"])
async def test_a_full_reconnect_leaves_a_talking_ai_alone(
    server: SocketServer, direct: bool
) -> None:
    call, real = Call(server), RealRoom()
    real.join(GUEST, "g1")
    presence = RoomPresence(real.room)
    wire_room(presence, call.sup, call.ports, GUEST, set())
    await call.sup.guest_joined(GUEST, "g1")
    there = real.lose_everybody(direct=direct)
    await asyncio.sleep(PAST_THE_WAIT)
    assert call.state == cc.STATE_AI_ACTIVE and not call.sup.machine.ctx.timers.get("guest_grace")
    real.come_back(there)
    await asyncio.sleep(PAST_THE_WAIT)
    assert call.state == cc.STATE_AI_ACTIVE and not call.sup.machine.ctx.timers.get("guest_grace")
    await call.close()


@pytest.mark.parametrize("direct", [False, True], ids=["usual", "direct"])
@pytest.mark.parametrize(
    ("state", "after"),
    [("staff_admitting", "initial_hold"), ("transferred", "transferred")],
)
async def test_staff_really_gone_is_reported_when_the_worker_is_back(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    direct: bool,
    state: str,
    after: str,
) -> None:
    async with rig(server, site, credential, trusted_credential, state=state) as r:
        there = r.real.lose_everybody(direct=direct)
        del there[STAFF_USER]
        await r.h.settle(PAST_THE_WAIT)
        assert r.state == state
        r.real.come_back(there)
        await until(lambda: not r.call.sup.machine.ctx.staff.present)
        assert r.state == after
        if state == "transferred":
            assert cc.TIMER_STAFF_GRACE in r.call.sup.machine.ctx.timers
        else:
            await until(lambda: not r.hold.held or r.state == "initial_hold")


@pytest.mark.parametrize("direct", [False, True], ids=["usual", "direct"])
async def test_a_guest_really_gone_takes_the_guest_path(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    direct: bool,
) -> None:
    async with rig(server, site, credential, trusted_credential, state="transferred") as r:
        there = r.real.lose_everybody(direct=direct)
        del there[GUEST]
        await r.h.settle(PAST_THE_WAIT)
        assert cc.TIMER_GUEST_GRACE not in r.call.sup.machine.ctx.timers
        r.real.come_back(there)
        await until(lambda: cc.TIMER_GUEST_GRACE in r.call.sup.machine.ctx.timers)


@pytest.mark.parametrize("direct", [False, True], ids=["usual", "direct"])
async def test_a_new_sid_is_a_leave_and_a_join(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    direct: bool,
) -> None:
    async with rig(server, site, credential, trusted_credential, state="transferred") as r:
        there = r.real.lose_everybody(direct=direct)
        there[STAFF_USER] = "s2"
        r.real.come_back(there)
        ctx = r.call.sup.machine.ctx
        await until(lambda: ctx.staff.sid == "s2" and ctx.staff.present)
        await r.h.settle(0.2)
        assert r.state == cc.STATE_TRANSFERRED and cc.TIMER_STAFF_GRACE not in ctx.timers


@pytest.mark.parametrize("state", ["transferred", "staff_admitting"])
async def test_a_real_leave_just_before_a_reconnect_stays_a_leave(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    state: str,
) -> None:
    after = "ai_recovery" if state == "transferred" else "initial_hold"
    async with rig(server, site, credential, trusted_credential, state=state) as r:
        r.real.leave(STAFF_USER, HUNG_UP)
        await until(lambda: not r.call.sup.machine.ctx.staff.present, 0.3)
        there = r.real.lose_everybody(direct=False)
        await r.h.settle(2.5)  # longer than the floor check: the absent stay silent
        assert not r.call.sup.machine.ended and r.state in (after, "ai_active")
        assert STAFF_USER not in r.presence.remote_participants
        r.real.come_back(there)
        await r.h.settle()
        assert not r.call.sup.machine.ended


@pytest.mark.parametrize(("away", "gone"), [(False, True), (True, False)])
async def test_only_a_leave_with_no_reason_waits(away: bool, gone: bool) -> None:
    real = RealRoom()
    real.join(STAFF_USER, "s1")
    presence = RoomPresence(real.room)
    left: list[str] = []
    presence.on("participant_disconnected", lambda p: left.append(p.sid))
    real.leave(STAFF_USER)
    assert not left and STAFF_USER in presence.remote_participants
    assert presence.connection_state == DOWN
    if away:
        real.state(DOWN)
    await asyncio.sleep(PAST_THE_WAIT)
    assert (left == ["s1"]) is gone
    assert (STAFF_USER not in presence.remote_participants) is gone


async def test_a_mute_and_a_leave_with_a_reason_are_not_delayed() -> None:
    real = RealRoom()
    real.join(STAFF_USER, "s1")
    presence = RoomPresence(real.room)
    seen: list[str] = []
    for name in ("track_muted", "participant_disconnected"):
        presence.on(name, lambda *_, n=name: seen.append(n))
    real.mute(STAFF_USER)
    (publication,) = presence.remote_participants[STAFF_USER].track_publications.values()
    assert seen == ["track_muted"] and publication.muted
    real.leave(STAFF_USER, HUNG_UP)
    assert seen[-1] == "participant_disconnected" and not presence.remote_participants


async def test_a_microphone_taken_down_is_seen_after_the_wait() -> None:
    real = RealRoom()
    real.join(STAFF_USER, "s1")
    presence = RoomPresence(real.room)
    presence.on("track_unsubscribed", lambda *_: None)
    real.unpublish(STAFF_USER)
    assert presence.remote_participants[STAFF_USER].track_publications
    await asyncio.sleep(PAST_THE_WAIT)
    assert not presence.remote_participants[STAFF_USER].track_publications


async def test_the_old_microphone_stands_until_the_new_one_is_subscribed() -> None:
    real = RealRoom()
    real.join(STAFF_USER, "s1")
    presence = RoomPresence(real.room)
    presence.on("track_subscribed", lambda *_: None)
    there = real.lose_everybody(direct=False)
    real.join(STAFF_USER, there[STAFF_USER], mic=False)
    real.state(UP)
    assert presence.remote_participants[STAFF_USER].track_publications
    real.publish(STAFF_USER)
    real.subscribe(STAFF_USER)
    (publication,) = presence.remote_participants[STAFF_USER].track_publications.values()
    assert publication.subscribed


# --- the hard end --------------------------------------------------------------------------


class _Clock:
    """``sleep_ms`` of the ports: a test ends the sleeps itself."""

    def __init__(self) -> None:
        self.sleeps: list[tuple[int, asyncio.Event]] = []

    async def sleep_ms(self, ms: int) -> None:
        done = asyncio.Event()
        self.sleeps.append((ms, done))
        await done.wait()

    def hard_ends(self) -> list[asyncio.Event]:
        return [done for ms, done in self.sleeps if ms == 60_000]


async def _away_call(server: SocketServer) -> tuple[Call, RealRoom, _Clock, list[str]]:
    call, real, clock = Call(server), RealRoom(), _Clock()
    call.ports.sleep_ms = clock.sleep_ms  # type: ignore[method-assign]
    real.join(GUEST, "g1")
    presence = RoomPresence(real.room)
    call.ports._room = call.ports.floor._room = presence  # type: ignore[assignment]
    wire_room(presence, call.sup, call.ports, GUEST, set())
    await call.sup.guest_joined(GUEST, "g1")
    return call, real, clock, call.audits


@pytest.mark.parametrize("direct", [False, True], ids=["usual", "direct"])
async def test_a_reconnect_that_never_ends_ends_the_call_after_60_s(
    server: SocketServer, direct: bool
) -> None:
    call, real, clock, audits = await _away_call(server)
    real.lose_everybody(direct=direct)
    await until(lambda: clock.hard_ends())
    real.state(LOST if direct else DOWN)  # further changes do not start it again
    await asyncio.sleep(0.05)
    (hard,) = clock.hard_ends()
    assert not call.sup.machine.ended
    hard.set()
    await until(lambda: call.sup.machine.ended)
    assert call.sup.machine.ctx.end_reason == "provider_error"
    await call.sup.room_lost()  # `disconnected` comes too
    assert audits.count("call.ended") == 1
    await call.close()


@pytest.mark.parametrize("how", ["connected", "call_ends", "aclose"])
async def test_the_hard_end_is_cancelled(server: SocketServer, how: str) -> None:
    call, real, clock, audits = await _away_call(server)
    there = real.lose_everybody(direct=False)
    await until(lambda: clock.hard_ends())
    (task,) = call.sup._away
    if how == "connected":
        real.come_back(there)
    elif how == "call_ends":
        await call.sup.guest_left("g1", "CLIENT_INITIATED")
    else:
        await call.sup.aclose()
    await until(lambda: task.done())
    assert task.cancelled() and not call.sup._away
    if how == "connected":
        assert call.state == cc.STATE_AI_ACTIVE
        real.state(DOWN)  # a later loss starts its own
        await until(lambda: len(clock.hard_ends()) == 2)
    await call.close()
