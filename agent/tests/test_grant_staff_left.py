"""``staff.left`` says what happened: ``lost`` when the worker locked the person out itself."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from receptionist import call_contract as cc
from receptionist.call_wiring import LifecycleEvents
from tests.grant_support import STAFF, Call, server, short_limits, until
from tests.livekit_socket import SocketServer
from tests.test_entrypoint_wiring import _binding

__all__ = ["server", "short_limits"]


async def _transferred(server: SocketServer) -> tuple[Call, list[dict[str, Any]]]:
    """A transferred call whose ``staff.left`` records are collected."""
    call = Call(server, staff_grace_ms=200)
    await call.transferred()
    left: list[dict[str, Any]] = []

    class Recorder:
        def record(self, name: str, data: dict[str, Any], **_kwargs: Any) -> int:
            if name == "staff.left":
                left.append(data)
            return 1

    events = LifecycleEvents(
        recorder=Recorder(),  # type: ignore[arg-type]
        send=AsyncMock(),
        binding=_binding(),
        machine=lambda: call.sup.machine,
        model_sessions=lambda: 1,
        audit=call.audits.append,
    )
    events.requested()
    call.sup._on_transition = events.observe
    return call, left


@pytest.mark.usefixtures("short_limits")
async def test_a_person_the_worker_locked_out_is_recorded_as_lost(server: SocketServer) -> None:
    call, left = await _transferred(server)
    server.plan["UpdateParticipant"] = ["stall", "stall", "ok"]
    call.ports.floor.forget(STAFF)
    await call.sup.staff_joined(STAFF, "s2")  # T56, the grant fails: T54
    assert left == [{"how": "lost"}]
    await call.close()


async def test_a_staff_hang_up_is_still_recorded_as_left(server: SocketServer) -> None:
    call, left = await _transferred(server)
    await call.sup.staff_left(STAFF, "s1", "CLIENT_INITIATED")
    assert left == [{"how": "left"}]
    await call.close()


async def test_a_grace_that_runs_out_is_still_recorded_as_lost(server: SocketServer) -> None:
    call, left = await _transferred(server)
    await call.sup.staff_left(STAFF, "s1", "SIGNAL_CLOSE")
    await until(lambda: call.sup.machine.state in cc.RECOVERY_STATES or bool(left))
    assert left == [{"how": "lost"}]
    await call.close()
