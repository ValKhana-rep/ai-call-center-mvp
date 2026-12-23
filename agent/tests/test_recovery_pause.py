"""P-354: a short LiveKit fault that answers fast with errors does not end a call: a pause lies
between the recovery tries. The real supervisor, adapter and ``LiveKitAPI`` on a local socket."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from receptionist import call_contract as cc
from receptionist import supervisor
from receptionist.call_wiring import route_joined
from tests.grant_support import GUEST, STAFF, Call, server, until
from tests.livekit_socket import SocketServer

__all__ = ["server"]
FOREVER = 600.0


async def _on_hold(call: Call) -> None:
    await call.transferred()
    await call.sup.capability("cap.hold", call.sup.machine.ctx.epoch)
    await until(lambda: call.sup.machine.ctx.verify == "none")
    assert call.state == "staff_hold"


async def _resume(call: Call) -> None:
    await call.sup.capability("cap.resume", call.sup.machine.ctx.epoch)


async def _reconnect(call: Call) -> None:
    participant = SimpleNamespace(identity=STAFF, sid="s2")
    await route_joined(call.sup, call.ports, GUEST, participant)


@pytest.mark.parametrize("way", ["resume", "reconnect"])
async def test_a_fault_of_a_second_that_heals_leaves_the_guest_with_the_ai(
    server: SocketServer, way: str
) -> None:
    call = Call(server)
    if way == "resume":
        await _on_hold(call)
    else:
        await call.transferred()
    call.log.clear()
    server.down(1.0)
    await (_resume if way == "resume" else _reconnect)(call)
    await until(lambda: call.state == cc.STATE_AI_ACTIVE or call.sup.machine.ended, 10)
    assert call.state == cc.STATE_AI_ACTIVE
    assert call.log.index("ai.session_start") < call.log.index("ai.say")
    await call.close()


async def test_a_fault_that_never_heals_still_ends_the_call(server: SocketServer) -> None:
    call = Call(server)
    await call.transferred()
    loop = asyncio.get_running_loop()
    server.down(FOREVER)
    call.log.clear()
    began = loop.time()
    await _reconnect(call)
    await until(lambda: call.sup.machine.ended, 10)
    assert call.sup.machine.ctx.end_reason == "recovery_failed"
    # One pause lies between the two tries of this path (T60, T64).
    assert 1.5 < loop.time() - began < 4.0
    assert "ai.session_start" not in call.log
    await call.close()


async def _paused(call: Call, server: SocketServer) -> None:
    """A committed call whose first recovery try has failed."""
    await call.transferred()
    server.down(FOREVER)
    await _reconnect(call)
    await until(lambda: "floor.staff_unshown" in call.audits)
    await asyncio.sleep(0.1)
    assert call.state in cc.RECOVERY_STATES


@pytest.mark.parametrize("how", ["hang_up", "aclose"])
async def test_a_hang_up_or_a_stop_during_the_pause_acts_at_once(
    server: SocketServer, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    monkeypatch.setattr(supervisor, "RECOVERY_RETRY_PAUSE_MS", 60_000, raising=False)
    call = Call(server)
    await _paused(call, server)
    async with asyncio.timeout(1.0):
        if how == "hang_up":
            await call.sup.guest_left("g1", "CLIENT_INITIATED")
            assert call.sup.machine.ctx.end_reason == "guest_hangup"
            await until(lambda: not call.sup._pauses, 0.5)
        else:
            await call.sup.aclose()
            assert not call.sup._pauses
    await call.close()


async def test_the_pause_never_outlives_the_recovery_start_timer(
    server: SocketServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(supervisor, "RECOVERY_RETRY_PAUSE_MS", 60_000, raising=False)
    call = Call(server, recovery_start_ms=800)
    await _paused(call, server)
    await until(lambda: call.sup.machine.ended, 5)
    assert call.sup.machine.ctx.end_reason == "recovery_failed"
    await until(lambda: not call.sup._pauses, 0.5)
    await call.close()
