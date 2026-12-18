"""How the receptionist's ``AgentSession`` is started: what LiveKit may record, which inputs the
session accepts, and that room RPC payloads never reach traces (REC-02 R10).

The caller's one-time code travels in the caller-channel RPCs. The SDK's ``TracingRpcInterceptor``
(``livekit.agents.telemetry.rpc``) would copy each RPC payload and response into
``lk.pii.rpc.payload`` / ``lk.pii.rpc.response`` span attributes. The primary control is (a): the
session starts with recording, traces, logs and transcript off and redaction on (and no remote
session host). In addition (b) the SDK's installer ``rpc_tracing.install`` is replaced by a no-op
before the session starts, and the interceptor is removed from the local participant after
connect and on every ``connection_state_changed`` (immediately and on the next loop turn), so the
result does not depend on listener order; (c) the room's default text input is off, so
``lk.chat`` text cannot reach ``generate_reply``; (d) the room's default text output is off, so
live agent and user transcripts are not published on ``lk.transcription`` to room subscribers
(staff browsers included). Transcripts belong only in the restricted store (B-20). Nothing here
contacts LiveKit.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any, Final

from livekit import rtc
from livekit.agents import Agent, AgentSession, room_io
from livekit.agents.telemetry import rpc as rpc_tracing
from livekit.agents.voice.agent_session import RecordingOptions
from livekit.agents.voice.events import CloseEvent, CloseReason

RECORD_POLICY: Final[RecordingOptions] = {
    "audio": False,
    "traces": False,
    "logs": False,
    "transcript": False,
    "redaction": True,
}


def room_options(participant_identity: str | None = None) -> room_io.RoomOptions:
    """Audio only. The default ``lk.chat`` text input and the text output (transcription) are
    off (B-20, A-3). With no ``participant_identity`` the caller is pinned at the link, as before
    the supervisor is wired (see agent.receptionist_session). With one, the mint-identity options
    apply: ``close_on_disconnect=False`` (the supervisor owns the guest's grace period), the same
    identity rejoining is linked again, and ``delete_room_on_close=False`` pinned explicitly (the
    SDK default is the same): closing an AI session must never delete the room the caller and
    staff stay in. A handoff closes session 1 while the call goes on, so this is not optional.
    """
    if participant_identity is None:
        return room_io.RoomOptions(text_input=False, text_output=False)
    return room_io.RoomOptions(
        text_input=False,
        text_output=False,
        participant_identity=participant_identity,
        close_on_disconnect=False,
        delete_room_on_close=False,
    )


def disable_sdk_rpc_tracing() -> None:
    """Make the SDK's ``rpc_tracing.install`` a no-op for this worker process.

    The SDK installs its ``TracingRpcInterceptor`` from two places that both call
    ``rpc_tracing.install(...)`` through the module (``JobContext.connect`` and
    ``RoomIO._on_connection_state_changed``, on every connect and reconnect), so replacing that
    one attribute stops the interceptor from being installed at all, whatever order the room's
    listeners run in. Call it before the session starts. Idempotent."""
    rpc_tracing.install = _refuse_install


def _refuse_install(local_participant: Any) -> bool:
    return False


def keep_rpc_untraced(room: rtc.Room) -> None:
    """Belt and braces after :func:`disable_sdk_rpc_tracing`: remove the SDK's RPC tracing
    interceptor from the room's local participant now and again on every
    ``connection_state_changed``, immediately and once more on the next loop iteration (so the
    result does not depend on whether this listener runs before or after the SDK's). Safe when
    the interceptor is absent. Call it after the room has connected and before registering any
    handler."""
    disable_sdk_rpc_tracing()

    def remove(*_: Any) -> None:
        interceptor = getattr(rpc_tracing, "_interceptor", None)
        if interceptor is not None:
            room.local_participant.remove_rpc_interceptor(interceptor)

    def remove_now_and_later(*_: Any) -> None:
        remove()
        with contextlib.suppress(RuntimeError):  # no running loop: the immediate removal stands
            asyncio.get_running_loop().call_soon(remove)

    remove_now_and_later()
    room.on("connection_state_changed", remove_now_and_later)


async def start_session(
    session: AgentSession[None], agent: Agent, room: rtc.Room, *, guest_identity: str | None = None
) -> None:
    """Start ``session`` with the recording policy, the audio-only room options (pinned to
    ``guest_identity`` when one is given), no SDK RPC tracing and no remote session host
    (``session_host=False``: a room participant could otherwise drive and observe the session
    over the ``lk.agent.session`` byte stream)."""
    disable_sdk_rpc_tracing()
    await session.start(
        agent=agent,
        room=room,
        record=RECORD_POLICY,
        room_options=room_options(guest_identity),
        session_host=False,
    )


def bind_input_to_caller(session: Any, caller_identity: str) -> None:
    """Bind the room's audio (and transcript) input to the caller for the rest of the call.

    Without this the SDK keeps the caller linked only while the caller stays connected: once the
    link clears, the next standard participant to join, such as the staff member a handoff
    admits, would be linked and its audio would become the model's input
    (``livekit/agents/voice/room_io/room_io.py`` ``_on_participant_connected``). Setting the
    participant identity (the SDK's own pinning call, ``RoomIO.set_participant``) makes the SDK
    accept only that identity from now on; the caller who reconnects is linked again. Safe to
    call when the caller is already linked (the audio input keeps its stream) and a no-op once
    the session is closed."""
    try:
        session.room_io.set_participant(caller_identity)
    except RuntimeError:  # the AI session is not running (closed): nothing left to bind
        return


class CloseWatch:
    """The session's real close reason, so the call log says whether the caller disconnected
    instead of assuming it. Register with ``session.on("close", watch)``."""

    def __init__(self) -> None:
        self.reason: CloseReason | None = None

    def __call__(self, event: CloseEvent) -> None:
        self.reason = event.reason

    @property
    def disconnected(self) -> bool:
        return self.reason is CloseReason.PARTICIPANT_DISCONNECTED
