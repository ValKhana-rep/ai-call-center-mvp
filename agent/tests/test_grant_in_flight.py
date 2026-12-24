"""S4: the grant is for the connection its step is about. S5: while a grant is not settled, the
handoff's hold on the AI is not released."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from livekit import rtc

from receptionist import call_contract as cc
from receptionist.call_wiring import route_joined, route_left
from receptionist.config import ApiCredential
from receptionist.floor import FloorError, Reconnected
from tests.contract_fake import FakeSite
from tests.grant_support import (
    GUEST,
    STAFF,
    Call,
    grants,
    quick_rounds,
    server,
    short_limits,
    until,
)
from tests.handoff_support import STAFF_USER, live_mic
from tests.livekit_socket import SocketServer
from tests.test_grant_withdraw import _held_call, _mic

__all__ = ["quick_rounds", "server", "short_limits"]
HUNG_UP = rtc.DisconnectReason.CLIENT_INITIATED


def _participant(identity: str, sid: str, reason: int | None = None) -> Any:
    return SimpleNamespace(identity=identity, sid=sid, disconnect_reason=reason)


async def test_no_grant_for_a_connection_that_changed_while_it_waited(
    server: SocketServer,
) -> None:
    """S4: B on s1 waits for A to be shown silent, drops, and rejoins as s2."""
    server.plan["RemoveParticipant"] = [1.0, "ok"]
    call = Call(server)
    await call.escalated()
    call.sup._unshown = {"staff-a"}
    await call.sup.staff_token_request(STAFF)
    await until(lambda: not call.sup._unshown, 10)  # the admission's own removal of A
    call.sup._unshown = {"staff-a"}
    server.requests.clear()
    server.plan["RemoveParticipant"] = [1.0, "ok"]
    await call.sup.staff_joined(STAFF, "s1")
    await until(lambda: "RemoveParticipant" in server.methods())  # B's grant waits
    left = asyncio.ensure_future(route_left(call.sup, call.ports, GUEST, _participant(STAFF, "s1")))
    joined = asyncio.ensure_future(
        route_joined(call.sup, call.ports, GUEST, _participant(STAFF, "s2"))
    )
    await asyncio.wait_for(asyncio.gather(left, joined), 10)
    await until(lambda: "floor.grant_failed" in call.audits)
    assert True not in grants(server)
    assert STAFF not in call.sup._unshown  # never granted
    await call.close()


async def test_a_step_that_waited_for_the_lock_grants_nothing_to_a_later_connection(
    server: SocketServer,
) -> None:
    """The join notice for s1 waits behind a busy lock; s1 leaves and s2 joins before its step."""
    call = Call(server)
    await call.transferred()
    server.requests.clear()
    tasks: list[asyncio.Task[None]] = []
    async with call.sup._lock:
        for work in (
            route_joined(call.sup, call.ports, GUEST, _participant(STAFF, "s2")),
            route_left(call.sup, call.ports, GUEST, _participant(STAFF, "s2", HUNG_UP)),
            route_joined(call.sup, call.ports, GUEST, _participant(STAFF, "s3")),
        ):
            tasks.append(asyncio.ensure_future(work))
            await asyncio.sleep(0.01)
    await asyncio.wait_for(asyncio.gather(*tasks), 10)
    assert True not in grants(server)  # s2 was gone before its step
    await call.close()


@pytest.mark.parametrize("then", ["expiry", "mute_unmute"])
async def test_no_release_while_the_grant_is_not_settled(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    then: str,
) -> None:
    async with _held_call(server, site, credential, trusted_credential) as (call, h, hold, ses):
        server.plan["UpdateParticipant"] = ["ok", "stall", "stall", "ok"]
        h.room.join(STAFF_USER, live_mic())
        await call.sup.staff_joined(STAFF_USER, "s1")
        await until(lambda: True in grants(server) and hold.held)
        if then == "expiry":
            site.now += timedelta(minutes=6)  # the handoff withdraws and releases by itself
            await until(lambda: h.handoff._admission is None)
        else:
            _mic(h, STAFF_USER, muted=True)
        await h.settle()
        assert hold.held and ses.on == {"input": False, "output": False}
        if then == "mute_unmute":
            _mic(h, STAFF_USER, muted=False)
            await h.settle()
            assert hold.held
        await until(lambda: call.state == "initial_hold", 15)
        await h.settle()
        assert hold.held and ses.on == {"input": False, "output": False}


@pytest.mark.usefixtures("quick_rounds")
async def test_a_mute_during_a_grant_that_is_confirmed_holds_until_the_hold_limit(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    """The hold is the table's until T47, whoever muted."""
    async with _held_call(server, site, credential, trusted_credential) as (call, h, hold, ses):
        server.plan["UpdateParticipant"] = ["ok", 0.6, "ok"]
        h.room.join(STAFF_USER, live_mic())
        await call.sup.staff_joined(STAFF_USER, "s1")
        await until(lambda: True in grants(server) and hold.held)
        _mic(h, STAFF_USER, muted=True)
        await h.settle()
        await until(call.sup.may_complete, 10)
        await asyncio.sleep(0.2)  # a round of the release that waits
        assert hold.held and ses.on == {"input": False, "output": False}
        await call.past_the_hold_limit()
        await until(lambda: not hold.held, 5)
        assert ses.on == {"input": True, "output": True}


@pytest.mark.parametrize("ends", ["reconnected", "floor_error", "cancelled"])
async def test_a_waiting_release_is_not_lost_however_the_grant_ends(
    server: SocketServer, ends: str
) -> None:
    call = Call(server)
    await call.transferred()
    go = asyncio.Event()
    errors: dict[str, BaseException] = {
        "reconnected": Reconnected("changed"),
        "floor_error": FloorError("nobody"),
        "cancelled": asyncio.CancelledError(),
    }

    async def restore(_role: str) -> None:
        await go.wait()
        raise errors[ends]

    call.sup._floor.restore = restore  # type: ignore[assignment]
    grant = asyncio.ensure_future(call.sup.staff_joined(STAFF, "s2"))
    await asyncio.sleep(0.05)
    released: list[bool] = []
    call.sup.gate_release(lambda: released.append(True))
    await asyncio.sleep(0.05)
    assert released == []
    call.sup._machine.ctx.state = cc.STATE_ESCALATION_REQUESTED  # where a release is still wanted
    go.set()
    await asyncio.gather(grant, return_exceptions=True)
    await until(lambda: released == [True])
    assert not call.sup._lock.locked()
    await call.close()


@pytest.mark.usefixtures("short_limits")
async def test_a_changed_connection_on_a_committed_call_is_not_a_failed_grant(
    server: SocketServer,
) -> None:
    """The person reconnected and is healthy: nobody is revoked or removed."""
    call = Call(server)
    await call.transferred()
    server.requests.clear()
    async with call.sup._lock:
        participant = _participant(STAFF, "s2")
        joining = asyncio.ensure_future(route_joined(call.sup, call.ports, GUEST, participant))
        await asyncio.sleep(0.01)
        call.ports.floor.forget(STAFF)  # the connection changes before the step runs
    await joining
    assert "RemoveParticipant" not in server.methods()
    assert "floor.grant_failed" not in call.audits
    assert call.state == cc.STATE_TRANSFERRED
    await call.close()


@pytest.mark.usefixtures("short_limits")
async def test_a_grant_never_sent_does_not_leave_its_person_unshown(server: SocketServer) -> None:
    """The connection changed before the grant and neither the revoke nor the removal is
    answered: nothing was granted, so there is nothing to be shown silent about."""
    call = Call(server)
    await call.escalated()
    await call.sup.staff_token_request(STAFF)
    server.plan["UpdateParticipant"] = ["ok", "stall"]
    server.plan["RemoveParticipant"] = ["stall"]
    await call.sup.staff_joined(STAFF, "s1")
    call.ports.floor.forget(STAFF)
    await until(lambda: call.state == "initial_hold", 10)
    assert "floor.grant_failed" in call.audits and True not in grants(server)
    assert STAFF not in call.sup._unshown
    await call.close()


async def test_a_release_looks_at_the_grant_again_after_the_wait_for_silence(
    server: SocketServer,
) -> None:
    """A grant that starts while the release waits for somebody to be shown silent."""
    server.plan["RemoveParticipant"] = [1.0]
    call = Call(server)
    await call.connecting()
    call.sup._unshown = {"staff-2"}
    released: list[bool] = []
    call.sup.gate_release(lambda: released.append(True))
    await until(lambda: server.requests)
    async with call.sup._lock:
        call.sup._granting = True
        await asyncio.sleep(1.5)  # the removal is answered meanwhile
        assert released == []
        call.sup._granting = False
    await until(lambda: released)
    await call.close()
