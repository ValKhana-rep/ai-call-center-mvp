"""One staff microphone at most (S1), no way back without a new admission for a person the worker
locked out (S2), and no confirmed grant for a connection that was replaced (S3)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from livekit.protocol.room import RoomParticipantIdentity, UpdateParticipantRequest

from receptionist import call_contract as cc
from receptionist.call_wiring import route_joined
from tests.grant_support import GUEST, STAFF, Call, grants, server, short_limits, until
from tests.livekit_socket import SocketServer

__all__ = ["server", "short_limits"]
SECOND_STAFF = "staff-2"


def _sent(server: SocketServer) -> list[tuple[str, str]]:
    """``(what, identity)`` of every grant and removal, in order."""
    out: list[tuple[str, str]] = []
    for method, body in server.requests:
        if method == "RemoveParticipant":
            out.append(("remove", RoomParticipantIdentity.FromString(body).identity))
        elif method == "UpdateParticipant":
            update = UpdateParticipantRequest.FromString(body)
            if update.permission.can_publish:
                out.append(("grant", update.identity))
    return out


async def _a_locked_out_and_unanswered(call: Call, server: SocketServer) -> None:
    """A's grant gets no answer (it may have worked), nor do the revoke and the removal."""
    server.plan["RemoveParticipant"] = ["stall"]
    await call.escalated()
    await call.sup.staff_token_request(STAFF)
    server.plan["UpdateParticipant"] = ["ok", "stall"]
    await call.sup.staff_joined(STAFF, "s1")
    await until(lambda: call.state == "initial_hold")
    await until(lambda: "lk.remove_failed" in call.audits)


@pytest.mark.usefixtures("short_limits")
@pytest.mark.parametrize("answered", [False, True])
async def test_nobody_else_is_granted_before_the_first_is_shown_silent(
    server: SocketServer, answered: bool
) -> None:
    call = Call(server, max_call_ms=600_000)
    await _a_locked_out_and_unanswered(call, server)
    await call.sup.staff_token_request(SECOND_STAFF)  # A01: the removal of A is tried, stalls
    await until(lambda: "floor.staff_unshown" in call.audits)
    server.requests.clear()
    # Unanswered: B's revoke and removal fail too, so nothing confirms anything about B.
    server.plan["UpdateParticipant"] = ["ok"] if answered else ["stall"]
    server.plan["RemoveParticipant"] = ["ok"] if answered else ["stall"]
    await call.sup.staff_joined(SECOND_STAFF, "s2")
    if answered:
        await until(lambda: ("grant", SECOND_STAFF) in _sent(server))
        sent = _sent(server)
        assert sent.index(("remove", STAFF)) < sent.index(("grant", SECOND_STAFF))
        assert call.sup._unshown == set()
    else:
        await until(lambda: call.state == "initial_hold")  # T45
        assert ("grant", SECOND_STAFF) not in _sent(server)
        assert call.sup._unshown == {STAFF}  # B was never granted
        assert "timer.dropped" not in call.audits
    await call.close()


@pytest.mark.usefixtures("short_limits")
async def test_a_locked_out_person_cannot_come_back_without_a_new_admission(
    server: SocketServer,
) -> None:
    """The removal fails, so their old room token works: the rejoin is removed, not granted."""
    call = Call(server)
    await _a_locked_out_and_unanswered(call, server)
    server.requests.clear()
    participant = SimpleNamespace(identity=STAFF, sid="s2")
    await asyncio.gather(
        route_joined(call.sup, call.ports, GUEST, participant), return_exceptions=True
    )
    assert call.state == "initial_hold"
    assert grants(server).count(True) == 0
    assert ("remove", STAFF) in _sent(server)
    await call.close()


@pytest.mark.usefixtures("short_limits")
async def test_a_join_alone_does_not_stop_the_removal(server: SocketServer) -> None:
    """The other half is ``test_an_admission_stops_the_late_removal_of_that_person``."""
    server.plan["RemoveParticipant"] = ["stall"]
    call = Call(server)
    await call.escalated()
    with pytest.raises(TimeoutError):
        await call.ports.remove_participant(STAFF, 0)
    late = call.ports.floor._late[STAFF]
    call.ports.floor.forget(STAFF)  # what a join does
    await asyncio.wait({late}, timeout=0.1)
    assert not late.cancelled()
    await call.close()


@pytest.mark.usefixtures("short_limits")
async def test_a_grant_answered_for_a_replaced_connection_commits_nothing(
    server: SocketServer,
) -> None:
    call = Call(server)
    await call.escalated()
    await call.sup.staff_token_request(STAFF)
    server.plan["UpdateParticipant"] = ["ok", 0.15, "ok"]
    await call.sup.staff_joined(STAFF, "s1")
    await until(lambda: len(grants(server)) == 2)
    call.ports.floor.forget(STAFF)  # a new connection, while the answer is on its way
    await until(lambda: call.state == "initial_hold")
    assert not call.sup.may_complete()
    await call.close()


async def test_a_grant_answered_for_a_replaced_connection_is_given_again_after_the_commit(
    server: SocketServer,
) -> None:
    call = Call(server)
    await call.transferred()
    server.requests.clear()
    server.plan["UpdateParticipant"] = [0.15, "ok"]
    call.ports.floor.forget(STAFF)
    first = asyncio.ensure_future(call.sup.staff_joined(STAFF, "s2"))
    await until(lambda: server.requests)
    participant = SimpleNamespace(identity=STAFF, sid="s3")
    second = asyncio.ensure_future(route_joined(call.sup, call.ports, GUEST, participant))
    await asyncio.gather(first, second)
    assert grants(server) == [True, True]
    assert call.state == cc.STATE_TRANSFERRED and "RemoveParticipant" not in server.methods()
    await call.close()
