"""B4: every epoch gets its own tries, over the real ``LiveKitAPI`` on a local socket."""

from __future__ import annotations

import json

import pytest
from livekit.protocol.room import UpdateRoomMetadataRequest

from receptionist import call_contract as cc
from tests.grant_support import GUEST, Call, server, short_limits, until
from tests.livekit_socket import SocketServer

__all__ = ["server", "short_limits"]


@pytest.mark.usefixtures("short_limits")
async def test_an_epoch_that_arrives_during_the_last_try_is_still_written(
    server: SocketServer,
) -> None:
    server.plan["UpdateRoomMetadata"] = ["stall", "stall", "stall", "ok"]
    call = Call(server)
    await call.sup.guest_joined(GUEST, "g1")
    old = call.sup.machine.ctx.epoch
    await until(lambda: server.methods().count("UpdateRoomMetadata") == 3)
    await call.sup.submit(call.sup.event(cc.EVENT_AI_ESCALATE, live=True, recipients=1))
    new = call.sup.machine.ctx.epoch
    assert new > old and await call.sup.metadata_written(new, 2_000)
    sent = [
        json.loads(UpdateRoomMetadataRequest.FromString(body).metadata)["epoch"]
        for method, body in server.requests
        if method == "UpdateRoomMetadata"
    ]
    assert sent == [old, old, old, new]
    await call.close()
