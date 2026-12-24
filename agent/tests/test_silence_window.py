"""The staff silence check when LiveKit does not answer (floor-control.md section 3): the real
supervisor over the real adapter and ``LiveKitAPI`` on a local socket, with the real limits."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from receptionist import call_contract as cc
from tests.grant_support import STAFF, Call, server, until
from tests.livekit_socket import SocketServer

__all__ = ["server"]


async def _on_the_call(server: SocketServer) -> Call:
    """The staff have the call and their microphone is on."""
    call = Call(server)
    await call.transferred()
    call.room.publish_audio(STAFF)
    call.sup.arm_timers()
    return call


def _microphone(call: Call) -> object:
    return call.room.remote_participants[STAFF].track_publications[f"TR_{STAFF}"]


def _mute(call: Call, muted: bool = True) -> None:
    _microphone(call).muted = muted  # type: ignore[attr-defined]


def _press(call: Call, button: str) -> asyncio.Task[object]:
    return asyncio.ensure_future(call.sup.capability(button, call.sup.machine.ctx.epoch))


async def _ended(call: Call) -> None:
    await until(lambda: call.sup.machine.ended, 12)
    assert call.sup.machine.ctx.end_reason == "floor_unverifiable"


# --- muted is not silent while the microphone may be on -----------------------------------------


@pytest.mark.parametrize(
    ("change", "silent"),
    [
        (lambda call: None, False),
        (_mute, False),
        (lambda call: call.room.remote_participants[STAFF].track_publications.clear(), True),
        (lambda call: call.room.remote_participants.clear(), True),
    ],
    ids=["live", "muted", "no_microphone", "gone"],
)
async def test_while_the_grant_stands_only_no_microphone_or_gone_is_silent(
    server: SocketServer, change: Callable[[Call], None], silent: bool
) -> None:
    call = await _on_the_call(server)
    assert call.sup.may_publish(STAFF)
    change(call)
    assert call.sup._floor.silent(cc.ROLE_STAFF) is silent
    await call.close()


async def test_a_muted_microphone_is_silent_once_the_revoke_is_answered(
    server: SocketServer,
) -> None:
    call = await _on_the_call(server)
    _mute(call)
    await _press(call, cc.EVENT_CAP_HOLD)
    assert not call.sup.may_publish(STAFF)
    await until(lambda: call.sup.machine.ctx.verify == "none")
    assert call.state == "staff_hold"
    await call.close()


@pytest.mark.parametrize(
    ("button", "muted"),
    [
        (cc.EVENT_CAP_HOLD, True),
        (cc.EVENT_CAP_RETURN_TO_AI, True),
        (cc.EVENT_CAP_HOLD, False),
        (cc.EVENT_CAP_RETURN_TO_AI, False),
    ],
    ids=["hold_muted", "return_muted", "hold_live", "return_live"],
)
async def test_an_unanswered_revoke_and_removal_end_the_call_with_no_second_voice(
    server: SocketServer, button: str, muted: bool
) -> None:
    """The server applied nothing, so the person can unmute at any moment."""
    call = await _on_the_call(server)
    if muted:
        _mute(call)
    server.plan["UpdateParticipant"] = ["stall"]
    server.plan["RemoveParticipant"] = ["stall"]
    press = _press(call, button)
    await _ended(call)
    _mute(call, False)  # the voice is back: nobody else was given the call
    assert "ai.session_start" not in call.log and "ai.release_hold" not in call.log
    await press
    await call.close()
