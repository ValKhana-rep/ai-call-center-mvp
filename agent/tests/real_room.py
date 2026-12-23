"""The pinned ``livekit.rtc.Room`` fed with its own FFI events, so that the participant list and the
emits have the SDK's real order. No server or network is used."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from livekit import rtc
from livekit.protocol.models import DisconnectReason
from livekit.rtc._proto import handle_pb2, participant_pb2, room_pb2, track_pb2

from receptionist.call_wiring import route_joined, route_left, spawn_tracked

UP = rtc.ConnectionState.CONN_CONNECTED
DOWN = rtc.ConnectionState.CONN_RECONNECTING
LOST = rtc.ConnectionState.CONN_DISCONNECTED
UNKNOWN = DisconnectReason.Value("UNKNOWN_REASON")
HUNG_UP = DisconnectReason.Value("CLIENT_INITIATED")


def _handle() -> Any:
    return handle_pb2.FfiOwnedHandle(id=0)  # the invalid handle: nothing native is dropped


def wire_room(presence: Any, supervisor: Any, ports: Any, guest: str, tasks: set[Any]) -> None:
    """The room's notices to the supervisor, as ``agent.py`` registers them."""

    def joined(participant: Any) -> None:
        spawn_tracked(tasks, route_joined(supervisor, ports, guest, participant))

    def left(participant: Any) -> None:
        spawn_tracked(tasks, route_left(supervisor, ports, guest, participant))

    presence.on("participant_connected", joined)
    presence.on("participant_disconnected", left)
    presence.on(
        "connection_state_changed", lambda state: supervisor.room_away(state != UP)
    )
    for participant in list(presence.remote_participants.values()):
        joined(participant)


class RealRoom:
    """``join``, ``leave`` and ``state`` send what the FFI server sends."""

    def __init__(self) -> None:
        self.room = rtc.Room()
        self.room._local_participant = SimpleNamespace(  # type: ignore[assignment]
            identity="agent-local", track_publications={}
        )
        self.room._connection_state = UP
        self.people: dict[str, str] = {}  # identity -> sid, as the server sees them
        self.muted: set[str] = set()

    def _send(self, **message: Any) -> None:
        self.room._on_room_event(room_pb2.RoomEvent(**message))

    def join(self, identity: str, sid: str, *, mic: bool = True) -> None:
        self.people[identity] = sid
        info = participant_pb2.ParticipantInfo(
            sid=sid, identity=identity, kind=participant_pb2.PARTICIPANT_KIND_STANDARD
        )
        owned = participant_pb2.OwnedParticipant(handle=_handle(), info=info)
        self._send(participant_connected=room_pb2.ParticipantConnected(info=owned))
        if mic:
            self.publish(identity, muted=identity in self.muted)
            self.subscribe(identity)

    def publish(self, identity: str, *, muted: bool = False) -> None:
        info = track_pb2.TrackPublicationInfo(
            sid=self._track(identity),
            kind=track_pb2.KIND_AUDIO,
            source=track_pb2.SOURCE_MICROPHONE,
            muted=muted,
        )
        owned = track_pb2.OwnedTrackPublication(handle=_handle(), info=info)
        self._send(
            track_published=room_pb2.TrackPublished(
                participant_identity=identity, publication=owned
            )
        )

    def subscribe(self, identity: str) -> None:
        info = track_pb2.TrackInfo(sid=self._track(identity), kind=track_pb2.KIND_AUDIO)
        owned = track_pb2.OwnedTrack(handle=_handle(), info=info)
        self._send(
            track_subscribed=room_pb2.TrackSubscribed(participant_identity=identity, track=owned)
        )

    def _track(self, identity: str) -> str:
        return f"TR_{self.people[identity]}"

    def mute(self, identity: str, muted: bool = True) -> None:
        (self.muted.add if muted else self.muted.discard)(identity)
        event = room_pb2.TrackMuted if muted else room_pb2.TrackUnmuted
        message = event(participant_identity=identity, track_sid=self._track(identity))
        self._send(**{"track_muted" if muted else "track_unmuted": message})

    def unpublish(self, identity: str) -> None:
        sid = self._track(identity)
        self._send(
            track_unsubscribed=room_pb2.TrackUnsubscribed(
                participant_identity=identity, track_sid=sid
            )
        )
        self._send(
            track_unpublished=room_pb2.TrackUnpublished(
                participant_identity=identity, publication_sid=sid
            )
        )

    def leave(self, identity: str, reason: int = UNKNOWN) -> None:
        """The tracks go first, then the participant (the Rust SDK's order)."""
        if self.room.remote_participants[identity].track_publications:
            self.unpublish(identity)
        self._send(
            participant_disconnected=room_pb2.ParticipantDisconnected(
                participant_identity=identity, disconnect_reason=reason
            )
        )
        del self.people[identity]

    def state(self, state: int) -> None:
        self._send(connection_state_changed=room_pb2.ConnectionStateChanged(state=state))
        if state == DOWN:
            self._send(reconnecting=room_pb2.Reconnecting())

    def lose_everybody(self, *, direct: bool) -> dict[str, str]:
        """The first half of a full reconnect; returns who was there. ``direct``: the leaves come
        while the state still says connected."""
        there = dict(self.people)
        if not direct:
            self.state(DOWN)
        for identity in there:
            self.leave(identity)
        if direct:
            self.state(DOWN)
        return there

    def come_back(self, there: dict[str, str]) -> None:
        """The second half: the joins of those still in the room, then connected."""
        for identity, sid in there.items():
            self.join(identity, sid)
        self.state(UP)
