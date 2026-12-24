"""Round 2: a release the gate cannot make yet stays owed (B1), the AI stays held between the
completion cycles while the person is live (P-359), and the model is told only once the AI can
speak. The real supervisor, its release gate, ``HandoffRuntime`` and ``ConversationHold``."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from livekit import rtc

from receptionist import call_contract as cc
from receptionist.call_wiring import route_left
from receptionist.config import ApiCredential
from receptionist.handoff import COMPLETE_METHOD, MAX_COMPLETION_CYCLES, STATUS_INSTRUCTIONS
from tests.contract_fake import FakeSite
from tests.grant_support import GUEST, Call, quick_rounds, server, short_limits, until
from tests.handoff_support import STAFF_USER, Harness, handoff_call, live_mic, request_grant
from tests.livekit_socket import SocketServer
from tests.test_grant_withdraw import _held_call, _mic

__all__ = ["quick_rounds", "server", "short_limits"]


async def _leaves(call: Call, h: Harness) -> None:
    h.room.leave(STAFF_USER)
    reason = rtc.DisconnectReason.CLIENT_INITIATED
    gone = SimpleNamespace(identity=STAFF_USER, sid="s1", disconnect_reason=reason)
    await route_left(call.sup, call.ports, GUEST, gone)


def _refuse(site: FakeSite) -> None:
    for grant in site.grants.values():
        grant.status = "revoked"


@pytest.mark.usefixtures("quick_rounds")
@pytest.mark.parametrize("then", ["leaves", "mutes"])
async def test_a_release_the_gate_cannot_make_waits_for_the_end_of_the_hold(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    then: str,
) -> None:
    """A refused completion, removals that fail for 1 s; the person leaves or mutes during it:
    the fault heals and the AI stays held for the next staff member, until the hold limit."""
    async with _held_call(server, site, credential, trusted_credential) as (call, h, hold, _):
        h.handoff._retry = 0.1
        _refuse(site)
        server.down(1.0, only="RemoveParticipant")
        h.room.join(STAFF_USER, live_mic())
        await call.sup.staff_joined(STAFF_USER, "s1")
        await asyncio.sleep(0.8)
        assert hold.held
        if then == "leaves":
            await _leaves(call, h)
        else:
            _mic(h, STAFF_USER, muted=True)
            await h.settle(0.1)
            assert hold.held  # the grant may be live: a mute proves nothing
        await until(lambda: not call.sup._unshown)
        await asyncio.sleep(0.2)  # healed, and some rounds
        assert hold.held and not call.sup._unshown
        await call.past_the_hold_limit()
        await until(lambda: not hold.held, 5)


async def test_an_owed_release_outlives_the_hold_limit(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    """Muted while the removals fail, then every request fails past the hold limit: the call
    recovers and the AI speaks."""
    async with _held_call(
        server, site, credential, trusted_credential, initial_hold_max_ms=4_000
    ) as (call, h, hold, _):
        h.handoff._retry = 0.2
        _refuse(site)
        server.down(100, only="RemoveParticipant")
        call.sup.arm_timers()
        h.room.join(STAFF_USER, live_mic())
        await call.sup.staff_joined(STAFF_USER, "s1")
        await h.settle(1.0)
        _mic(h, STAFF_USER, muted=True)
        server.down(4.0)  # past the hold limit
        await until(lambda: call.state == cc.STATE_AI_ACTIVE or call.sup.machine.ended, 12)
        assert call.state == cc.STATE_AI_ACTIVE
        await until(lambda: not hold.held, 4)


class _Sends:
    """The trusted client: the times of the ``handoff.complete`` sends."""

    def __init__(self, real: Any) -> None:
        self._real = real
        self.at: list[float] = []

    async def call(self, method: str, body: Any, **kwargs: Any) -> Any:
        if method == COMPLETE_METHOD:
            self.at.append(asyncio.get_running_loop().time())
        return await self._real.call(method, body, **kwargs)


def _unanswered(site: FakeSite, sends: int) -> None:
    site.fail_after = [httpx2.ReadTimeout("synthetic: response lost") for _ in range(sends)]


async def _sending(call: Call, h: Harness, site: FakeSite, sends: int, hold: float) -> _Sends:
    h.handoff._hold = hold
    spy = _Sends(h.handoff._trusted)
    h.handoff._trusted = spy  # type: ignore[assignment]
    _unanswered(site, sends)
    h.room.join(STAFF_USER, live_mic())
    await call.sup.staff_joined(STAFF_USER, "s1")
    return spy


def _recording(call: Call, h: Harness) -> list[tuple[Any, ...]]:
    """Removals, hold changes and notes in one order."""
    log = h.timeline
    remove = call.ports.remove_participant

    async def removed(identity: str, at_ms: int) -> None:
        await remove(identity, at_ms)
        log.append(("removed",))

    call.ports.remove_participant = removed  # type: ignore[assignment]
    return log


async def test_the_ai_stays_held_between_the_cycles_while_the_person_is_live(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    async with _held_call(server, site, credential, trusted_credential) as (call, h, _, _):
        spy = await _sending(call, h, site, 4, 0.3)
        await until(lambda: h.handoff.transferred, 10)
        assert len(spy.at) == 5 and spy.at[4] - spy.at[3] >= 0.3  # a full hold between cycles
        assert False not in h.holds and h.notes == []


async def test_after_the_last_cycle_the_person_is_removed_before_the_ai_speaks(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    async with _held_call(server, site, credential, trusted_credential) as (call, h, hold, _):

        def told(on: bool) -> None:
            hold(on)
            h.timeline.append(("hold", on))

        h.handoff._on_hold = told
        log = _recording(call, h)
        spy = await _sending(call, h, site, 4 * MAX_COMPLETION_CYCLES, 0.05)
        await until(lambda: ("removed",) in log, 10)
        await h.settle()
        assert ("hold", False) not in log and h.notes == []
        await call.past_the_hold_limit()
        await until(lambda: ("hold", False) in log, 10)
        await h.settle()
        assert len(spy.at) == 4 * MAX_COMPLETION_CYCLES
        assert log.index(("removed",)) < log.index(("hold", False))
        note = ("note", STATUS_INSTRUCTIONS["unconfirmed"])
        assert log.count(note) == 1 and log.index(("hold", False)) < log.index(note)


@pytest.mark.parametrize("ends", ["leaves", "mutes", "expires", "caller_leaves", "shutdown"])
async def test_what_ends_the_cycles_releases_the_ai(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    ends: str,
) -> None:
    caller = [True]
    async with handoff_call(
        site, credential, trusted_credential, caller_present=lambda: caller[0]
    ) as h:
        ticket = await h.escalate()
        assert await h.handoff.present(await request_grant(site, ticket)) is not None
        h.handoff._hold = 0.4
        spy = _Sends(h.handoff._trusted)
        h.handoff._trusted = spy  # type: ignore[assignment]
        _unanswered(site, 40)
        h.room.join(STAFF_USER, live_mic())
        await until(lambda: len(spy.at) == 4)
        await h.settle(0.1)  # between two cycles
        assert h.holds == [True]
        if ends == "leaves":
            h.room.leave(STAFF_USER)
        elif ends == "mutes":
            _mic(h, STAFF_USER, muted=True)
        elif ends == "expires":
            site.now += timedelta(minutes=6)
        elif ends == "caller_leaves":
            caller[0] = False
            h.room.touch("participant_disconnected")
        else:
            await h.handoff.aclose()
        await until(lambda: h.holds[-1] is False, 3)
        await h.settle(0.6)
        assert len(spy.at) == 4  # no further send
        # B2: told once when the AI is released; nothing to a session that is closing.
        told = [] if ends == "shutdown" else [STATUS_INSTRUCTIONS["unconfirmed"]]
        assert h.notes == told


async def test_an_expiry_holds_a_live_person_again_before_the_removal(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket = await h.escalate()
        assert await h.handoff.present(await request_grant(site, ticket)) is not None
        admission = h.handoff._admission
        assert admission is not None
        h.handoff._may_complete = lambda: False
        h.room.join(STAFF_USER, live_mic())
        h.handoff._set_held(False)  # released while the person is live
        seen: list[bool] = []

        async def remove(identity: str) -> None:
            seen.append(h.holds[-1])

        h.handoff._remove = remove
        await h.handoff._expire(admission)
        assert seen == [True] and h.holds[-1] is False


async def test_the_cycle_cap_holds_the_ai_before_the_removal(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket = await h.escalate()
        assert await h.handoff.present(await request_grant(site, ticket)) is not None
        admission = h.handoff._admission
        assert admission is not None
        h.handoff._cycles[admission.grant_id] = MAX_COMPLETION_CYCLES
        seen: list[list[bool]] = []

        async def remove(identity: str) -> None:
            seen.append(list(h.holds))

        h.handoff._remove = remove
        h.room.join(STAFF_USER, live_mic())  # the AI was not held
        await until(lambda: bool(seen) and h.holds[-1] is False)
        assert seen == [[True]]


async def test_a_deferred_release_looks_again_at_who_can_be_heard(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        waiting: list[Any] = []
        h.handoff._release_gate = lambda release, wanted: waiting.append(release)
        h.handoff._may_complete = lambda: False
        h.handoff._set_held(True)
        h.handoff._set_held(False)
        h.room.join(STAFF_USER, live_mic())
        h.handoff._dropping.add(STAFF_USER)
        waiting[0]()
        assert False not in h.holds


async def test_a_worker_that_is_reconnecting_shows_nobody_silent(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        h.handoff._set_held(True)
        h.handoff._dropping.add(STAFF_USER)  # absent from a list that is only a cache
        h.room.connection_state = rtc.ConnectionState.CONN_RECONNECTING  # type: ignore[attr-defined]
        h.handoff._set_held(False)
        assert h.holds == [True]
        h.room.connection_state = rtc.ConnectionState.CONN_CONNECTED  # type: ignore[attr-defined]
        h.room.touch("connection_state_changed")
        assert h.holds == [True, False]


@pytest.mark.usefixtures("short_limits")
async def test_a_newer_start_ends_the_pause_of_the_older_one(
    server: SocketServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("receptionist.supervisor.RECOVERY_RETRY_PAUSE_MS", 60_000)
    call = Call(server, recovery_start_ms=800, recovery_start_attempts=3)
    await call.transferred()
    server.down(600)
    await call.sup.staff_left("staff-1", "s1", "CLIENT_INITIATED")
    call.sup._unshown = {"staff-1"}
    await until(lambda: call.sup._pauses, 5)
    first = next(iter(call.sup._pauses))
    await until(first.done, 3)  # recovery_start replaced the start
    assert not call.sup.machine.ended
    await call.close()


async def test_a_failed_hold_release_is_followed_by_the_pause(server: SocketServer) -> None:
    """T31: the release fails, and so would a first start within the next seconds."""
    call = Call(server, initial_hold_max_ms=300)
    await call.escalated()
    call.sup._unshown = {"staff-9"}
    server.down(3.0, only="RemoveParticipant")
    call.sup.arm_timers()
    await until(lambda: call.state == cc.STATE_AI_ACTIVE or call.sup.machine.ended, 10)
    assert call.state == cc.STATE_AI_ACTIVE
    await call.close()
