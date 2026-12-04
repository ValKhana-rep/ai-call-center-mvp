"""A real ``rtc.LocalParticipant`` without a connection, for driving the SDK's own RPC chain
(interceptors, then the registered handler) in hermetic tests."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from livekit import rtc
from livekit.rtc._proto import handle_pb2, participant_pb2


def local_participant() -> rtc.LocalParticipant:
    info = participant_pb2.ParticipantInfo(sid="PA_synthetic", identity="agent-synthetic")
    owned = participant_pb2.OwnedParticipant(handle=handle_pb2.FfiOwnedHandle(id=0), info=info)
    return rtc.LocalParticipant(None, owned)  # type: ignore[arg-type]


class HandlerTable:
    """``register_rpc_method`` without the FFI call (the native runtime is not running): the
    handler lands in the participant's own table, which the SDK's chain dispatches from."""

    def __init__(self, participant: rtc.LocalParticipant) -> None:
        self._participant = participant

    def register_rpc_method(self, method_name: str, handler: Any) -> Any:
        self._participant._rpc_handlers[method_name] = handler
        return handler

    def unregister_rpc_method(self, method: str) -> None:
        self._participant._rpc_handlers.pop(method, None)


class StubRoom:
    """The part of ``rtc.Room`` the session policy uses: ``local_participant`` and ``on``."""

    def __init__(self, participant: rtc.LocalParticipant) -> None:
        self.local_participant = participant
        self._listeners: list[tuple[str, Callable[..., None]]] = []

    def on(self, event: str, callback: Callable[..., None]) -> None:
        self._listeners.append((event, callback))

    def emit(self, event: str, *args: Any) -> None:
        for name, callback in list(self._listeners):
            if name == event:
                callback(*args)


async def invoke(
    participant: rtc.LocalParticipant, method: str, payload: str, *, identity: str
) -> str:
    """One incoming RPC through the SDK's real interceptor chain and handler dispatch."""
    data = rtc.RpcInvocationData("req-sdk", identity, payload, 10.0, method=method)
    result = await participant._run_incoming_chain(data)
    assert result is not None
    return result


def remote_participant(identity: str) -> rtc.RemoteParticipant:
    info = participant_pb2.ParticipantInfo(
        sid=f"PA_{identity}",
        identity=identity,
        kind=participant_pb2.ParticipantKind.PARTICIPANT_KIND_STANDARD,
    )
    owned = participant_pb2.OwnedParticipant(handle=handle_pb2.FfiOwnedHandle(id=0), info=info)
    return rtc.RemoteParticipant(owned)
