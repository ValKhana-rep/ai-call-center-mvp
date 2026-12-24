"""L-87 (1): back from a full reconnect within the check, microphone published, not subscribed."""

from __future__ import annotations

import asyncio

import pytest

from receptionist import call_contract as cc
from tests.grant_support import server
from tests.livekit_socket import SocketServer
from tests.real_room import DOWN, UP
from tests.test_presence_floor import _after_the_check, _press, _transferred

__all__ = ["server"]


@pytest.mark.parametrize(
    ("revoke", "removal", "after"),
    [
        ("fail", "fail", "ended floor_unverifiable"),
        (0.8, "fail", cc.STATE_AI_ACTIVE),  # answered only after the return
        ("fail", 0.8, cc.STATE_AI_ACTIVE),
    ],
    ids=["nothing_answered", "revoke_answered", "removal_answered"],
)
async def test_back_with_a_microphone_never_subscribed_again(
    server: SocketServer, revoke: str | float, removal: str | float, after: str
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
    assert "ai.session_start" not in call.log  # nothing was answered before the return
    real.state(UP)
    state = await _after_the_check(call, press, since)
    assert state == after
    assert ("ai.session_start" in call.log) == (after == cc.STATE_AI_ACTIVE)


async def test_a_second_drop_before_the_microphone_is_subscribed_keeps_it_not_silent(
    server: SocketServer,
) -> None:
    """A full reconnect, then a short resume while the staff microphone is published again and
    not yet subscribed: nothing is answered, so the AI never starts beside them."""
    call, real = await _transferred(server)
    server.plan["UpdateParticipant"] = ["fail"]
    server.plan["RemoveParticipant"] = ["fail"]
    there = real.lose_everybody(direct=False)
    since = asyncio.get_running_loop().time()
    press = _press(call, cc.EVENT_CAP_RETURN_TO_AI)
    await asyncio.sleep(0.4)
    for identity, sid in there.items():
        real.join(identity, sid, mic=False)
        real.publish(identity)
    real.state(UP)
    await asyncio.sleep(0.1)
    real.state(DOWN)
    await asyncio.sleep(0.1)
    real.state(UP)
    state = await _after_the_check(call, press, since)
    assert state == "ended floor_unverifiable"
    assert "ai.session_start" not in call.log
