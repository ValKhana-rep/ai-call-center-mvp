"""Point 4: a grant retry never goes out for a connection that a newer one has replaced."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from receptionist import call_contract as cc
from receptionist.call_wiring import route_joined
from tests.grant_support import GUEST, STAFF, Call, grants, server, short_limits, until
from tests.livekit_socket import SocketServer

__all__ = ["server", "short_limits"]


def _join(call: Call, sid: str) -> asyncio.Task[None]:
    participant = SimpleNamespace(identity=STAFF, sid=sid)
    return asyncio.ensure_future(route_joined(call.sup, call.ports, GUEST, participant))


@pytest.mark.usefixtures("short_limits")
async def test_the_new_connection_gets_its_own_grant_and_no_retry_of_the_old(
    server: SocketServer,
) -> None:
    call = Call(server)
    await call.transferred()
    server.requests.clear()
    server.plan["UpdateParticipant"] = ["stall", "ok"]
    first = _join(call, "s2")  # connection A: T56 grants, and the answer does not come
    await until(lambda: server.requests)
    second = _join(call, "s3")  # connection B joins meanwhile
    await asyncio.gather(first, second)
    assert grants(server) == [True, True]  # A's one try, then B's own step
    assert "RemoveParticipant" not in server.methods()  # B is not thrown out for A
    assert call.state == cc.STATE_TRANSFERRED
    assert cc.TIMER_STAFF_GRACE not in call.sup.machine.ctx.timers
    await call.close()


@pytest.mark.usefixtures("short_limits")
async def test_a_new_connection_during_an_admission_fails_that_admission(
    server: SocketServer,
) -> None:
    """No row grants in ``staff_admitting`` on a reconnect: the person joins again from the hold."""
    call = Call(server)
    await call.escalated()
    await call.sup.staff_token_request(STAFF)
    server.plan["UpdateParticipant"] = ["ok", "stall", "ok"]
    await call.sup.staff_joined(STAFF, "s1")
    await until(lambda: len(grants(server)) == 2)
    await _join(call, "s2")
    await until(lambda: call.state == "initial_hold")
    assert grants(server).count(True) == 1
    await call.close()
