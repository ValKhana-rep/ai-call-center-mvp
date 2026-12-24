"""Regression tests for the defects of the owner's live acceptance call (agent side).

1. The conversation language is pinned: the instructions say English, and the Gemini Live plugin's
   supported ``language`` option (BCP-47, ``speech_config.language_code``) is configurable.
2. The audio input stays bound to the caller for the whole call: once the SDK links the caller, a
   different participant (the staff member the handoff admits) is never linked in its place, not
   even after the caller's link was cleared.

Hermetic: nothing connects (the real RealtimeModel is only constructed; RoomIO runs on a Room that
never connects).
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import Any

import pytest
from livekit import rtc
from livekit.agents.types import NOT_GIVEN
from livekit.plugins import google

from receptionist import agent
from receptionist import voice as voice_module
from receptionist.agent import INSTRUCTIONS
from receptionist.caller_channel import pin_first_identity, pin_when_linked
from receptionist.config import ConfigError, load_voice_settings
from receptionist.session_policy import bind_input_to_caller
from tests.rpc_support import remote_participant
from tests.test_caller_channel import linked_identity_of, sdk_room_io
from tests.test_voice_provider import GEMINI_ENV, RecordingRealtimeModel, gemini_stack

CALLER = "caller-synthetic-0001"
STAFF = "staff-synthetic-0002"

# --- language ------------------------------------------------------------------------------------


def test_the_instructions_pin_the_conversation_language_to_english() -> None:
    text = " ".join(INSTRUCTIONS.split())
    assert "# Language" in INSTRUCTIONS
    assert "Speak English" in text
    # Never switch on its own: unclear audio, another voice or a staff member joining.
    assert "never switch language" in text.lower()


def test_no_language_is_sent_unless_configured() -> None:
    assert load_voice_settings(GEMINI_ENV).language is None


def test_a_configured_language_reaches_the_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    RecordingRealtimeModel.calls = []
    monkeypatch.setattr(voice_module, "ReconnectingRealtimeModel", RecordingRealtimeModel)
    gemini_stack()
    gemini_stack(AGENT_VOICE_LANGUAGE="en-US")
    plain, pinned = RecordingRealtimeModel.calls
    assert plain["language"] is NOT_GIVEN  # the plugin sends language_code=None: auto
    assert pinned["language"] == "en-US"


def test_the_real_plugin_turns_the_language_into_the_live_speech_config() -> None:
    """Drift guard: ``RealtimeModel(language=...)`` is what ``speech_config.language_code`` is
    built from (livekit-plugins-google 1.8.12 ``realtime_api.py:437`` and ``:1506``)."""
    realtime = gemini_stack(AGENT_VOICE_LANGUAGE="en-US").model
    assert isinstance(realtime, google.realtime.RealtimeModel)
    assert realtime._opts.language == "en-US"
    unset = gemini_stack().model
    assert isinstance(unset, google.realtime.RealtimeModel)
    assert unset._opts.language is NOT_GIVEN


@pytest.mark.parametrize(
    "value", ["english", "en_US", "en-", "x", "en-US; es", "https://x.example"]
)
def test_the_language_must_look_like_a_bcp47_code(value: str) -> None:
    with pytest.raises(ConfigError, match="AGENT_VOICE_LANGUAGE"):
        load_voice_settings({**GEMINI_ENV, "AGENT_VOICE_LANGUAGE": value})


def test_the_language_is_refused_with_the_pipeline_provider() -> None:
    env = {k: v for k, v in GEMINI_ENV.items() if k != "GOOGLE_API_KEY"}
    with pytest.raises(ConfigError, match=r"AGENT_VOICE_LANGUAGE applies only to"):
        load_voice_settings(
            {**env, "AGENT_VOICE_PROVIDER": "livekit-inference", "AGENT_VOICE_LANGUAGE": "en-US"}
        )


# --- the audio input stays bound to the caller ---------------------------------------------------


async def test_a_staff_member_is_never_linked_in_the_callers_place() -> None:
    room = rtc.Room()
    room_io = sdk_room_io(room)
    session = SimpleNamespace(room_io=room_io)
    pinned = pin_first_identity(
        linked_identity_of(room_io),
        on_pinned=lambda identity: bind_input_to_caller(session, identity),
    )
    pin_when_linked(room, pinned)
    caller, staff = remote_participant(CALLER), remote_participant(STAFF)
    room.emit("participant_connected", caller)  # the SDK links the caller; the pin binds it
    assert linked_identity_of(room_io)() == CALLER
    room.emit("participant_disconnected", caller)  # the caller's link is cleared (a blip)
    room.emit("participant_connected", staff)  # the admitted staff member joins meanwhile
    assert linked_identity_of(room_io)() is None  # the staff member is NOT linked: no AI input
    assert room_io._participant_identity == CALLER
    room.emit("participant_connected", caller)  # the caller comes back: linked again
    assert linked_identity_of(room_io)() == CALLER


async def test_control_the_sdk_alone_links_the_next_participant_when_nothing_binds() -> None:
    """The control for the tests above: on a RoomIO whose identity was never set (no binding, and
    the SDK's own post-link ``_init_task`` pin not yet run, which this harness never starts) the
    next participant is linked once the caller's link clears. It proves what the explicit bind
    guards against in the window before the SDK's own pin; it does not describe the shipped
    worker, which binds (see the room-options pin tests)."""
    room = rtc.Room()
    room_io = sdk_room_io(room)
    caller, staff = remote_participant(CALLER), remote_participant(STAFF)
    room.emit("participant_connected", caller)
    room.emit("participant_disconnected", caller)
    room.emit("participant_connected", staff)
    assert linked_identity_of(room_io)() == STAFF


async def test_the_first_link_is_bound_once_and_a_later_one_never_rebinds() -> None:
    bound: list[str] = []
    linked: list[str | None] = [None]
    identity = pin_first_identity(lambda: linked[0], on_pinned=bound.append)
    assert identity() is None and bound == []  # nobody linked yet: nothing to bind
    linked[0] = CALLER
    assert identity() == CALLER and bound == [CALLER]
    linked[0] = STAFF
    assert identity() == CALLER and bound == [CALLER]  # once, and never the replacement


async def test_a_closed_session_does_not_break_the_binding() -> None:
    class Closed:
        @property
        def room_io(self) -> Any:
            raise RuntimeError("AgentSession isn't running")

    bind_input_to_caller(Closed(), CALLER)  # must not raise: the call is already over


async def test_the_binding_uses_the_sdks_own_pinning_call() -> None:
    calls: list[str | None] = []
    session = SimpleNamespace(room_io=SimpleNamespace(set_participant=calls.append))
    bind_input_to_caller(session, CALLER)
    assert calls == [CALLER]


# --- a request for a person is a warm transfer ----------------------------------------------------


def test_the_instructions_send_a_request_for_a_person_to_warm_transfer() -> None:
    text = " ".join(INSTRUCTIONS.split())
    assert "use escalate with request_type warm_transfer" in text
    assert "callback or message only when they ask for a call back or to leave a message" in text
    assert "Never choose transfer_simulated" in text
    # The rule that the AI never claims a colleague has joined stays.
    assert "Never say that a colleague has joined" in text


def test_the_instructions_include_voice_campaign_wording_guards() -> None:
    text = " ".join(INSTRUCTIONS.split())
    assert "only discuss the caller's own record" in text
    assert "never imply another person's record becomes available after verification" in text
    assert "If only one service is offered, do not ask which service" in text
    assert 'Never mention "knowledge base" to callers' in text
    assert "I don't have that information" in text
    assert (
        "Ask before creating a ticket, unless the caller already explicitly asked for one" in text
    )
    assert "keep any promise you made" in text
    assert "acknowledge or apologise briefly" in text
    assert "If a tool result includes a value (such as a ticket's priority), use it" in text
    assert "if it doesn't, say the team sets it" in text


def test_the_escalate_tool_description_prefers_warm_transfer_and_forbids_the_simulated_one() -> (
    None
):
    from livekit.agents import llm

    from receptionist.agent import Receptionist
    from receptionist.frappe_client import FrappeClient

    agent = Receptionist(FrappeClient.__new__(FrappeClient))
    tool = next(
        t for t in agent.tools if isinstance(t, llm.FunctionTool) and t.info.name == "escalate"
    )
    schema = llm.utils.build_legacy_openai_schema(tool)["function"]
    described = " ".join(schema["parameters"]["properties"]["request_type"]["description"].split())
    assert described.startswith("warm_transfer when the caller asks to speak to or be connected")
    assert "Never transfer_simulated" in described
    # Kept in the contract: the enum and the existing synthetic scenarios still use it.
    assert "transfer_simulated" in schema["parameters"]["properties"]["request_type"]["enum"]
    assert "warm_transfer" in schema["parameters"]["properties"]["request_type"]["enum"]
    # With handoff disabled the registered tool is different: see test_handoff_instructions.py.


# --- the real worker wiring (mint-identity pinning through room options) ---------------------


def test_entrypoint_binds_the_room_through_the_call_binder_not_a_pinned_caller() -> None:
    """S1-4b: the entrypoint binds the room to its claimed reservation (the call binder, C-2) and
    never pins the first participant the SDK links as the caller."""
    from receptionist import session_policy

    entry = inspect.getsource(agent.receptionist_session)
    assert "call_binder.bind(" in entry
    # The job metadata is read only by the binder (guest_job_from_metadata inside it, S1-3), which
    # yields a reservation reference, never an identity.
    assert entry.count("metadata") == 1
    assert "call_binder.bind(ctx.room.name, ctx.job.metadata)" in entry
    assert "pin_caller(" not in entry and "guest_identity_for_room(" not in entry
    assert "room_options(guest_identity)" in inspect.getsource(session_policy.start_session)


async def test_the_worker_wiring_keeps_staff_out_of_the_models_input_across_a_link_clear() -> None:
    """The SDK's real RoomIO link logic with the guest identity pinned by room options. It does
    not start the SDK's audio streams (no network): it proves the SDK's accepted identity, which
    is what decides whose track the audio input subscribes to."""
    from receptionist.session_policy import room_options

    room = rtc.Room()
    room_io = sdk_room_io(room, room_options(CALLER))
    linked = linked_identity_of(room_io)
    caller, staff = remote_participant(CALLER), remote_participant(STAFF)
    room.emit("participant_connected", caller)
    assert linked() == CALLER
    assert room_io._participant_identity == CALLER  # pinned by the room options
    room.emit("participant_disconnected", caller)  # (b) the caller's link clears
    room.emit("participant_connected", staff)  # ... while a staff participant is present
    assert linked() is None  # the model's input did not move to staff
    room.emit("participant_connected", caller)  # (c) the caller reconnects, same identity
    assert linked() == CALLER
