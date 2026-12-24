"""Who is really in the room (P-363): the one source of "present, gone, unknown".

A full reconnect of the worker reports every remote participant as gone, although they are still
in the call, and the SDK's list is empty until the new session has joined. ``RoomPresence`` stands
for ``rtc.Room`` for everything that reads the list or a join or leave notice:

- A leave with no reason (the SDK's ``UNKNOWN_REASON``) waits :data:`SETTLE_S` for a reconnect
  notice; a leave with a reason acts at once. A microphone taken down waits the same, because
  the SDK takes a person's tracks down before it reports them gone.
- While somebody waits, or the worker's connection is not up, ``connection_state`` says so
  (nothing is proven), and they stay listed as they were.
- Once the worker is connected the new list decides: missing is a leave, the same sid is nothing,
  a new sid is a leave and a join.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any, Final

from livekit import rtc

logger = logging.getLogger(__name__)

SETTLE_S: Final = 0.5
# After a reconnect the microphone of somebody who stayed is subscribed again: until then, and at
# most this long, what was there before stands.
RETURN_AUDIO_S: Final = 2.0

_UP: Final = rtc.ConnectionState.CONN_CONNECTED
_LOSSES: Final = ("track_unpublished", "track_unsubscribed")
_TRACK_EVENTS: Final = (
    "track_published",
    "track_subscribed",
    "track_muted",
    "track_unmuted",
    *_LOSSES,
)


@dataclass
class _Track:
    sid: str | None
    kind: int
    source: int
    subscribed: bool
    muted: bool
    track: object | None


@dataclass
class _Person:
    """A participant as last seen: the SDK empties its own objects as it takes them down."""

    identity: str
    sid: str | None
    kind: int
    track_publications: dict[str, _Track]
    disconnect_reason: int | None = None


def _seen(participant: Any) -> _Person:
    tracks = {
        key: _Track(
            getattr(pub, "sid", None),
            pub.kind,
            pub.source,
            pub.subscribed,
            pub.muted,
            pub.track,
        )
        for key, pub in getattr(participant, "track_publications", {}).items()
    }
    kind = getattr(participant, "kind", rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD)
    return _Person(participant.identity, getattr(participant, "sid", None), kind, tracks)


def _microphones(participant: Any) -> list[Any]:
    return [
        pub
        for pub in participant.track_publications.values()
        if pub.kind == rtc.TrackKind.KIND_AUDIO and pub.source == rtc.TrackSource.SOURCE_MICROPHONE
    ]


def _not_back_yet(before: _Person, now: Any) -> bool:
    """A live microphone was there, and the new one is neither subscribed nor muted."""
    live = any(pub.subscribed and not pub.muted for pub in _microphones(before))
    return live and not any(
        pub.muted or (pub.subscribed and pub.track is not None) for pub in _microphones(now)
    )


class RoomPresence:
    """``rtc.Room`` as the call reads it: the participants, the connection state and the events."""

    def __init__(self, room: Any, *, counts: Callable[[str], bool] = lambda _: True) -> None:
        self._room = room
        # Whose wait leaves the whole connection unproven: the guest and the staff of the call.
        self._counts = counts
        self._handlers: dict[str, list[Callable[..., Any]]] = {}
        self._people: dict[str, _Person] = {}
        # Who waits for a decision: (they were reported gone, the timer that ends the wait).
        self._held: dict[str, tuple[bool, asyncio.TimerHandle | None]] = {}
        self._listening = self._listening_to_tracks = False
        # Who is back after a reconnect and whose microphone is not yet subscribed again.
        self._returning: set[str] = set()

    # -- what is read --------------------------------------------------------------------------

    @property
    def remote_participants(self) -> Mapping[str, Any]:
        real: Mapping[str, Any] = self._room.remote_participants
        if not self._held:
            return real
        return {**real, **{identity: self._people[identity] for identity in self._held}}

    @property
    def connection_state(self) -> int:
        """Not connected while the worker's connection is not up, or a leave of somebody who
        counts waits."""
        state = self._real_state()
        if state == _UP and any(gone and self._counts(i) for i, (gone, _) in self._held.items()):
            return int(rtc.ConnectionState.CONN_RECONNECTING)
        return state

    def stands_in(self, identity: str) -> bool:
        """Whether ``identity`` is listed as last seen, while their leave or microphone waits."""
        return identity in self._held

    def heard(self, identity: str) -> Any:
        """The participant as the silence check reads them. A microphone that waits for a
        decision is heard by the new list once the worker is connected: absent is silent."""
        gone = self._held.get(identity, (True, None))[0]
        if not gone and self._real_state() == _UP:
            now = self._room.remote_participants.get(identity)
            # Back after a reconnect, published and not yet subscribed: not silent.
            returning = identity in self._returning and now is not None and _microphones(now)
            if not (returning and _not_back_yet(self._people[identity], now)):
                return now
        return self.remote_participants.get(identity)

    @property
    def local_participant(self) -> Any:
        return self._room.local_participant

    def on(self, event: str, callback: Callable[..., Any]) -> None:
        self._listen(tracks=event.startswith("track_"))
        self._handlers.setdefault(event, []).append(callback)

    def off(self, event: str, callback: Callable[..., Any]) -> None:
        self._handlers.get(event, []).remove(callback)

    # -- the SDK's events ----------------------------------------------------------------------

    def _listen(self, *, tracks: bool) -> None:
        """Listen to the room, from the first reader on: the notices and the state, and the
        tracks once somebody reads them."""
        room = self._room
        if not self._listening:
            self._listening = True
            room.on("participant_connected", self._on_participant_connected)
            room.on("participant_disconnected", self._on_participant_disconnected)
            room.on("connection_state_changed", self._on_connection_state_changed)
        if tracks and not self._listening_to_tracks:
            self._listening_to_tracks = True
            for event in _TRACK_EVENTS:
                room.on(event, partial(self._on_track, event))
        self._look()

    def _real_state(self) -> int:
        return int(getattr(self._room, "connection_state", _UP))

    def _emit(self, event: str, *args: Any) -> None:
        for callback in list(self._handlers.get(event, [])):
            try:
                callback(*args)
            except Exception as exc:  # as the SDK: one listener never stops the others
                logger.warning("room listener failed (%s)", type(exc).__name__)

    def _look(self, *but: str) -> None:
        """Remember everybody who is not waiting for a decision."""
        for identity, participant in self._room.remote_participants.items():
            if identity not in self._held and (identity not in but or identity not in self._people):
                self._people[identity] = _seen(participant)

    def _wait(self, identity: str, gone: bool, seconds: float) -> None:
        self._drop(identity)
        timer = None
        if self._real_state() == _UP:  # otherwise the next connect decides
            timer = asyncio.get_running_loop().call_later(seconds, self._decide, identity)
        self._held[identity] = (gone, timer)

    def _drop(self, identity: str) -> None:
        _, timer = self._held.pop(identity, (False, None))
        self._returning.discard(identity)
        if timer is not None:
            timer.cancel()

    def _decide(self, identity: str) -> None:
        """The wait is over and the worker is connected: the new list decides."""
        gone = self._held[identity][0]
        self._drop(identity)
        before = self._people[identity]
        now = self._room.remote_participants.get(identity)
        if now is None:
            del self._people[identity]
            self._emit("participant_disconnected", before)
        elif gone and getattr(now, "sid", None) != before.sid:
            self._emit("participant_disconnected", before)
            self._people[identity] = _seen(now)
            self._emit("participant_connected", now)
        elif gone and _not_back_yet(before, now):
            self._wait(identity, False, RETURN_AUDIO_S)
            self._returning.add(identity)
        else:
            self._people[identity] = _seen(now)
            self._emit("track_subscribed", now)  # the readers look again

    def _on_connection_state_changed(self, state: int) -> None:
        if state == _UP:
            for identity in sorted(self._held):
                self._decide(identity)
            self._look()
        else:
            for identity, (gone, _) in list(self._held.items()):
                # No timer while the worker is away. Back and not yet subscribed, then lost
                # again: they wait as somebody who was reported gone.
                self._wait(identity, gone or identity in self._returning, SETTLE_S)
        self._emit("connection_state_changed", state)

    def _on_participant_connected(self, participant: Any) -> None:
        identity = participant.identity
        self._look(identity)
        if identity not in self._held:
            self._people[identity] = _seen(participant)
            self._emit("participant_connected", participant)
        elif self._real_state() == _UP:
            self._decide(identity)

    def _on_participant_disconnected(self, participant: Any) -> None:
        identity = participant.identity
        reason = getattr(participant, "disconnect_reason", None)
        waited = self._held.get(identity, (False, None))[0]
        self._look(identity)
        if not reason:
            self._people.setdefault(identity, _seen(participant))
            self._wait(identity, True, SETTLE_S)
            return
        self._drop(identity)
        before = self._people.pop(identity, None)
        if waited and before is not None:  # the leave of a connection never told as new
            before.disconnect_reason = reason
            participant = before
        self._emit("participant_disconnected", participant)

    def _on_track(self, event: str, *args: Any) -> None:
        identity = next((i for a in args if (i := getattr(a, "identity", None))), None)
        now = self._room.remote_participants.get(identity) if identity else None
        loss = event in _LOSSES
        self._look(*([identity] if identity and loss else []))
        if identity in self._held:
            gone = self._held[identity][0]
            if gone or loss or now is None or _not_back_yet(self._people[identity], now):
                return
            self._drop(identity)
            self._people[identity] = _seen(now)
        elif loss and identity in self._people and _microphones(self._people[identity]):
            self._wait(identity, False, SETTLE_S)
            return
        self._emit(event, *args)


def heard_in(source: Any, identity: str) -> Any:
    """:meth:`RoomPresence.heard`; a plain room is read as it is."""
    if isinstance(source, RoomPresence):
        return source.heard(identity)
    return source.remote_participants.get(identity)


def stands_in(source: Any, identity: str) -> bool:
    return isinstance(source, RoomPresence) and source.stands_in(identity)


def there_for_action(source: Any, identity: str, proven: bool) -> bool:
    """Whether a staff action of ``identity`` finds them in the room. With a presence, the
    worker's own connection is up and their own leave does not wait: somebody else's wait
    refuses nothing. A plain room is as ``proven`` says."""
    if isinstance(source, RoomPresence):
        proven = source._real_state() == _UP and not source._held.get(identity, (False, None))[0]
    return proven and identity in source.remote_participants
