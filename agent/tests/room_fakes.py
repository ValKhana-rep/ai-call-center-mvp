"""Room doubles for the receptionist's transcription-isolation and supervisor tests.

Extracted, unmodified, from the LiveKit Agents test suite at tag livekit-agents@1.8.12
(commit 3e5156882414f4f5919437c1834a4261bdd9ce2a): ``_FakeRoom`` (test_room_io.py:39-74),
``_FakeWriter`` and ``_fake_remote`` (test_room_io.py:148-181). Copyright 2023 LiveKit, Inc.,
Apache License 2.0 (see LICENSE-livekit-agents-tests). The underscore names are kept so each
block diffs cleanly against upstream; the receptionist tests import them by these names.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from types import SimpleNamespace

from livekit import rtc


class _FakeRoom:
    def __init__(self) -> None:
        self._events: dict[str, list[Callable[..., None]]] = defaultdict(list)
        self.remote_participants: dict[str, object] = {}
        self.local_participant = SimpleNamespace(identity="local")
        self.name = "test-room"
        self._token = "test-token"
        self._server_url = "wss://test.livekit.cloud"
        self.connected = True

    def on(self, event: str, callback: Callable[..., None]) -> None:
        self._events[event].append(callback)

    def off(self, event: str, callback: Callable[..., None]) -> None:
        callbacks = self._events[event]
        callbacks.remove(callback)
        if not callbacks:
            self._events.pop(event, None)

    def emit(self, event: str, *args: object) -> None:
        for callback in list(self._events.get(event, [])):
            callback(*args)

    def listener_count(self, event: str) -> int:
        return len(self._events.get(event, []))

    def isconnected(self) -> bool:
        return self.connected

    def register_text_stream_handler(self, topic: str, callback: Callable[..., None]) -> None:
        self.on(f"text:{topic}", callback)

    def unregister_text_stream_handler(self, topic: str) -> None:
        self._events.pop(f"text:{topic}", None)


class _FakeWriter:
    def __init__(self) -> None:
        self.close_calls = 0
        self.chunks: list[str] = []

    async def write(self, text: str) -> None:
        self.chunks.append(text)

    async def aclose(self, attributes: dict[str, str] | None = None) -> None:
        self.close_calls += 1


def _fake_remote(
    identity: str,
    *,
    client_protocol: int = 0,
    kind: rtc.ParticipantKind.ValueType = rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD,
    on_behalf: str | None = None,
) -> SimpleNamespace:
    """A remote participant stand-in for the legacy-transcription gate.

    `attributes` must be a real dict -- the gate calls `.get` on it -- and
    `client_protocol` is read off `_info`, matching livekit-rtc's private shape.
    """
    attributes: dict[str, str] = {}
    if on_behalf is not None:
        attributes["lk.publish_on_behalf"] = on_behalf
    return SimpleNamespace(
        identity=identity,
        kind=kind,
        attributes=attributes,
        _info=SimpleNamespace(client_protocol=client_protocol),
    )
