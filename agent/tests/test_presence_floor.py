"""Round 2 of part 2b-1: what a server answer proves to the floor check while the room's presence
still waits. The pinned ``rtc.Room``, ``RoomPresence``, the real supervisor and ``LiveKitAPI`` on
a local socket, with the production limits (2 s for a revoke and for the silence check)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from receptionist import call_contract as cc
from receptionist.presence import RoomPresence
from tests.grant_support import GUEST, STAFF, Call, server
from tests.livekit_socket import SocketServer
from tests.real_room import DOWN, HUNG_UP, UNKNOWN, UP, RealRoom, wire_room

__all__ = ["server"]
PAST_THE_CHECK = 2.5


async def _transferred(server: SocketServer) -> tuple[Call, RealRoom]:
    call, real = Call(server), RealRoom()
    real.join(GUEST, "g1")
    presence = RoomPresence(real.room)
    call.ports._room = call.ports.floor._room = presence  # type: ignore[assignment]
    wire_room(presence, call.sup, call.ports, GUEST, set())
    presence.on("track_unsubscribed", lambda *_: None)  # as ``handoff.attach`` does: tracks read
    await call.transferred()
    real.join(STAFF, "s1")
    await asyncio.sleep(0.05)
    return call, real


def _press(call: Call, how: str) -> asyncio.Task[Any]:
    return asyncio.ensure_future(call.sup.capability(how, call.sup.machine.ctx.epoch))


def _come_back(real: RealRoom, there: dict[str, str], *, staff_mic: bool) -> None:
    for identity, sid in there.items():
        real.join(identity, sid, mic=identity == GUEST or staff_mic)
    real.state(UP)


async def _after_the_check(call: Call, press: asyncio.Task[Any], since: float) -> str:
    await press
    await asyncio.sleep(max(0.0, since + PAST_THE_CHECK - asyncio.get_running_loop().time()))
    ctx = call.sup.machine.ctx
    state = f"ended {ctx.end_reason}" if call.sup.machine.ended else ctx.state
    await call.close()
    return state


KEPT = {cc.EVENT_CAP_HOLD: "staff_hold", cc.EVENT_CAP_RETURN_TO_AI: cc.STATE_AI_ACTIVE}
BOTH = [
    pytest.param(cc.EVENT_CAP_HOLD, "ok", id="hold"),
    pytest.param(cc.EVENT_CAP_RETURN_TO_AI, "fail", id="return_removal_fails"),
]


@pytest.mark.parametrize("answer", [1.55, 1.9])
@pytest.mark.parametrize(("how", "removal"), BOTH)
async def test_a_late_answered_revoke_in_a_healthy_room_keeps_the_call(
    server: SocketServer, how: str, removal: str, answer: float
) -> None:
    call, real = await _transferred(server)
    server.plan["UpdateParticipant"] = [answer]
    server.plan["RemoveParticipant"] = [removal]
    since = asyncio.get_running_loop().time()
    press = _press(call, how)
    await asyncio.sleep(answer)
    real.unpublish(STAFF)  # the server takes the track down as it applies the revoke
    assert await _after_the_check(call, press, since) == KEPT[how]


@pytest.mark.parametrize("kind", ["resume", "full"])
@pytest.mark.parametrize(("how", "removal"), BOTH)
async def test_a_late_answered_revoke_around_a_short_reconnect_keeps_the_call(
    server: SocketServer, how: str, removal: str, kind: str
) -> None:
    """The microphone is already gone when the worker is back, and the answer comes later."""
    call, real = await _transferred(server)
    server.plan["UpdateParticipant"] = [1.7]
    server.plan["RemoveParticipant"] = [removal]
    since = asyncio.get_running_loop().time()
    press = _press(call, how)
    await asyncio.sleep(0.1)
    if kind == "full":
        there = real.lose_everybody(direct=False)
        await asyncio.sleep(0.4)
        _come_back(real, there, staff_mic=False)
    else:
        real.state(DOWN)
        real.unpublish(STAFF)
        await asyncio.sleep(0.4)
        real.state(UP)
    assert await _after_the_check(call, press, since) == KEPT[how]


async def test_back_without_a_microphone_is_silent_once_connected(server: SocketServer) -> None:
    """Nothing answered: the new list says it, as on main."""
    call, real = await _transferred(server)
    server.plan["UpdateParticipant"] = ["fail"]
    server.plan["RemoveParticipant"] = ["fail"]
    there = real.lose_everybody(direct=False)
    since = asyncio.get_running_loop().time()
    press = _press(call, cc.EVENT_CAP_RETURN_TO_AI)
    await asyncio.sleep(1.0)
    _come_back(real, there, staff_mic=False)
    assert await _after_the_check(call, press, since) == cc.STATE_AI_ACTIVE


@pytest.mark.parametrize(
    ("before", "revoke", "removal"),
    [
        ("live", "ok", "fail"),
        ("live", "fail", "ok"),
        ("left_for_real", "fail", "fail"),
        ("gone_without_a_reason", "ok", "fail"),
        ("gone_without_a_reason", "fail", "ok"),
        ("microphone_down", "ok", "fail"),
        ("microphone_down", "fail", "ok"),
    ],
)
async def test_the_neighbours_of_the_accepted_ending_return_to_the_ai(
    server: SocketServer, before: str, revoke: str, removal: str
) -> None:
    """L-87 (1) stays exactly narrow: any answer, or a leave with a reason, returns to the AI
    after a full reconnect that outlasts the check."""
    call, real = await _transferred(server)
    server.plan["UpdateParticipant"] = [revoke]
    server.plan["RemoveParticipant"] = [removal]
    since = asyncio.get_running_loop().time()
    press = _press(call, cc.EVENT_CAP_RETURN_TO_AI)
    await asyncio.sleep(0.05)
    if before == "left_for_real":
        real.leave(STAFF, HUNG_UP)
    elif before == "gone_without_a_reason":
        real.leave(STAFF, UNKNOWN)
    elif before == "microphone_down":
        real.unpublish(STAFF)
    there = real.lose_everybody(direct=False)
    state = await _after_the_check(call, press, since)
    assert state == cc.STATE_AI_ACTIVE, there
