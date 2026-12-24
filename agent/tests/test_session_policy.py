"""How the session is started (recording policy, audio-only room input, RPC tracing off) and where
"the caller left" comes from. Hermetic; no LiveKit connection (a live LiveKit Cloud project is not
tested)."""

from __future__ import annotations

import asyncio
import inspect
import re
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from livekit import rtc
from livekit.agents import Agent
from livekit.agents.telemetry import rpc as rpc_tracing
from livekit.agents.types import recording_enabled
from livekit.agents.voice.agent_session import _resolve_recording_options

from receptionist.call_wiring import caller_left
from receptionist.session_policy import (
    RECORD_POLICY,
    keep_rpc_untraced,
    room_options,
    start_session,
)
from tests.rpc_support import local_participant

GUEST = "guest-test"


class RecordingSession:
    """Captures what ``start_session`` passes to ``AgentSession.start``."""

    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}

    async def start(self, **kwargs: Any) -> None:
        self.kwargs = kwargs


def start_policy(room: rtc.Room) -> None:
    from receptionist.session_policy import disable_sdk_rpc_tracing

    disable_sdk_rpc_tracing()
    keep_rpc_untraced(room)


async def test_the_session_starts_with_no_recording_and_redaction_on() -> None:
    session, agent, room = RecordingSession(), Agent(instructions="x"), object()
    await start_session(session, agent, room, guest_identity=GUEST)  # type: ignore[arg-type]
    assert session.kwargs["agent"] is agent and session.kwargs["room"] is room
    assert session.kwargs["record"] == {
        "audio": False,
        "traces": False,
        "logs": False,
        "transcript": False,
        "redaction": True,
    }
    # The SDK accepts that shape and resolves it to "nothing recorded or exported".
    resolved = _resolve_recording_options(session.kwargs["record"])
    assert not recording_enabled(resolved)
    assert resolved["redaction"] is True
    assert dict(RECORD_POLICY) == session.kwargs["record"]


async def test_the_room_text_input_is_off_so_chat_text_cannot_reach_the_model() -> None:
    session = RecordingSession()
    agent = Agent(instructions="x")
    await start_session(session, agent, object(), guest_identity=GUEST)  # type: ignore[arg-type]
    options = session.kwargs["room_options"]
    assert options.text_input is False
    assert options.get_text_input_options() is None
    assert options.text_output is False
    assert options.participant_identity == GUEST and options.close_on_disconnect is False
    assert room_options(GUEST).get_text_input_options() is None


async def test_the_room_text_output_is_off_so_transcripts_are_not_published_to_the_room() -> None:
    """B-20: with text output on, the SDK publishes agent and user transcripts on
    ``lk.transcription`` to every room subscriber, including staff browsers."""
    session = RecordingSession()
    agent = Agent(instructions="x")
    await start_session(session, agent, object(), guest_identity=GUEST)  # type: ignore[arg-type]
    for options in (session.kwargs["room_options"], room_options(GUEST)):
        assert options.text_output is False
        assert options.get_text_output_options() is None


def test_only_the_session_policy_builds_room_options_for_the_agent_session() -> None:
    """Every ``AgentSession`` in the receptionist gets its room options from ``room_options()``
    (text output off). A new construction site elsewhere in ``src`` fails this test until it is
    routed through the policy."""
    src = Path(__file__).resolve().parents[1] / "src"
    builder = re.compile(r"Room(?:Input|Output)?Options\(|room_options\s*=")
    sites = {
        path.relative_to(src).as_posix()
        for path in src.rglob("*.py")
        if builder.search(path.read_text(encoding="utf-8"))
    }
    assert sites == {"receptionist/session_policy.py"}


def room_with_participant() -> tuple[rtc.Room, rtc.LocalParticipant]:
    participant = local_participant()
    room = rtc.Room()  # a real emitter; nothing connects
    room._local_participant = participant
    return room, participant


def sdk_reinstall(room: rtc.Room) -> Callable[..., None]:
    """What RoomIO's ``connection_state_changed`` listener does on every state change: it looks
    ``install`` up on the telemetry module at call time."""

    def listener(*_: object) -> None:
        rpc_tracing.install(room.local_participant)

    return listener


@pytest.mark.parametrize("sdk_first", [True, False], ids=["sdk-listener-first", "ours-first"])
async def test_the_interceptor_is_absent_after_connection_state_changes_in_either_listener_order(
    sdk_first: bool,
) -> None:
    room, participant = room_with_participant()
    rpc_tracing.install(participant)  # JobContext.connect() did this
    assert rpc_tracing._interceptor in participant._rpc_interceptors
    if sdk_first:
        room.on("connection_state_changed", sdk_reinstall(room))
        start_policy(room)
    else:
        start_policy(room)
        room.on("connection_state_changed", sdk_reinstall(room))
    assert participant._rpc_interceptors == []
    for _ in range(3):
        room.emit("connection_state_changed", rtc.ConnectionState.CONN_CONNECTED)
        assert participant._rpc_interceptors == []


@pytest.mark.parametrize("sdk_first", [True, False], ids=["sdk-listener-first", "ours-first"])
async def test_the_removal_alone_also_holds_if_the_sdk_installer_were_not_neutralized(
    monkeypatch: pytest.MonkeyPatch, sdk_first: bool
) -> None:
    room, participant = room_with_participant()
    real_install = rpc_tracing.install
    installs: list[object] = []

    def counting_install(local_participant: object) -> bool:
        installs.append(local_participant)
        return real_install(local_participant)  # the REAL installer runs

    def sdk_listener(*_: object) -> None:
        rpc_tracing.install(room.local_participant)  # as RoomIO does: looked up at call time

    if sdk_first:
        room.on("connection_state_changed", sdk_listener)
        keep_rpc_untraced(room)
    else:
        keep_rpc_untraced(room)
        room.on("connection_state_changed", sdk_listener)
    monkeypatch.setattr(rpc_tracing, "install", counting_install)  # undo the neutralization
    room.emit("connection_state_changed", rtc.ConnectionState.CONN_CONNECTED)
    assert len(installs) == 1  # the real installer really ran
    installed = rpc_tracing._interceptor in participant._rpc_interceptors
    # sdk-first: ours ran after it and removed it at once; ours-first: it is there until the
    # repeated removal on the next loop turn (so the case cannot pass vacuously)
    assert installed is (not sdk_first)
    await asyncio.sleep(0)
    assert participant._rpc_interceptors == []


async def test_removal_is_safe_when_the_interceptor_is_absent() -> None:
    room, participant = room_with_participant()
    keep_rpc_untraced(room)
    keep_rpc_untraced(room)
    room.emit("connection_state_changed", rtc.ConnectionState.CONN_CONNECTED)
    assert participant._rpc_interceptors == []


def test_the_sdk_calls_install_through_the_module_so_neutralizing_it_covers_both_sites() -> None:
    from livekit.agents import JobContext
    from livekit.agents.voice.room_io import RoomIO

    assert "rpc_tracing.install(" in inspect.getsource(JobContext.connect)
    assert "rpc_tracing.install(" in inspect.getsource(RoomIO._on_connection_state_changed)


async def test_starting_the_session_neutralizes_installer_and_disables_session_host() -> None:
    session = RecordingSession()
    agent = Agent(instructions="x")
    await start_session(session, agent, object(), guest_identity=GUEST)  # type: ignore[arg-type]
    participant = local_participant()
    assert rpc_tracing.install(participant) is False
    assert participant._rpc_interceptors == []
    # No remote session host: a room participant cannot drive or observe the session over
    # the `lk.agent.session` byte stream (that would bypass the text-input switch).
    assert session.kwargs["session_host"] is False


def test_the_caller_left_comes_from_the_state_machines_end_reason() -> None:
    for reason, left in (
        ("guest_hangup", True),
        ("guest_lost", True),
        ("staff_hangup", False),
        ("max_duration", False),
        ("provider_error", False),
        (None, False),  # a shutdown without an end
    ):
        supervisor = SimpleNamespace(
            machine=SimpleNamespace(ctx=SimpleNamespace(end_reason=reason))
        )
        assert caller_left(supervisor) is left, reason


def test_the_worker_binds_then_connects_then_starts_the_first_session() -> None:
    from receptionist import agent

    source = inspect.getsource(agent.receptionist_session)
    bind, start, connect, untraced, first, register = (
        source.index(marker)
        for marker in (
            "call_binder.bind(",
            "await runtime.start()",
            "await ctx.connect()",
            "keep_rpc_untraced(",
            "await factory.start_first(",  # the first start, within its limit (P-426)
            "route.register(",
        )
    )
    # The room is bound (I6: nothing before it), the runtime starts, the room connects, and only
    # then does the first model session start and the caller channel register.
    assert bind < start < connect < untraced < first < register


def test_the_room_options_pin_delete_room_on_close_off_explicitly() -> None:
    """S1-4b (c): the AI's session closes on every handoff while the call goes on, so the room
    must never be deleted by a session close. The value is written out, not left to the SDK."""
    assert room_options(GUEST).delete_room_on_close is False
    assert "delete_room_on_close=False" in inspect.getsource(room_options)


def test_room_options_for_recovery_contract() -> None:
    """S1-5: a recovery session joins the same room as the first one, with the same policy: no
    close on disconnect, no text input or output, the pinned guest identity, and the room is never
    deleted."""
    options = room_options(GUEST)
    assert options.close_on_disconnect is False
    assert options.text_input is False
    assert options.text_output is False
    assert options.participant_identity == GUEST
    assert options.delete_room_on_close is False
