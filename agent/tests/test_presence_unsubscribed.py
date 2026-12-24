"""L-87 (1): back from a full reconnect within the check, microphone published, not subscribed."""

from __future__ import annotations

import asyncio

import pytest

from receptionist import call_contract as cc
from tests.grant_support import server
from tests.livekit_socket import SocketServer
from tests.real_room import UP
from tests.test_presence_floor import _after_the_check, _press, _transferred

__all__ = ["server"]


@pytest.mark.parametrize(
    ("revoke", "removal", "after"),
    [
        ("fail", "fail", "ended floor_unverifiable"),
        ("ok", "fail", cc.STATE_AI_ACTIVE),
        ("fail", "ok", cc.STATE_AI_ACTIVE),
    ],
    ids=["nothing_answered", "revoke_answered", "removal_answered"],
)
async def test_back_with_a_microphone_never_subscribed_again(
    server: SocketServer, revoke: str, removal: str, after: str
) -> None:
    call, real = await _transferred(server)
    server.plan["UpdateParticipant"] = [revoke]
    server.plan["RemoveParticipant"] = [removal]
    there = real.lose_everybody(direct=False)
    since = asyncio.get_running_loop().time()
    press = _press(call, cc.EVENT_CAP_RETURN_TO_AI)
    await asyncio.sleep(0.4)
    for identity, sid in there.items():
        real.join(identity, sid, mic=False)
        real.publish(identity)
    real.state(UP)
    state = await _after_the_check(call, press, since)
    assert state == after
    assert ("ai.session_start" in call.log) == (after == cc.STATE_AI_ACTIVE)
