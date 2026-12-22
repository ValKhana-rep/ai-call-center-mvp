"""The LiveKit room adapter, over fakes for the RoomService and the worker's room.

The fake records each request the adapter sends. The checks are the adapter's own rules: the
full permission object on every update (I2), no identical update sent twice in a row, the
revoke timestamp in wall-clock seconds (I3), NOT_FOUND as success on delete, and effects that
are dispatched by name without ever raising for an unhandled one.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any, cast

import pytest
from livekit import rtc
from livekit.api.twirp_client import ServerError, ServerErrorCode
from livekit.protocol.models import TrackSource
from livekit.protocol.room import (
    DeleteRoomRequest,
    MuteRoomTrackRequest,
    RoomParticipantIdentity,
    UpdateParticipantRequest,
    UpdateRoomMetadataRequest,
)

from receptionist import call_contract as cc
from receptionist.floor import FloorError, Permission, permission_for
from receptionist.room_adapter import LiveKitSupervisorPorts, proto_permission


class _RoomService:
    """Records each RoomService call; a queued exception for a method is raised once."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.failures: dict[str, list[Exception]] = {}

    def _take(self, name: str, request: Any) -> None:
        self.calls.append((name, request))
        queued = self.failures.get(name)
        if queued:
            raise queued.pop(0)

    async def update_participant(self, update: Any) -> None:
        self._take("update_participant", update)

    async def update_room_metadata(self, update: Any) -> None:
        self._take("update_room_metadata", update)

    async def remove_participant(self, remove: Any) -> None:
        self._take("remove_participant", remove)

    async def delete_room(self, delete: Any) -> None:
        self._take("delete_room", delete)

    async def mute_published_track(self, update: Any) -> None:
        self._take("mute_published_track", update)

    def requests(self, name: str) -> list[Any]:
        return [request for method, request in self.calls if method == name]


class _LocalParticipant:
    def __init__(self, publications: list[Any]) -> None:
        self.track_publications = {pub.sid: pub for pub in publications}
        self.unpublished: list[str] = []

    async def unpublish_track(self, sid: str) -> None:
        self.unpublished.append(sid)


def _pub(
    sid: str,
    *,
    kind: int = rtc.TrackKind.KIND_AUDIO,
    source: int = rtc.TrackSource.SOURCE_MICROPHONE,
    subscribed: bool = True,
    muted: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        sid=sid,
        kind=kind,
        source=source,
        subscribed=subscribed,
        muted=muted,
        track=object() if subscribed else None,
    )


def _remote(identity: str, publications: list[Any]) -> SimpleNamespace:
    return SimpleNamespace(
        identity=identity,
        track_publications={pub.sid: pub for pub in publications},
    )


def _room(
    local: list[Any] | None = None,
    remotes: dict[str, Any] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        name="room-1",
        local_participant=_LocalParticipant(local or []),
        remote_participants=remotes or {},
    )


async def _no_session() -> Any:
    raise AssertionError("no AI session is started in this test")


def _adapter(
    service: _RoomService | None = None,
    room: SimpleNamespace | None = None,
    **kwargs: Any,
) -> tuple[LiveKitSupervisorPorts, _RoomService, SimpleNamespace]:
    service = service or _RoomService()
    room = room or _room()
    api_client: Any = SimpleNamespace(room=service)
    ports = LiveKitSupervisorPorts(
        api_client,
        "room-1",
        cast(rtc.Room, room),
        start_session=_no_session,
        **kwargs,
    )
    return ports, service, room


# -- permissions (I2) ----------------------------------------------------------------------------

_ZERO_FIELDS = (
    "hidden",
    "recorder",
    "agent",
    "can_subscribe_metrics",
    "can_manage_agent_session",
)


async def test_update_sends_the_whole_permission_object_for_the_guest() -> None:
    ports, service, _ = _adapter()
    await ports.floor.set_permission("guest-1", permission_for(cc.ROLE_GUEST, publishing=True))

    [request] = service.requests("update_participant")
    assert isinstance(request, UpdateParticipantRequest)
    assert request.room == "room-1"
    assert request.identity == "guest-1"
    perm = request.permission
    assert perm.can_subscribe is True
    assert perm.can_publish is True
    assert perm.can_publish_data is True
    assert list(perm.can_publish_sources) == [TrackSource.MICROPHONE]
    assert perm.can_update_metadata is False
    for field in _ZERO_FIELDS:
        assert getattr(perm, field) is False, field


async def test_revoke_for_staff_removes_publish_and_data_and_sources() -> None:
    ports, service, _ = _adapter()
    await ports.floor.set_permission("staff-1", permission_for(cc.ROLE_STAFF, publishing=False))

    [request] = service.requests("update_participant")
    perm = request.permission
    assert perm.can_publish is False
    assert perm.can_publish_data is False
    assert list(perm.can_publish_sources) == []
    assert perm.can_subscribe is True
    for field in _ZERO_FIELDS:
        assert getattr(perm, field) is False, field


async def test_identical_permission_is_not_sent_twice_in_a_row() -> None:
    ports, service, _ = _adapter()
    revoke = permission_for(cc.ROLE_STAFF, publishing=False)
    await ports.floor.set_permission("staff-1", revoke)
    await ports.floor.set_permission("staff-1", revoke)
    assert len(service.requests("update_participant")) == 1

    await ports.floor.set_permission("staff-1", permission_for(cc.ROLE_STAFF, publishing=True))
    assert len(service.requests("update_participant")) == 2


async def test_a_failed_update_is_not_cached_and_is_sent_again() -> None:
    service = _RoomService()
    service.failures["update_participant"] = [ServerError("unknown", "boom", status=500)]
    ports, _, _ = _adapter(service)
    revoke = permission_for(cc.ROLE_STAFF, publishing=False)

    with pytest.raises(ServerError):
        await ports.floor.set_permission("staff-1", revoke)
    await ports.floor.set_permission("staff-1", revoke)
    assert len(service.requests("update_participant")) == 2


async def test_forget_lets_a_rejoined_participant_receive_the_next_update() -> None:
    ports, service, _ = _adapter()
    revoke = permission_for(cc.ROLE_STAFF, publishing=False)
    await ports.floor.set_permission("staff-1", revoke)
    ports.floor.forget("staff-1")
    await ports.floor.set_permission("staff-1", revoke)
    assert len(service.requests("update_participant")) == 2


def test_an_unknown_track_source_is_refused() -> None:
    bad = Permission(can_publish=True, can_publish_sources=("camera",), can_publish_data=False)
    with pytest.raises(FloorError):
        proto_permission(bad)


# -- removal and the revoke timestamp (I3) -------------------------------------------------------


async def test_remove_participant_revokes_with_wall_clock_seconds() -> None:
    ports, service, _ = _adapter()
    monotonic_like_ms = 987_654_321
    await ports.remove_participant("staff-1", monotonic_like_ms)

    [request] = service.requests("remove_participant")
    assert isinstance(request, RoomParticipantIdentity)
    assert request.room == "room-1"
    assert request.identity == "staff-1"
    assert abs(request.revoke_token_ts - time.time()) <= 60
    assert request.revoke_token_ts != monotonic_like_ms


async def test_remove_of_an_absent_participant_is_success() -> None:
    service = _RoomService()
    service.failures["remove_participant"] = [
        ServerError(ServerErrorCode.NOT_FOUND, "gone", status=404)
    ]
    ports, _, _ = _adapter(service)
    await ports.remove_participant("staff-1", 0)


async def test_remove_other_errors_are_raised() -> None:
    service = _RoomService()
    service.failures["remove_participant"] = [ServerError("unknown", "boom", status=500)]
    ports, _, _ = _adapter(service)
    with pytest.raises(ServerError):
        await ports.remove_participant("staff-1", 0)


# -- room and metadata ---------------------------------------------------------------------------


async def test_delete_room_sends_the_room_name() -> None:
    ports, service, _ = _adapter()
    await ports.delete_room()
    [request] = service.requests("delete_room")
    assert isinstance(request, DeleteRoomRequest)
    assert request.room == "room-1"


async def test_delete_room_not_found_is_success() -> None:
    service = _RoomService()
    service.failures["delete_room"] = [ServerError(ServerErrorCode.NOT_FOUND, "gone", status=404)]
    ports, _, _ = _adapter(service)
    await ports.delete_room()


async def test_write_metadata_sends_the_payload_as_text() -> None:
    ports, service, _ = _adapter()
    await ports.write_metadata(b'{"epoch":1}')
    [request] = service.requests("update_room_metadata")
    assert isinstance(request, UpdateRoomMetadataRequest)
    assert request.room == "room-1"
    assert request.metadata == '{"epoch":1}'


# -- floor reads and advisory mute ---------------------------------------------------------------


async def test_mute_sends_only_the_microphone_track_of_the_participant() -> None:
    staff = _remote(
        "staff-1",
        [
            _pub("TR_mic"),
            _pub("TR_cam", kind=rtc.TrackKind.KIND_VIDEO, source=rtc.TrackSource.SOURCE_CAMERA),
        ],
    )
    ports, service, _ = _adapter(room=_room(remotes={"staff-1": staff}))
    await ports.floor.mute("staff-1")

    [request] = service.requests("mute_published_track")
    assert isinstance(request, MuteRoomTrackRequest)
    assert request.identity == "staff-1"
    assert request.track_sid == "TR_mic"
    assert request.muted is True


async def test_a_failed_mute_is_advisory_and_does_not_raise() -> None:
    staff = _remote("staff-1", [_pub("TR_mic")])
    service = _RoomService()
    service.failures["mute_published_track"] = [ServerError("unknown", "boom", status=500)]
    ports, _, _ = _adapter(service, room=_room(remotes={"staff-1": staff}))
    await ports.floor.mute("staff-1")


async def test_mute_of_an_absent_participant_sends_nothing() -> None:
    ports, service, _ = _adapter()
    await ports.floor.mute("staff-1")
    assert service.requests("mute_published_track") == []


def test_an_absent_staff_participant_counts_as_silent() -> None:
    ports, _, _ = _adapter()
    assert ports.floor.staff_silent("staff-1") is True


def test_staff_with_live_microphone_is_not_silent_until_muted_or_unsubscribed() -> None:
    staff = _remote("staff-1", [_pub("TR_mic")])
    ports, _, _ = _adapter(room=_room(remotes={"staff-1": staff}))
    assert ports.floor.staff_silent("staff-1") is False

    muted = _remote("staff-1", [_pub("TR_mic", muted=True)])
    ports_muted, _, _ = _adapter(room=_room(remotes={"staff-1": muted}))
    assert ports_muted.floor.staff_silent("staff-1") is True


def test_the_ai_is_silent_only_without_a_local_audio_publication() -> None:
    ports, _, room = _adapter(
        room=_room(local=[_pub("AU_ai"), _pub("VI_ai", kind=rtc.TrackKind.KIND_VIDEO)])
    )
    assert ports.floor.ai_silent() is False
    room.local_participant.track_publications.pop("AU_ai")
    assert ports.floor.ai_silent() is True


async def test_unpublish_ai_audio_removes_audio_and_leaves_other_tracks() -> None:
    ports, _, room = _adapter(
        room=_room(local=[_pub("AU_ai"), _pub("VI_ai", kind=rtc.TrackKind.KIND_VIDEO)])
    )
    await ports.unpublish_ai_audio()
    assert room.local_participant.unpublished == ["AU_ai"]


# -- effects -------------------------------------------------------------------------------------


async def test_effects_are_dispatched_by_head_with_the_full_name() -> None:
    seen: list[str] = []

    async def record(name: str) -> None:
        seen.append(name)

    ports, _, _ = _adapter(effects={"ai.hold": record, "ai.say": record, "ledger.settle": record})
    await ports.effect("ai.hold")
    await ports.effect("ai.say:greeting")
    await ports.effect("ai.say_cut")
    await ports.effect("ledger.settle")
    assert seen == ["ai.hold", "ai.say:greeting", "ai.say_cut", "ledger.settle"]


async def test_an_unhandled_effect_is_audited_by_name_and_does_not_raise() -> None:
    audited: list[str] = []
    ports, _, _ = _adapter(audit=audited.append)
    await ports.effect("frappe.unregistered_probe")  # no worker handler is registered for it
    assert audited == ["effect.unhandled"]


async def test_a_tool_refusal_is_recorded_for_the_gate_and_audits_nothing() -> None:
    audited: list[str] = []
    ports, _, _ = _adapter(audit=audited.append)
    await ports.effect("ai.tool_refuse:book_slot")
    assert ports.tool_refused("book_slot") is True
    assert ports.tool_refused("other_tool") is False
    assert audited == []


async def test_a_handler_failure_propagates_to_the_supervisor_only() -> None:
    async def boom(_name: str) -> None:
        raise RuntimeError("handler failed")

    ports, _, _ = _adapter(effects={"ledger.settle": boom})
    with pytest.raises(RuntimeError):
        await ports.effect("ledger.settle")
