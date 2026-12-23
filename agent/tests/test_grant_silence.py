"""B2: after a failed grant, no AI audio before the staff member is shown to be silent."""

from __future__ import annotations

import pytest

from receptionist import call_contract as cc
from tests.grant_support import STAFF, Call, server, short_limits, until
from tests.livekit_socket import SocketServer

__all__ = ["server", "short_limits"]


async def _failed_admission(call: Call, server: SocketServer) -> None:
    """The grant, the revoke and the mute get no answer; the staff member stays and publishes."""
    await call.escalated()
    await call.sup.staff_token_request(STAFF)
    server.plan["UpdateParticipant"] = ["ok", "stall"]
    server.plan["MutePublishedTrack"] = ["stall"]
    call.room.publish_audio(STAFF)
    await call.sup.staff_joined(STAFF, "s1")
    call.sup.arm_timers()
    await until(lambda: call.state == "initial_hold")
    call.log.clear()


def _audio(call: Call) -> list[str]:
    return [name for name in call.log if name.startswith("ai.")]


@pytest.mark.usefixtures("short_limits")
async def test_an_unconfirmed_removal_means_no_ai_audio_and_the_call_ends(
    server: SocketServer,
) -> None:
    server.plan["RemoveParticipant"] = ["stall"]
    call = Call(server, initial_hold_max_ms=3_000)
    await _failed_admission(call, server)
    await until(lambda: call.sup.machine.ended, 20)
    assert _audio(call) == []  # no release, no recovery session, no line
    assert call.sup.machine.ctx.end_reason == "recovery_failed"
    assert "floor.staff_unshown" in call.audits
    await call.close()


@pytest.mark.usefixtures("short_limits")
async def test_the_ai_is_released_once_a_removal_is_answered(server: SocketServer) -> None:
    server.plan["RemoveParticipant"] = ["stall", "stall", "stall", "stall", "ok"]
    call = Call(server, initial_hold_max_ms=3_000)
    await _failed_admission(call, server)
    await until(lambda: "ai.release_hold" in call.log, 20)
    assert not call.sup.machine.ended
    assert server.methods().count("RemoveParticipant") >= 5  # shown before the release
    await call.close()


@pytest.mark.usefixtures("short_limits")
async def test_a_confirmed_revoke_is_enough(server: SocketServer) -> None:
    server.plan["RemoveParticipant"] = ["stall"]
    call = Call(server, initial_hold_max_ms=3_000)
    await call.escalated()
    await call.sup.staff_token_request(STAFF)
    server.plan["UpdateParticipant"] = ["ok", "stall", "stall", "ok"]
    await call.sup.staff_joined(STAFF, "s1")
    call.sup.arm_timers()
    await until(lambda: "ai.release_hold" in call.log, 20)
    assert call.state in cc.RECOVERY_STATES or call.state == "ai_active"
    await call.close()
