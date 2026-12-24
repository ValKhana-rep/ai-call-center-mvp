"""Round 2 of part 2b-1: the smaller findings of the review and the mutations it could not catch."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from receptionist import call_contract as cc
from receptionist.call_wiring import HOLD_END_HOW
from receptionist.presence import RoomPresence
from receptionist.room_adapter import LiveKitFloorPorts
from tests.grant_support import STAFF, Call, server, short_limits, until
from tests.livekit_socket import SocketServer
from tests.real_room import DOWN, HUNG_UP, UP, RealRoom
from tests.test_lost_connections import SECOND, _at, _Wired
from tests.test_supervisor import _connected, _supervisor

__all__ = ["server", "short_limits"]


def _listening(presence: RoomPresence) -> list[tuple[str, str, Any]]:
    told: list[tuple[str, str, Any]] = []
    for name in ("participant_connected", "participant_disconnected"):
        presence.on(name, lambda p, n=name: told.append((n, p.sid, p.disconnect_reason)))
    return told


async def test_a_rejoin_in_a_healthy_room_is_told_at_once() -> None:
    real = RealRoom()
    real.join(STAFF, "s1")
    presence = RoomPresence(real.room)
    told = _listening(presence)
    real.leave(STAFF)
    real.join(STAFF, "s2")
    assert [(name, sid) for name, sid, _ in told] == [
        ("participant_disconnected", "s1"),
        ("participant_connected", "s2"),
    ]


async def test_a_leave_after_an_untold_new_connection_is_of_the_old_one() -> None:
    real = RealRoom()
    real.join(STAFF, "s1")
    presence = RoomPresence(real.room)
    told = _listening(presence)
    there = real.lose_everybody(direct=False)
    real.join(STAFF, "s2")
    real.leave(STAFF, HUNG_UP)
    assert told == [("participant_disconnected", "s1", HUNG_UP)], there
    assert STAFF not in presence.remote_participants


async def test_only_the_guest_and_the_calls_staff_leave_the_connection_unproven(
    server: SocketServer,
) -> None:
    call, real = Call(server), RealRoom()
    real.join("guest-1", "g1")
    presence = RoomPresence(real.room, counts=call.sup.takes_part)
    _listening(presence)
    await call.escalated()
    real.join("stranger", "x1", mic=False)
    real.leave("stranger")
    assert presence.connection_state == UP and "stranger" in presence.remote_participants
    await call.sup.staff_token_request(STAFF)  # expected, not yet joined or claimed
    real.join(STAFF, "s1", mic=False)
    real.leave(STAFF)
    assert presence.connection_state == DOWN
    await asyncio.sleep(0.6)
    real.leave("guest-1")
    assert presence.connection_state == DOWN
    await call.close()


async def test_a_listed_live_person_is_not_silent_on_an_answer_while_connected(
    server: SocketServer,
) -> None:
    real = RealRoom()
    real.join(STAFF, "s1")
    # Somebody who does not count (a replaced person): the connection stays proven for them.
    presence = RoomPresence(real.room, counts=lambda _: False)
    _listening(presence)
    ports = LiveKitFloorPorts(server.api, "room-1", presence)  # type: ignore[arg-type]
    await ports.set_permission(STAFF, _revoked())
    assert not ports.staff_silent(STAFF)
    real.leave(STAFF)  # listed as last seen from here
    assert ports.staff_silent(STAFF)


def _revoked() -> Any:
    from receptionist.floor import permission_for

    return permission_for(cc.ROLE_STAFF, publishing=False)


async def test_a_late_commit_of_another_escalation_does_nothing() -> None:
    ports = _Wired()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    await _at(sup, ports, 10, cc.EVENT_AI_ESCALATE, live=True, recipients=2)
    await _at(sup, ports, 13, cc.EVENT_AI_LINE_DONE)
    assert not await sup.late_commit(0)
    assert sup.machine.state == cc.STATE_INITIAL_HOLD
    await sup.aclose()


@pytest.mark.parametrize("arrives", ["before_the_hold_limit", "after_it"])
async def test_a_late_commit_keeps_its_place_in_the_order_of_arrival(arrives: str) -> None:
    """A timer that was due when it arrived runs first; one that fell due while it was queued
    does not."""
    ports = _Wired()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    await _at(sup, ports, 10, cc.EVENT_AI_ESCALATE, live=True, recipients=2)
    await _at(sup, ports, 13, cc.EVENT_AI_LINE_DONE)
    deadline = sup.machine.ctx.timers[cc.TIMER_INITIAL_HOLD_MAX]
    ports.floor.staff_silent_value = False
    await sup._lock.acquire()
    ports.now = deadline + SECOND if arrives == "after_it" else deadline - SECOND
    queued = asyncio.ensure_future(sup.late_commit(1))
    await asyncio.sleep(0.01)
    ports.now = deadline + SECOND
    sup._lock.release()
    taken = await queued
    reason = sup.machine.ctx.recovery_reason
    assert (taken, reason) == (
        (False, "unanswered") if arrives == "after_it" else (True, "staff_left")
    )
    await sup.aclose()


async def test_the_runtime_is_free_for_the_next_handoff_after_a_late_commit(
    server: SocketServer,
    site: Any,
    credential: Any,
    trusted_credential: Any,
) -> None:
    from tests.handoff_support import STAFF_USER, live_mic
    from tests.test_grant_completion import _wired
    from tests.test_grant_late_commit import _SlowReply

    call = Call(server)
    async with _wired(call, site, credential, trusted_credential) as h:
        holds: list[bool] = []
        h.handoff._on_hold = holds.append
        slow = _SlowReply(h.handoff._trusted)
        h.handoff._trusted = slow  # type: ignore[assignment]
        h.room.join(STAFF_USER, live_mic())
        await call.sup.staff_joined(STAFF_USER, "s1")
        await asyncio.wait_for(slow.sent.wait(), 5)
        # Still listed, muted: the hold is not released before the reply.
        h.room.participants[STAFF_USER].track_publications["TR_0"].muted = True
        h.room.touch("track_muted")
        assert h.handoff._held
        slow.answer.set()
        await until(lambda: call.state in cc.RECOVERY_STATES or call.state == "ai_active")
        await until(lambda: h.handoff._on_hold is not None and not h.handoff._completing)
        await until(lambda: not h.handoff._dropping)  # the removal is answered (P-471)
        assert not (h.handoff._held or h.handoff._release_owed or h.handoff._ai_held)
        assert STAFF_USER not in h.handoff._dropping and h.removed == []
        assert server.methods().count("RemoveParticipant") >= 1  # removed after T34
        holds.clear()
        h.handoff._set_held(True)
        assert holds == [True]
    await call.close()


@pytest.mark.usefixtures("short_limits")
async def test_an_answered_first_step_shows_an_older_failure_silent(server: SocketServer) -> None:
    call = Call(server)
    await call.transferred()
    await call.sup.capability(cc.EVENT_CAP_HOLD, call.sup.machine.ctx.epoch)
    await asyncio.sleep(0.1)
    server.plan["UpdateParticipant"] = ["stall", "stall", "ok"]
    server.plan["RemoveParticipant"] = ["stall"]
    call.sup._unshown.add(STAFF)  # from a failure before
    await call.sup.capability(cc.EVENT_CAP_RESUME, call.sup.machine.ctx.epoch)
    assert STAFF not in call.sup._unshown
    await call.close()


async def test_a_loss_after_the_shutdown_is_not_noted() -> None:
    ports = _Wired()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    await sup.aclose()
    sup.note_room_lost()
    assert sup.end_reason is None


def test_every_row_that_ends_a_hold_says_how() -> None:
    table = json.loads((Path(cc.__file__).parent / "call_state.json").read_text(encoding="utf-8"))
    rows = {row["id"] for row in table["transitions"] if "hold.ended" in row["audit"]}
    assert rows - set(HOLD_END_HOW) == set()
