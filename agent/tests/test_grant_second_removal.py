"""P3 of the review of part 1: after a failed grant whose first step had an answer, row T54 does
not ask for the removal again; that try used up the silence window. The real supervisor, adapter
and ``LiveKitAPI`` on a local socket."""

from __future__ import annotations

import asyncio

import pytest

from receptionist import call_contract as cc
from tests.grant_support import Call, server, short_limits, until
from tests.livekit_socket import SocketServer

__all__ = ["server", "short_limits"]


@pytest.mark.usefixtures("short_limits")
@pytest.mark.parametrize(
    ("revoke", "removal"), [("ok", "stall"), ("stall", "ok")], ids=["revoke", "removal"]
)
async def test_an_answered_first_step_is_not_followed_by_a_second_removal(
    server: SocketServer, revoke: str, removal: str
) -> None:
    call = Call(server, floor_verify_ms=200)
    await call.transferred()
    await call.sup.capability(cc.EVENT_CAP_HOLD, call.sup.machine.ctx.epoch)
    await asyncio.sleep(0.1)
    server.plan["UpdateParticipant"] = ["stall", "stall", revoke]
    server.plan["RemoveParticipant"] = [removal]
    before = server.methods().count("RemoveParticipant")
    await call.sup.capability(cc.EVENT_CAP_RESUME, call.sup.machine.ctx.epoch)
    assert server.methods().count("RemoveParticipant") == before + 1
    await until(lambda: call.state == cc.STATE_AI_ACTIVE)
    assert call.sup.machine.ctx.end_reason is None
    await call.close()
