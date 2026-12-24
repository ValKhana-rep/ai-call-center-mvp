"""The time limit of every LiveKit call (A5, B7), with the real ``LiveKitAPI`` against a local
socket that accepts and never answers, answers late, or fails once."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest
from livekit import rtc
from livekit.protocol.room import RoomParticipantIdentity, UpdateParticipantRequest

from receptionist import call_contract as cc
from receptionist import room_adapter
from receptionist.call_state import CallStateSettings
from receptionist.floor import Reconnected, permission_for
from receptionist.room_adapter import LiveKitSupervisorPorts
from receptionist.supervisor import CallSupervisor
from tests.grant_support import GUEST, SHORT, STAFF, server, short_limits
from tests.livekit_socket import SocketRoom, SocketServer

__all__ = ["server", "short_limits"]


async def _no_session() -> Any:
    raise AssertionError("no AI session in these tests")


def _ports(
    server: SocketServer, room: SocketRoom | None = None, audits: list[str] | None = None
) -> LiveKitSupervisorPorts:
    return LiveKitSupervisorPorts(
        server.api,
        "room-1",
        room or SocketRoom(),  # type: ignore[arg-type]
        start_session=_no_session,
        audit=(audits if audits is not None else []).append,
    )


async def _until(true: Any, timeout_s: float = 5.0) -> None:
    async with asyncio.timeout(timeout_s):
        while not true():
            await asyncio.sleep(0.01)


async def _timed_out(work: Any, at_most: float = 1.5) -> None:
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(10):  # a call with no limit fails here, not after 300 s
            await work
    assert time.monotonic() - start < at_most


def _permissions(server: SocketServer) -> list[bool]:
    return [
        UpdateParticipantRequest.FromString(body).permission.can_publish
        for method, body in server.requests
        if method == "UpdateParticipant"
    ]


@pytest.fixture
def from_arrival(server: SocketServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """P-367/P-370: the limit covers the connect and the send too. One block of the loop longer
    than these short limits, before the send, and the server never sees the request. So the real
    limit starts once the request has arrived, and there is something to cancel."""
    within = room_adapter._within

    async def once_it_has_arrived(limit_s: float, call: Any) -> Any:
        before = len(server.requests)
        task = asyncio.ensure_future(call)
        try:
            await _until(lambda: len(server.requests) > before or task.done())
        except asyncio.CancelledError:
            task.cancel()  # cut off as the real limit's own call would be
            raise
        return await within(limit_s, task)

    monkeypatch.setattr(room_adapter, "_within", once_it_has_arrived)


def test_the_limits_are_the_specified_ones() -> None:
    assert (room_adapter.REVOKE_LIMIT_S, room_adapter.GRANT_LIMIT_S) == (2.0, 2.0)
    assert (room_adapter.GRANT_TRIES, room_adapter.REMOVE_LATE_TRIES) == (2, 3)
    assert (room_adapter.REMOVE_LIMIT_S, room_adapter.METADATA_LIMIT_S) == (2.0, 3.0)
    assert (room_adapter.UNPUBLISH_LIMIT_S, room_adapter.DELETE_LIMIT_S) == (2.0, 5.0)
    assert room_adapter.DELETE_TRIES == 3


@pytest.mark.usefixtures("short_limits", "from_arrival")
async def test_a_stalled_revoke_is_cancelled_after_one_attempt(server: SocketServer) -> None:
    server.plan["UpdateParticipant"] = ["stall"]
    ports = _ports(server)
    await _timed_out(ports.floor.set_permission(STAFF, permission_for("staff", publishing=False)))
    await _until(lambda: server.cancelled == ["UpdateParticipant"])  # cancelled, not left behind
    assert server.methods() == ["UpdateParticipant"]


@pytest.mark.usefixtures("short_limits", "from_arrival")
async def test_a_stalled_grant_is_tried_twice_and_the_revoke_after_it_is_sent(
    server: SocketServer,
) -> None:
    ports = _ports(server)
    off = permission_for("staff", publishing=False)
    await ports.floor.set_permission(STAFF, off)
    server.plan["UpdateParticipant"] = ["stall", "stall", "ok"]
    await _timed_out(ports.floor.set_permission(STAFF, permission_for("staff", publishing=True)))
    # The grant may have worked: the revoke is sent although it equals the last confirmed one.
    await ports.floor.set_permission(STAFF, off)
    assert _permissions(server) == [False, True, True, False]


@pytest.mark.usefixtures("short_limits")
async def test_a_grant_that_fails_once_succeeds(server: SocketServer) -> None:
    server.plan["UpdateParticipant"] = ["fail", "ok"]
    await _ports(server).floor.set_permission(STAFF, permission_for("staff", publishing=True))
    assert _permissions(server) == [True, True]


@pytest.mark.usefixtures("short_limits", "from_arrival")
async def test_no_second_grant_after_a_newer_step(server: SocketServer) -> None:
    server.plan["UpdateParticipant"] = ["stall"]
    ports = _ports(server)
    grant = asyncio.ensure_future(
        ports.floor.set_permission(STAFF, permission_for("staff", publishing=True))
    )
    await _until(lambda: server.requests)
    await ports.remove_participant(STAFF, 0)  # the handoff removes outside the supervisor's lock
    with pytest.raises(TimeoutError):
        await grant
    assert server.methods() == ["UpdateParticipant", "RemoveParticipant"]


@pytest.mark.parametrize("publishing", [True, False])
async def test_a_late_answer_for_the_old_connection_is_not_remembered(
    server: SocketServer, publishing: bool
) -> None:
    """A new connection joined (``forget``) while an update for the old one was on its way: the
    answer says nothing about the new one, so the same permission is sent again."""
    server.plan["UpdateParticipant"] = [0.2, "ok"]
    ports = _ports(server)
    permission = permission_for("staff", publishing=publishing)
    old = asyncio.ensure_future(ports.floor.set_permission(STAFF, permission))
    await _until(lambda: server.requests)
    ports.floor.forget(STAFF)
    if publishing:  # a grant answered for a replaced connection is not confirmed (S3)
        with pytest.raises(Reconnected):
            await old
    else:
        await old
    await ports.floor.set_permission(STAFF, permission)
    assert _permissions(server) == [publishing, publishing]
    await ports.floor.set_permission(STAFF, permission)  # confirmed now: not sent again
    assert len(server.requests) == 2


@pytest.mark.usefixtures("short_limits", "from_arrival")
async def test_a_stalled_removal_is_tried_again_outside_the_caller(server: SocketServer) -> None:
    server.plan["RemoveParticipant"] = ["stall", "fail", "ok"]
    audits: list[str] = []
    ports = _ports(server, audits=audits)
    await _timed_out(ports.remove_participant(STAFF, 0))
    await _until(lambda: len(server.requests) == 3)
    await ports.settle_late_tries(1)
    sent = [RoomParticipantIdentity.FromString(body) for _, body in server.requests]
    assert len({request.revoke_token_ts for request in sent}) == 1  # a later token stays valid
    assert "lk.remove_failed" not in audits


@pytest.mark.usefixtures("short_limits", "from_arrival")
async def test_a_removal_that_keeps_failing_gets_three_more_tries(server: SocketServer) -> None:
    server.plan["RemoveParticipant"] = ["stall"]
    audits: list[str] = []
    await _timed_out(_ports(server, audits=audits).remove_participant(STAFF, 0))
    await _until(lambda: "lk.remove_failed" in audits)
    assert server.methods() == ["RemoveParticipant"] * 4


@pytest.mark.parametrize("newer", ["admitted", "granted"])
@pytest.mark.usefixtures("short_limits", "from_arrival")
async def test_no_late_removal_of_somebody_admitted_again(server: SocketServer, newer: str) -> None:
    server.plan["RemoveParticipant"] = ["stall"]
    ports = _ports(server)
    await _timed_out(ports.remove_participant(STAFF, 0))
    await _until(lambda: len(server.requests) == 2)  # the first late try is in flight
    late = ports.floor._late[STAFF]
    if newer == "admitted":
        ports.supersede(STAFF)
    else:
        await ports.floor.set_permission(STAFF, permission_for("staff", publishing=True))
    await asyncio.wait({late}, timeout=SHORT / 3)
    assert late.cancelled()  # the request in flight is cut off at once, not at its limit
    await _until(lambda: server.cancelled.count("RemoveParticipant") == 2)
    await asyncio.sleep(SHORT * 2)
    assert server.methods().count("RemoveParticipant") == 2


@pytest.mark.usefixtures("short_limits", "from_arrival")
async def test_stalled_metadata_is_cancelled_with_no_retry(server: SocketServer) -> None:
    server.plan["UpdateRoomMetadata"] = ["stall"]
    await _timed_out(_ports(server).write_metadata(b"{}"))
    await _until(lambda: server.cancelled == ["UpdateRoomMetadata"])
    assert server.methods() == ["UpdateRoomMetadata"]


@pytest.mark.usefixtures("short_limits")
async def test_a_late_metadata_answer_inside_the_limit_is_taken(server: SocketServer) -> None:
    server.plan["UpdateRoomMetadata"] = [0.1]
    await _ports(server).write_metadata(b"{}")


@pytest.mark.usefixtures("short_limits")
async def test_a_stalled_unpublish_is_given_up(server: SocketServer) -> None:
    """B7: ``unpublish_track`` has no limit in the SDK."""

    async def never(sid: str) -> None:
        await asyncio.Event().wait()

    room = SocketRoom()
    room.local_participant = SimpleNamespace(
        track_publications={"TR_ai": SimpleNamespace(sid="TR_ai", kind=rtc.TrackKind.KIND_AUDIO)},
        unpublish_track=never,
    )
    audits: list[str] = []
    async with asyncio.timeout(5):
        await _ports(server, room, audits).unpublish_ai_audio()
    assert audits == ["lk.unpublish_timeout"]


@pytest.mark.usefixtures("short_limits", "from_arrival")
async def test_a_stalled_delete_gets_one_try_inline_and_two_more_after(
    server: SocketServer,
) -> None:
    server.plan["DeleteRoom"] = ["stall", "stall", "ok"]
    ports = _ports(server)
    await _timed_out(ports.delete_room())
    await ports.settle_late_tries(5)
    assert server.methods() == ["DeleteRoom"] * 3
    await ports.delete_room()  # deleted: nothing more is sent
    assert server.methods() == ["DeleteRoom"] * 3


@pytest.mark.usefixtures("short_limits", "from_arrival")
async def test_the_shutdown_cancels_the_tries_it_does_not_wait_for(server: SocketServer) -> None:
    server.plan["DeleteRoom"] = ["stall"]
    ports = _ports(server)
    await _timed_out(ports.delete_room())
    await _until(lambda: len(server.requests) == 2)
    await ports.settle_late_tries(0.05)
    await _until(lambda: server.cancelled.count("DeleteRoom") == 2)
    assert server.methods() == ["DeleteRoom"] * 2


async def _staff_hold(
    server: SocketServer, room: SocketRoom, audits: list[str]
) -> tuple[CallSupervisor, LiveKitSupervisorPorts]:
    """A transferred call that the staff member holds, over the real adapter."""
    ports = _ports(server, room, audits)
    sup = CallSupervisor(
        ports,
        call_key="call-" + "0" * 30,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping({}),
    )
    await sup.guest_joined(GUEST, "g1")
    await sup.escalate(live=True, recipients=1)
    await sup.submit(sup.event(cc.EVENT_AI_LINE_DONE))
    await sup.staff_token_request(STAFF)
    await sup.staff_joined(STAFF, "s1")
    await _until(lambda: sup.machine.ctx.floor == cc.FLOOR_STAFF)
    await sup.submit(sup.event(cc.EVENT_ADMISSION_COMPLETED))
    await sup.capability("cap.hold", sup.machine.ctx.epoch)
    await _until(lambda: sup.machine.ctx.verify == "none")
    assert sup.machine.state == "staff_hold"
    return sup, ports


@pytest.mark.usefixtures("from_arrival")
async def test_the_longest_row_under_the_lock_is_bounded(server: SocketServer) -> None:
    """The resume with every LiveKit call stalled, with the real limits: two grants, then the
    revoke and the removal of the way out, then T54's removal. 10 s of limits."""
    room = SocketRoom()
    audits: list[str] = []
    sup, ports = await _staff_hold(server, room, audits)
    room.publish_audio(STAFF)
    for method in ("UpdateParticipant", "MutePublishedTrack", "RemoveParticipant"):
        server.plan[method] = ["stall"]
    start = time.monotonic()
    async with asyncio.timeout(30):
        await sup.capability("cap.resume", sup.machine.ctx.epoch)
    took = time.monotonic() - start
    assert 9.9 < took < 11.5, took
    assert "floor.grant_failed" in audits
    # T54 at once. Its removal stalls too and uses up the silence window: fail closed.
    await _until(lambda: sup.machine.ended)
    assert sup.machine.ctx.end_reason == "floor_unverifiable"
    await sup.aclose()
    await ports.settle_late_tries(0.1)


@pytest.mark.usefixtures("short_limits", "from_arrival")
async def test_a_grant_that_fails_twice_on_resume_goes_back_to_the_ai_at_once(
    server: SocketServer,
) -> None:
    audits: list[str] = []
    sup, ports = await _staff_hold(server, SocketRoom(), audits)
    server.plan["UpdateParticipant"] = ["stall", "stall", "ok"]
    server.requests.clear()
    await sup.capability("cap.resume", sup.machine.ctx.epoch)
    assert sup.machine.state in cc.RECOVERY_STATES
    assert sup.machine.ctx.recovery_reason == "staff_left"
    assert _permissions(server) == [True, True, False]  # granted twice, then revoked
    assert "RemoveParticipant" in server.methods()
    await sup.aclose()
    await ports.settle_late_tries(0.1)


@pytest.mark.usefixtures("short_limits", "from_arrival")
async def test_a_grant_that_fails_twice_during_admission_is_a_failed_admission(
    server: SocketServer,
) -> None:
    audits: list[str] = []
    ports = _ports(server, audits=audits)
    sup = CallSupervisor(ports, call_key="call-" + "0" * 30, guest_identity=GUEST)
    await sup.guest_joined(GUEST, "g1")
    await sup.escalate(live=True, recipients=1)
    await sup.submit(sup.event(cc.EVENT_AI_LINE_DONE))
    await sup.staff_token_request(STAFF)
    server.plan["UpdateParticipant"] = ["ok", "stall", "stall", "ok"]
    await sup.staff_joined(STAFF, "s1")
    await _until(lambda: sup.machine.state == "initial_hold")  # T45
    assert _permissions(server) == [False, True, True, False]
    assert server.methods().count("RemoveParticipant") == 1
    assert "admission.released" in audits
    await sup.aclose()
    await ports.settle_late_tries(0.1)


@pytest.mark.usefixtures("short_limits", "from_arrival")
async def test_a_removal_asked_again_leaves_the_late_tries_running(server: SocketServer) -> None:
    """P-364: the supervisor's repeated ask neither restarts nor cancels the late tries."""
    server.plan["RemoveParticipant"] = ["stall", "fail", "fail"]
    ports = _ports(server)
    await _timed_out(ports.remove_participant(STAFF, 0))
    late = ports.floor._late[STAFF]
    server.plan["RemoveParticipant"] = ["ok"]
    await ports.remove_again(STAFF, 0)
    assert ports.floor._late[STAFF] is late and not late.cancelled()
    await ports.settle_late_tries(1.0)
