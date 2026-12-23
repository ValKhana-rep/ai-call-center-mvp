"""LiveKit adapter for the supervisor and floor ports.

The supervisor and the floor controller talk only to the port protocols
(:class:`receptionist.supervisor.SupervisorPorts` and :class:`receptionist.floor.FloorPorts`).
This module implements them over the LiveKit server API (``RoomService``) and the worker's
``rtc.Room``. It is the only receptionist module that calls the room for the call's floor and
supervision. The call's own effects that need objects owned elsewhere (the conversation hold,
the session runtime, the usage ledger) are injected as handlers, not imported.

Every permission update sends the whole ``ParticipantPermission`` object. LiveKit replaces the
whole object on update, and an unset proto3 boolean is ``False``, so each field is set.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Final

from livekit import api, rtc
from livekit.api.twirp_client import ServerError, ServerErrorCode
from livekit.protocol.models import ParticipantPermission, TrackSource
from livekit.protocol.room import (
    DeleteRoomRequest,
    MuteRoomTrackRequest,
    RoomParticipantIdentity,
    UpdateParticipantRequest,
    UpdateRoomMetadataRequest,
)

from receptionist import handoff
from receptionist.floor import MICROPHONE, FloorError, Permission
from receptionist.supervisor import AISession

logger = logging.getLogger(__name__)

# The only source the floor grants. Keys are the floor's source names.
_TRACK_SOURCES: Final[Mapping[str, TrackSource]] = {
    MICROPHONE: TrackSource.MICROPHONE,
}

EffectHandler = Callable[[str], Awaitable[None]]


def proto_permission(permission: Permission) -> ParticipantPermission:
    """The full LiveKit permission object for a floor permission. Every field is set, so a
    later update can never leave an earlier value behind."""
    sources: list[TrackSource] = []
    for name in permission.can_publish_sources:
        source = _TRACK_SOURCES.get(name)
        if source is None:
            raise FloorError("unknown track source for a floor permission")
        sources.append(source)
    return ParticipantPermission(
        can_subscribe=permission.can_subscribe,
        can_publish=permission.can_publish,
        can_publish_data=permission.can_publish_data,
        can_publish_sources=sources,
        hidden=False,
        recorder=False,
        can_update_metadata=permission.can_update_metadata,
        agent=False,
        can_subscribe_metrics=False,
        can_manage_agent_session=False,
    )


def _is_not_found(exc: ServerError) -> bool:
    return exc.code == ServerErrorCode.NOT_FOUND


class LiveKitFloorPorts:
    """:class:`receptionist.floor.FloorPorts` over the room server and the worker's room."""

    def __init__(self, api_client: api.LiveKitAPI, room_name: str, room: rtc.Room) -> None:
        self._api = api_client
        self._room_name = room_name
        self._room = room
        # The last permission sent per identity. An identical update is skipped: a no-op
        # update can revoke the participant's token without reissuing it (livekit#4919).
        self._sent: dict[str, Permission] = {}

    def forget(self, identity: str) -> None:
        """Drop the cached permission for an identity that has left. A rejoining participant
        starts from the server's default permission, so the next update must be sent."""
        self._sent.pop(identity, None)

    async def set_permission(self, identity: str, permission: Permission) -> None:
        if self._sent.get(identity) == permission:
            return
        await self._api.room.update_participant(
            UpdateParticipantRequest(
                room=self._room_name,
                identity=identity,
                permission=proto_permission(permission),
            )
        )
        self._sent[identity] = permission

    async def mute(self, identity: str) -> None:
        """Advisory only: the room enforces the floor through the permission. A failed mute is
        logged and never changes the floor."""
        participant = self._room.remote_participants.get(identity)
        if participant is None:
            return
        for pub in list(participant.track_publications.values()):
            if pub.kind != rtc.TrackKind.KIND_AUDIO:
                continue
            if pub.source != rtc.TrackSource.SOURCE_MICROPHONE:
                continue
            try:
                await self._api.room.mute_published_track(
                    MuteRoomTrackRequest(
                        room=self._room_name,
                        identity=identity,
                        track_sid=pub.sid,
                        muted=True,
                    )
                )
            except ServerError as exc:
                logger.warning("advisory mute not applied (%s)", type(exc).__name__)

    def staff_silent(self, identity: str) -> bool:
        """An absent participant counts as silent: no audio can reach the caller."""
        participant = self._room.remote_participants.get(identity)
        return participant is None or handoff.is_silent(participant)

    def ai_silent(self) -> bool:
        """True when the agent has no local audio publication left."""
        return not any(
            pub.kind == rtc.TrackKind.KIND_AUDIO
            for pub in self._room.local_participant.track_publications.values()
        )


class LiveKitSupervisorPorts:
    """:class:`receptionist.supervisor.SupervisorPorts` over the room server and the room.

    ``start_session`` builds a fresh AI session each time (a closed realtime session cannot be
    reused). ``effects`` maps an effect head to a handler that receives the full effect name;
    the ``ai.say*`` family shares the ``ai.say`` key. ``revoke_grants`` is the handoff grant
    revocation run before any recovery session. ``audit`` receives event names only.
    """

    def __init__(
        self,
        api_client: api.LiveKitAPI,
        room_name: str,
        room: rtc.Room,
        *,
        start_session: Callable[[], Awaitable[AISession]],
        effects: Mapping[str, EffectHandler] | None = None,
        revoke_grants: Callable[[], Awaitable[None]] | None = None,
        audit: Callable[[str], None] | None = None,
    ) -> None:
        self._api = api_client
        self._room_name = room_name
        self._room = room
        self._start_session = start_session
        self._effects: dict[str, EffectHandler] = dict(effects or {})
        self._revoke_grants = revoke_grants
        self._audit_sink = audit
        self._tool_refusals: set[str] = set()
        # The call clock's zero: the state machine arms its timers as times on this clock.
        self._clock_zero = time.monotonic()
        self.floor = LiveKitFloorPorts(api_client, room_name, room)

    # -- the gate's read side --------------------------------------------------------------

    def tool_refused(self, tool: str) -> bool:
        """True once the call has refused ``tool`` (``ai.tool_refuse:<tool>``)."""
        return tool in self._tool_refusals

    # -- clock and audit -------------------------------------------------------------------

    def now_ms(self) -> int:
        """Milliseconds since this call's adapter was made (never the host's uptime)."""
        return int((time.monotonic() - self._clock_zero) * 1000)

    def audit(self, name: str) -> None:
        if self._audit_sink is not None:
            self._audit_sink(name)
        else:
            logger.debug("audit %s", name)

    # -- sessions and audio ----------------------------------------------------------------

    async def start_ai_session(self) -> AISession:
        return await self._start_session()

    async def unpublish_ai_audio(self) -> None:
        local = self._room.local_participant
        for pub in list(local.track_publications.values()):
            if pub.kind == rtc.TrackKind.KIND_AUDIO:
                await local.unpublish_track(pub.sid)

    async def revoke_pending_grants(self) -> None:
        if self._revoke_grants is not None:
            await self._revoke_grants()

    # -- participants and room -------------------------------------------------------------

    async def remove_participant(self, identity: str, revoke_token_ts_ms: int) -> None:
        """Remove and revoke the identity's token. LiveKit takes wall-clock seconds, which must
        be within 60 s of server time, so the supervisor's monotonic value is not used."""
        del revoke_token_ts_ms
        request = RoomParticipantIdentity(
            room=self._room_name,
            identity=identity,
            revoke_token_ts=int(time.time()),
        )
        self.floor.forget(identity)
        try:
            await self._api.room.remove_participant(request)
        except ServerError as exc:
            if not _is_not_found(exc):
                raise

    async def delete_room(self) -> None:
        try:
            await self._api.room.delete_room(DeleteRoomRequest(room=self._room_name))
        except ServerError as exc:
            if not _is_not_found(exc):
                raise

    async def write_metadata(self, payload: bytes) -> None:
        await self._api.room.update_room_metadata(
            UpdateRoomMetadataRequest(
                room=self._room_name,
                metadata=payload.decode("utf-8"),
            )
        )

    async def sleep_ms(self, ms: int) -> None:
        """Pause between finalization write retries (the call clock is monotonic)."""
        await asyncio.sleep(ms / 1000)

    # -- effects ---------------------------------------------------------------------------

    async def effect(self, name: str) -> None:
        """Run one call effect. Never raises for an effect this adapter does not handle: the
        name is audited and the call carries on."""
        head, _, arg = name.partition(":")
        if head == "ai.tool_refuse":
            self._tool_refusals.add(arg)
            return
        key = "ai.say" if head.startswith("ai.say") else head
        handler = self._effects.get(key)
        if handler is None:
            self.audit("effect.unhandled")
            logger.debug("effect not wired in this adapter: %s", head)
            return
        await handler(name)
