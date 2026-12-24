"""The limit paths that no other test reaches, over the real ``LiveKitAPI`` on a local socket."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from receptionist import call_contract as cc
from receptionist.call_wiring import CallShutdown
from receptionist.floor import FloorError
from receptionist.keepalive import SilenceKeepalive
from tests.grant_support import GUEST, STAFF, Call, server, short_limits, until
from tests.livekit_socket import SocketServer

__all__ = ["server", "short_limits"]


@pytest.mark.usefixtures("short_limits")
async def test_an_admission_stops_the_late_removal_of_that_person(server: SocketServer) -> None:
    """``supersede`` at A01."""
    server.plan["RemoveParticipant"] = ["stall"]
    call = Call(server)
    await call.escalated()
    with pytest.raises(TimeoutError):
        await call.ports.remove_participant(STAFF, 0)
    late = call.ports.floor._late[STAFF]
    await call.sup.staff_token_request(STAFF)
    await asyncio.wait({late}, timeout=0.1)
    assert late.cancelled()
    await call.close()


async def test_a_room_that_is_not_found_counts_as_deleted(server: SocketServer) -> None:
    server.plan["DeleteRoom"] = ["missing"]
    call = Call(server)
    await call.ports.delete_room()
    await call.ports.delete_room()
    assert server.methods() == ["DeleteRoom"]
    await call.close()


@pytest.mark.usefixtures("short_limits")
async def test_a_stalled_mute_is_given_up_and_the_revoke_stands(server: SocketServer) -> None:
    server.plan["MutePublishedTrack"] = ["stall"]
    call = Call(server)
    call.room.publish_audio(STAFF)
    async with asyncio.timeout(3):
        await call.ports.floor.mute(STAFF)
    await until(lambda: server.cancelled == ["MutePublishedTrack"])
    await call.close()


@pytest.mark.usefixtures("short_limits")
async def test_no_late_try_starts_after_the_shutdown(server: SocketServer) -> None:
    server.plan["RemoveParticipant"] = ["stall"]
    server.plan["DeleteRoom"] = ["stall"]
    call = Call(server)
    await call.ports.settle_late_tries(0.1)
    for work in (call.ports.remove_participant(STAFF, 0), call.ports.delete_room()):
        with pytest.raises(TimeoutError):
            await work
    await asyncio.sleep(0.5)
    assert server.methods() == ["RemoveParticipant", "DeleteRoom"]


class _Nothing:
    """The shutdown's other collaborators."""

    def __getattr__(self, name: str) -> Any:
        async def step(*_args: Any, **_kwargs: Any) -> None:
            return None

        return step


async def test_the_shutdown_waits_for_the_late_tries(server: SocketServer) -> None:
    order: list[str] = []
    other = _Nothing()

    class Ports:
        delete_room = other.aclose  # R2b: the shutdown deletes the room too

        async def settle_late_tries(self) -> None:
            order.append("late_tries")

    async def end_session(**_kwargs: Any) -> None:
        order.append("end_session")

    shutdown = CallShutdown(
        supervisor=SimpleNamespace(
            aclose=other.aclose,
            machine=SimpleNamespace(ctx=SimpleNamespace(end_reason=None)),
        ),
        usage_ledger=SimpleNamespace(emit=lambda: None, settle=other.settle),
        binder=None,
        binding=SimpleNamespace(reservation_id="res"),  # type: ignore[arg-type]
        lifecycle=other,  # type: ignore[arg-type]
        runtime=SimpleNamespace(close=end_session),
        trusted=other,
        frappe=other,
        handoff=lambda: None,
        endpoint=lambda: None,
        silence=SilenceKeepalive(),
        transcript=other,
        call_log=other,
        ports=Ports(),
    )
    await shutdown()
    assert order == ["end_session", "late_tries"]


async def test_a_grant_for_nobody_is_not_a_failed_grant(server: SocketServer) -> None:
    """``FloorError``: nothing was sent, so nobody is thrown out."""
    call = Call(server)
    await call.transferred()

    async def nobody(role: str) -> None:
        raise FloorError("no participant is bound")

    call.sup._floor.restore = nobody  # type: ignore[method-assign]
    await call.sup.staff_joined(STAFF, "s2")
    assert "floor.grant_failed" not in call.audits
    assert call.state == cc.STATE_TRANSFERRED
    await call.close()


@pytest.mark.usefixtures("short_limits")
async def test_one_stalled_removal_in_the_flush_does_not_skip_the_other(
    server: SocketServer,
) -> None:
    call = Call(server, end_flush_ms=200)
    await call.transferred()
    server.requests.clear()
    server.plan["RemoveParticipant"] = ["stall", "ok"]
    await call.sup._run_effect("lk.remove_participants:non_agent")
    sent = [body for method, body in server.requests if method == "RemoveParticipant"]
    assert any(GUEST.encode() in body for body in sent)
    assert any(STAFF.encode() in body for body in sent)
    await call.close()
