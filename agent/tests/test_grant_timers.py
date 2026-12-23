"""B1: no due timer is dropped on the way out of a failed grant."""

from __future__ import annotations

import pytest

from receptionist import call_contract as cc
from tests.grant_support import STAFF, Call, server, short_limits, until
from tests.livekit_socket import SocketServer

__all__ = ["server", "short_limits"]


@pytest.mark.usefixtures("short_limits")
@pytest.mark.parametrize(
    ("timer", "reason"), [("max_call_ms", "max_duration"), ("initial_hold_max_ms", None)]
)
async def test_a_timer_that_falls_due_during_the_tries_still_runs(
    server: SocketServer, timer: str, reason: str | None
) -> None:
    call = Call(server, **{timer: 400})
    await call.escalated()
    await call.sup.staff_token_request(STAFF)
    server.plan["UpdateParticipant"] = ["ok", "stall", "stall", "ok"]  # 0.6 s of tries
    await call.sup.staff_joined(STAFF, "s1")
    call.sup.arm_timers()
    if reason is None:
        await until(lambda: call.state in cc.RECOVERY_STATES or call.state == "ai_active")
    else:
        await until(lambda: call.sup.machine.ended)
        assert call.sup.machine.ctx.end_reason == reason
    assert "floor.grant_failed" in call.audits
    assert "timer.dropped" not in call.audits
    await call.close()
