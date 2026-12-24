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
from typing import Any, Final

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

from receptionist import call_contract as cc
from receptionist import handoff, presence
from receptionist.floor import (
    MICROPHONE,
    FloorError,
    Permission,
    Reconnected,
    permission_for,
)
from receptionist.supervisor import AISession

logger = logging.getLogger(__name__)

# The only source the floor grants. Keys are the floor's source names.
_TRACK_SOURCES: Final[Mapping[str, TrackSource]] = {
    MICROPHONE: TrackSource.MICROPHONE,
}

EffectHandler = Callable[[str], Awaitable[None]]
# Whether the held AI is silent, given every local audio publication.
HeldSilent = Callable[[list[Any]], bool]

# The time limit of each kind of LiveKit call. The job's shared HTTP session allows 300 s, so
# without these one stalled request holds the supervisor's lock, and with it the whole call. A
# call that reaches its limit is cancelled, never left running. The SDK replays a request only
# inside the limit (api/_failover.py), so a stalled request gets one attempt per try made here.
#
# Revoke and mute, under the lock: the silence check decides afterwards (fail closed).
REVOKE_LIMIT_S: Final = 2.0
# The advisory mute proves nothing: one short limit for all of a person's tracks together.
MUTE_LIMIT_S: Final = 0.5
# Grant, under the lock: staff who cannot be heard must not leave the guest in silence.
GRANT_LIMIT_S: Final = 2.0
GRANT_TRIES: Final = 2
# Remove, under the lock: one try. The same request revokes the token, so it is tried again, but
# outside the lock.
REMOVE_LIMIT_S: Final = 2.0
REMOVE_LATE_TRIES: Final = 3
# Room metadata, in its own task; the retries are the supervisor's.
METADATA_LIMIT_S: Final = 3.0
# Unpublishing our own track has no limit in the SDK (rtc/participant.py). Output is off already.
UNPUBLISH_LIMIT_S: Final = 2.0
# Delete the room: one try in the step, the further tries outside the lock. The server's own empty
# timeout is the last line.
DELETE_LIMIT_S: Final = 5.0
DELETE_PAUSES_S: Final = (1.0, 2.0)  # before the second and the third try
DELETE_TRIES: Final = 1 + len(DELETE_PAUSES_S)
# How long the shutdown waits for the tries still running outside the lock: both pauses
# (DELETE_PAUSES_S, 1 + 2 s) and both late tries (DELETE_LIMIT_S, 5 s each).
LATE_TRIES_SETTLE_S: Final = 13.0


async def _within(limit_s: float, call: Awaitable[Any]) -> Any:
    """Await ``call`` for at most ``limit_s``; past it the call is cancelled (TimeoutError)."""
    async with asyncio.timeout(limit_s):
        return await call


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

    def __init__(
        self,
        api_client: api.LiveKitAPI,
        room_name: str,
        room: rtc.Room,
        held_silent: HeldSilent | None = None,
    ) -> None:
        self._held_silent = held_silent
        self._api = api_client
        self._room_name = room_name
        self._room = room
        # The last permission sent per identity. An identical update is skipped: a no-op
        # update can revoke the participant's token without reissuing it (livekit#4919).
        self._sent: dict[str, Permission] = {}
        # The number of the newest step about each identity, and the late tries still running for
        # it. A newer step cancels them: a late try never undoes what came after it.
        self._steps: dict[str, int] = {}
        self._late: dict[str, asyncio.Task[None]] = {}
        # How often each identity's memory was dropped: an answer to a request sent before that
        # is about an earlier connection, and is not remembered.
        self._forgotten: dict[str, int] = {}

    def forget(self, identity: str) -> None:
        """Drop the cached permission for an identity that has left. A rejoining participant
        starts from the server's default permission, so the next update must be sent."""
        self._sent.pop(identity, None)
        self._forgotten[identity] = self._forgotten.get(identity, 0) + 1

    def connection(self, identity: str) -> int:
        """Changes each time a connection of ``identity`` joins or leaves."""
        return self._forgotten.get(identity, 0)

    def supersede(self, identity: str) -> int:
        """A newer step about ``identity`` begins: older late tries are cancelled. Returns the
        new step's number."""
        late = self._late.pop(identity, None)
        if late is not None:
            late.cancel()
        step = self._steps.get(identity, 0) + 1
        self._steps[identity] = step
        return step

    def is_current(self, identity: str, step: int) -> bool:
        return self._steps.get(identity) == step

    async def set_permission(self, identity: str, permission: Permission) -> None:
        if self._sent.get(identity) == permission:
            return
        request = UpdateParticipantRequest(
            room=self._room_name,
            identity=identity,
            permission=proto_permission(permission),
        )
        step = self.supersede(identity)
        # Unknown until confirmed: a request that was cut off may still have been applied, so the
        # next update is sent even when it equals the last confirmed one.
        self._sent.pop(identity, None)
        connection = self._forgotten.get(identity, 0)
        grant = permission.can_publish
        limit, tries = (GRANT_LIMIT_S, GRANT_TRIES) if grant else (REVOKE_LIMIT_S, 1)
        for attempt in range(1, tries + 1):
            try:
                await _within(limit, self._api.room.update_participant(request))
                break
            except Exception as exc:
                # No second try once a newer step (a removal) has started, nor once another
                # connection of this identity has joined or this one has left.
                current = self.is_current(identity, step)
                if grant and current and self._forgotten.get(identity, 0) != connection:
                    raise Reconnected("the connection changed during the grant") from exc
                if attempt == tries or not current:
                    raise
                logger.warning("permission update not confirmed (%s)", type(exc).__name__)
        if grant and self._forgotten.get(identity, 0) != connection:
            # Answered, but for a connection that is gone: the one here now may have no
            # microphone, so nothing is confirmed.
            raise Reconnected("the connection changed during the grant")
        if self.is_current(identity, step) and self._forgotten.get(identity, 0) == connection:
            self._sent[identity] = permission

    async def mute(self, identity: str) -> None:
        """Advisory only: the room enforces the floor through the permission. A failed mute is
        logged and never changes the floor."""
        participant = self._room.remote_participants.get(identity)
        if participant is None:
            return
        try:
            async with asyncio.timeout(MUTE_LIMIT_S):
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
        except TimeoutError as exc:
            logger.warning("advisory mute not applied (%s)", type(exc).__name__)

    def staff_silent(self, identity: str) -> bool:
        """An absent or muted participant counts as silent: no audio can reach the caller. While
        the worker's own connection is not up (the list is then a cache), or the participant is
        only listed as last seen, a server answer that they may not publish shows it too."""
        participant = presence.heard_in(self._room, identity)
        if participant is None or handoff.is_silent(participant):
            return True
        return self._denied_while_away(identity)

    def _denied_while_away(self, identity: str) -> bool:
        """The list is a cache or shows them as last seen, and the server confirmed, after the
        last grant and for this connection, that they may not publish."""
        state = getattr(self._room, "connection_state", rtc.ConnectionState.CONN_CONNECTED)
        sent = self._sent.get(identity)
        down = state != rtc.ConnectionState.CONN_CONNECTED
        down = down or presence.stands_in(self._room, identity)
        return down and sent is not None and not sent.can_publish

    def microphone_gone(self, identity: str) -> bool:
        """Absent, with no microphone track at all, or denied while the list cannot show it."""
        participant = presence.heard_in(self._room, identity)
        return (
            participant is None
            or not any(
                pub.kind == rtc.TrackKind.KIND_AUDIO
                and pub.source == rtc.TrackSource.SOURCE_MICROPHONE
                for pub in participant.track_publications.values()
            )
            or self._denied_while_away(identity)
        )

    def ai_silent(self) -> bool:
        """True when the agent has no local audio publication left, or ``held_silent`` shows that
        the held AI is silent on the ones it has."""
        published = [
            pub
            for pub in self._room.local_participant.track_publications.values()
            if pub.kind == rtc.TrackKind.KIND_AUDIO
        ]
        return not published or (self._held_silent is not None and self._held_silent(published))


class LiveKitSupervisorPorts:
    """:class:`receptionist.supervisor.SupervisorPorts` over the room server and the room.

    ``start_session`` builds a fresh AI session each time (a closed realtime session cannot be
    reused). ``effects`` maps an effect head to a handler that receives the full effect name;
    the ``ai.say*`` family shares the ``ai.say`` key. ``revoke_grants`` is the handoff grant
    revocation run before any recovery session. ``audit`` receives event names only.
    ``held_silent`` answers for a held AI whose track is still published; without it such an AI
    is never silent.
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
        held_silent: HeldSilent | None = None,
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
        self.floor = LiveKitFloorPorts(api_client, room_name, room, held_silent)
        self._room_deleted = False
        self._delete_late: asyncio.Task[None] | None = None
        self._late_closed = False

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
                try:
                    await _within(UNPUBLISH_LIMIT_S, local.unpublish_track(pub.sid))
                except TimeoutError:
                    logger.warning("ai audio not unpublished in time")
                    self.audit("lk.unpublish_timeout")

    async def revoke_pending_grants(self) -> None:
        if self._revoke_grants is not None:
            await self._revoke_grants()

    # -- participants and room -------------------------------------------------------------

    async def remove_participant(self, identity: str, revoke_token_ts_ms: int) -> None:
        """Remove and revoke the identity's token. LiveKit takes wall-clock seconds, which must
        be within 60 s of server time, so the supervisor's monotonic value is not used. One try
        here; a failed one raises, and further tries run outside the lock until a newer step
        about this identity begins."""
        del revoke_token_ts_ms
        request = RoomParticipantIdentity(
            room=self._room_name,
            identity=identity,
            revoke_token_ts=int(time.time()),
        )
        sent = self.floor._sent.get(identity)
        self.floor.forget(identity)
        if sent is not None and not sent.can_publish:
            self.floor._sent[identity] = sent  # an answered revoke stays true until a join
        step = self.floor.supersede(identity)
        try:
            await self._remove_once(request)
        except Exception:
            # The late tries keep the first revoke time: a token minted later stays valid.
            if not self._late_closed and self.floor.is_current(identity, step):
                self.floor._late[identity] = asyncio.ensure_future(self._remove_late(request, step))
            raise

    async def remove_again(self, identity: str, revoke_token_ts_ms: int) -> None:
        """One more try beside whatever already runs for ``identity`` (P-364): it cancels no
        late try and starts none."""
        del revoke_token_ts_ms
        request = RoomParticipantIdentity(
            room=self._room_name, identity=identity, revoke_token_ts=int(time.time())
        )
        await self._remove_once(request)

    async def _remove_once(self, request: RoomParticipantIdentity) -> None:
        connection = self.floor.connection(request.identity)
        try:
            await _within(REMOVE_LIMIT_S, self._api.room.remove_participant(request))
        except ServerError as exc:
            if not _is_not_found(exc):
                raise
        if self.floor.connection(request.identity) == connection:  # removed: it cannot publish
            self.floor._sent[request.identity] = permission_for(cc.ROLE_STAFF, publishing=False)

    async def _remove_late(self, request: RoomParticipantIdentity, step: int) -> None:
        for _ in range(REMOVE_LATE_TRIES):
            if not self.floor.is_current(request.identity, step):
                return
            try:
                await self._remove_once(request)
                return
            except Exception as exc:
                logger.warning("participant not removed (%s)", type(exc).__name__)
                await asyncio.sleep(REMOVE_LIMIT_S / 4)
        self.audit("lk.remove_failed")

    def supersede(self, identity: str) -> None:
        """``identity`` is admitted again: no late removal may reach it."""
        self.floor.supersede(identity)

    async def delete_room(self) -> None:
        """One try; a failed one raises, and further tries run outside the lock. A room that is
        not found is deleted."""
        if self._room_deleted:
            return
        try:
            await self._delete_once()
        except Exception:
            if not self._late_closed and self._delete_late is None:
                self._delete_late = asyncio.ensure_future(self._delete_again())
            raise

    async def _delete_once(self) -> None:
        try:
            await _within(
                DELETE_LIMIT_S,
                self._api.room.delete_room(DeleteRoomRequest(room=self._room_name)),
            )
        except ServerError as exc:
            if not _is_not_found(exc):
                raise
        self._room_deleted = True

    async def _delete_again(self) -> None:
        for pause in DELETE_PAUSES_S:
            await asyncio.sleep(pause)
            if self._room_deleted:
                return
            try:
                await self._delete_once()
                return
            except Exception as exc:
                logger.warning("room not deleted (%s)", type(exc).__name__)
        self.audit("lk.delete_failed")

    async def settle_late_tries(self, timeout_s: float = LATE_TRIES_SETTLE_S) -> None:
        """The shutdown's last wait for the tries outside the lock; what is still running after
        it is cancelled, and no further one starts."""
        self._late_closed = True
        tasks = [task for task in (self._delete_late, *self.floor._late.values()) if task]
        if not tasks:
            return
        _, running = await asyncio.wait(tasks, timeout=timeout_s)
        for task in running:
            task.cancel()
        if running:
            await asyncio.wait(running)

    async def write_metadata(self, payload: bytes) -> None:
        await _within(
            METADATA_LIMIT_S,
            self._api.room.update_room_metadata(
                UpdateRoomMetadataRequest(
                    room=self._room_name,
                    metadata=payload.decode("utf-8"),
                )
            ),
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
