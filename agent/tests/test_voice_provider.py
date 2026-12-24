"""INF-01: the voice stack factory, tool parity, fixed lines, call-log provider/model, usage line
and the leak test on the Gemini (speech-to-speech) path.

Hermetic: nothing here connects. The real ``google.realtime.RealtimeModel`` is only constructed
(constructing it reads no credential from the environment and opens no connection); a recording
fake stands in where the factory's arguments are checked."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from typing import Any

import pytest
from google.genai import types as genai_types
from livekit.agents import AgentSession, inference, llm
from livekit.agents.metrics import AgentSessionUsage, LLMModelUsage, STTModelUsage, TTSModelUsage
from livekit.agents.types import NOT_GIVEN
from livekit.agents.voice.events import ConversationItemAddedEvent, ErrorEvent
from livekit.plugins import google, openai
from livekit.plugins.google.utils import create_tools_config

from receptionist import voice as voice_module
from receptionist.agent import INSTRUCTIONS, Receptionist
from receptionist.config import (
    CONTEXT_TRIGGER_TOKENS,
    GEMINI_LIVE_EXTENDED_THINKING_MODEL,
    ApiCredential,
    VoiceInfo,
    load_settings,
)
from receptionist.frappe_client import FrappeClient
from receptionist.handoff import HANDOVER_LINE, finish_handover
from receptionist.usage import CallUsage, classify_error
from receptionist.voice import VoiceStack, build_voice
from tests.conftest import MARKERS
from tests.contract_fake import FakeSite
from tests.fake_llm import FakeLLM
from tests.session_support import (
    CALLER_EMAIL,
    END,
    END_LOG,
    connect_log,
    finish,
    open_call,
    seed_contacts,
)
from tests.test_handoff import FakeAgentSession, count
from tests.test_session_scenarios import harness_enters

BASE_ENV = {
    "FRAPPE_BASE_URL": "https://frappe.invalid",
    "FRAPPE_RECEPTIONIST_API_KEY": "rk",
    "FRAPPE_RECEPTIONIST_API_SECRET": "rs",
    "FRAPPE_TRUSTED_RUNTIME_API_KEY": "tk",
    "FRAPPE_TRUSTED_RUNTIME_API_SECRET": "ts",
}
GOOGLE_KEY = "MARKER-google-api-key-synthetic-0123"
GEMINI_ENV = {**BASE_ENV, "GOOGLE_API_KEY": GOOGLE_KEY}
PIPELINE_ENV = {**BASE_ENV, "AGENT_VOICE_PROVIDER": "livekit-inference"}
RECEPTIONIST_TOOLS = {
    "search_kb",
    "create_ticket",
    "escalate",
    "verify_customer",
    "check_verification",
    "find_slots",
    "get_my_appointments",
    "propose_booking",
    "book",
    "reschedule",
    "cancel",
    "request_table",
    "request_room_stay",
    "get_my_profile",
    "update_profile_field",
}
# No tool takes, and no declaration offers, a credential, a code or a token.
FORBIDDEN_PARAMETERS = {"code", "token", "api_key", "secret", "password", "confirmation_token"}


def gemini_stack(**extra: str) -> VoiceStack:
    return build_voice(load_settings({**GEMINI_ENV, **extra}))


@pytest.fixture
def livekit_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LIVEKIT_URL", "wss://livekit.invalid")
    monkeypatch.setenv("LIVEKIT_API_KEY", "MARKER-livekit-key")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "MARKER-livekit-secret-synthetic-0123456789")


# --- the factory --------------------------------------------------------------------------------


class RecordingRealtimeModel:
    """Stands in for ``google.realtime.RealtimeModel`` and records how it was built."""

    calls: list[dict[str, Any]] = []  # noqa: RUF012 - reset per test

    def __init__(self, **kwargs: Any) -> None:
        RecordingRealtimeModel.calls.append(kwargs)


def test_gemini_stack_passes_the_documented_arguments_to_the_plugin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    RecordingRealtimeModel.calls = []
    monkeypatch.setattr(voice_module, "ReconnectingRealtimeModel", RecordingRealtimeModel)
    stack = gemini_stack()
    (kwargs,) = RecordingRealtimeModel.calls
    assert kwargs["model"] == "gemini-3.8-live" and kwargs["voice"] == "Puck"
    assert kwargs["api_key"] == GOOGLE_KEY  # explicit: the plugin also reads GOOGLE_API_KEY
    assert kwargs["vertexai"] is False  # never Vertex AI, whatever GOOGLE_GENAI_USE_VERTEXAI says
    assert kwargs["thinking_config"] is NOT_GIVEN  # the provider's default; not disabled
    assert kwargs["api_version"] == "v1beta"  # google-genai's default v1 gives HTTP 404
    # Explicit: the plugin itself would default a 3.8 model to NON_BLOCKING.
    assert kwargs["tool_behavior"] is genai_types.Behavior.BLOCKING
    assert "tool_response_scheduling" not in kwargs  # no custom per-tool scheduling
    assert stack.info == VoiceInfo("gemini-live", "gemini-3.8-live")
    assert dict(stack.session_options) == {} and stack.can_speak_fixed_text is False
    assert GOOGLE_KEY not in repr(stack.info) and GOOGLE_KEY not in stack.failure_hint


def test_the_api_version_override_reaches_the_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    RecordingRealtimeModel.calls = []
    monkeypatch.setattr(voice_module, "ReconnectingRealtimeModel", RecordingRealtimeModel)
    gemini_stack(AGENT_VOICE_API_VERSION="v1alpha")
    (kwargs,) = RecordingRealtimeModel.calls
    assert kwargs["api_version"] == "v1alpha"


def test_non_blocking_tools_are_an_explicit_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    RecordingRealtimeModel.calls = []
    monkeypatch.setattr(voice_module, "ReconnectingRealtimeModel", RecordingRealtimeModel)
    gemini_stack(AGENT_VOICE_TOOL_BEHAVIOR="non-blocking")
    (kwargs,) = RecordingRealtimeModel.calls
    assert kwargs["tool_behavior"] is genai_types.Behavior.NON_BLOCKING


def test_the_real_plugin_is_set_blocking_where_its_own_default_is_non_blocking() -> None:
    """Drift guard against the installed plugin: our setting wins, and the plugin's own default
    for a 3.8 model (what we override) is still NON_BLOCKING."""
    realtime = gemini_stack().model
    assert isinstance(realtime, google.realtime.RealtimeModel)
    assert realtime._opts.tool_behavior == genai_types.Behavior.BLOCKING
    plain = google.realtime.RealtimeModel(api_key="MARKER-unused", model="gemini-3.8-live")
    assert plain._opts.tool_behavior == genai_types.Behavior.NON_BLOCKING


def test_the_instructions_say_to_wait_for_the_tool_result_before_stating_an_outcome() -> None:
    text = " ".join(INSTRUCTIONS.split())
    assert "wait for the tool result before saying anything about the outcome" in text


def test_the_thinking_level_reaches_the_plugin_as_the_native_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    RecordingRealtimeModel.calls = []
    monkeypatch.setattr(voice_module, "ReconnectingRealtimeModel", RecordingRealtimeModel)
    gemini_stack(
        AGENT_VOICE_MODEL=GEMINI_LIVE_EXTENDED_THINKING_MODEL,
        AGENT_VOICE_THINKING_LEVEL="high",
        AGENT_VOICE_TOOL_BEHAVIOR="non-blocking",
    )
    (kwargs,) = RecordingRealtimeModel.calls
    assert isinstance(kwargs["thinking_config"], genai_types.ThinkingConfig)
    assert kwargs["thinking_config"].thinking_level == genai_types.ThinkingLevel.HIGH


def test_the_real_plugin_class_accepts_every_argument_and_matches_what_the_code_relies_on() -> None:
    """Drift guard: constructing the real class (no connection) with each owner-table model."""
    for model in (
        "gemini-3.8-live",
        "gemini-3.8-live-extended-thinking",
        "gemini-3.1-flash-live-preview",
        "gemini-2.5-flash-native-audio-preview-12-2025",
    ):
        extra = {"AGENT_VOICE_TOOL_BEHAVIOR": "non-blocking"} if "extended" in model else {}
        realtime = gemini_stack(AGENT_VOICE_MODEL=model, **extra).model
        assert isinstance(realtime, google.realtime.RealtimeModel)
        assert realtime.model == model and realtime.provider == "Gemini"
        caps = realtime.capabilities
        assert caps.turn_detection is True and caps.audio_output is True  # model-side turns
        assert caps.auto_tool_reply_generation is True  # the model answers after a tool result
        assert caps.supports_say is False  # why no fixed line is spoken (see finish_handover)


def test_the_pipeline_stack_is_unchanged(livekit_env: None) -> None:
    stack = build_voice(load_settings(PIPELINE_ENV))
    assert isinstance(stack.model, inference.LLM)
    assert set(stack.session_options) == {"stt", "tts", "turn_handling"}
    assert isinstance(stack.session_options["stt"], inference.STT)
    assert isinstance(stack.session_options["tts"], inference.TTS)
    assert stack.can_speak_fixed_text is True
    assert stack.info.provider == "livekit-inference"
    openrouter = build_voice(
        load_settings(
            {
                **PIPELINE_ENV,
                "AGENT_LLM_PROVIDER": "openrouter",
                "AGENT_LLM_MODEL": "synthetic/model:free",
                "OPENROUTER_API_KEY": "not-a-real-key",
            }
        )
    )
    assert isinstance(openrouter.model, openai.LLM)
    assert openrouter.info.model == "pipeline:openrouter:synthetic/model:free"


def test_the_gemini_stack_needs_no_livekit_inference(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"):
        monkeypatch.delenv(name, raising=False)
    assert isinstance(gemini_stack().model, llm.RealtimeModel)


# --- the same tools, on both paths ----------------------------------------------------------------


def listed_tools(frappe: FrappeClient, model: llm.LLM[Any] | llm.RealtimeModel) -> Receptionist:
    return Receptionist(frappe, model=model)


def test_both_paths_offer_the_same_tools_from_the_same_definitions(client: FrappeClient) -> None:
    names = [
        sorted(llm.ToolContext(listed_tools(client, model).tools).function_tools)
        for model in (FakeLLM(), gemini_stack().model)
    ]
    assert names[0] == names[1] == sorted(RECEPTIONIST_TOOLS)


def test_every_tool_converts_to_a_gemini_function_declaration_without_secret_parameters(
    client: FrappeClient,
) -> None:
    agent = listed_tools(client, gemini_stack().model)
    for behavior in (genai_types.Behavior.NON_BLOCKING, NOT_GIVEN):
        tools, _ = create_tools_config(
            llm.ToolContext(agent.tools),
            tool_behavior=behavior,
            use_parameters_json_schema=False,  # the plugin's own call (realtime_api._tools_config)
        )
        declarations = [d for tool in tools for d in tool.function_declarations or []]
        assert sorted(d.name or "" for d in declarations) == sorted(RECEPTIONIST_TOOLS)
        parameters: set[str] = set()
        for declaration in declarations:
            properties = declaration.parameters.properties if declaration.parameters else None
            parameters |= set(properties or {})
        assert not parameters & FORBIDDEN_PARAMETERS
        dumped = json.dumps([d.model_dump(mode="json") for d in declarations])
        # enum-typed arguments survive the conversion, so the model cannot invent a category
        assert "billing_complaint" in dumped and "warm_transfer" in dumped


async def test_a_tool_call_on_the_gemini_path_runs_the_same_policy_code(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    """The realtime model calls the very same callables the pipeline's LLM does."""
    outputs: dict[str, list[str]] = {}
    for label, model in (("pipeline", FakeLLM()), ("gemini", gemini_stack().model)):
        async with open_call(site, credential, trusted_credential, ref=f"room-{label}") as call:
            agent = Receptionist(call.client, model=model, trusted=call.trusted)
            functions = llm.ToolContext(agent.tools).function_tools
            outputs[label] = [
                await functions["search_kb"](query="opening hours"),
                await functions["search_kb"](query="nothing matches this at all"),
                await functions["check_verification"](),
            ]
            await call.runtime.close()
    assert outputs["pipeline"] == outputs["gemini"]
    assert all("MARKER" not in text for text in outputs["gemini"])


# --- fixed lines ---


async def test_the_handover_line_is_omitted_when_the_voice_cannot_speak_fixed_text(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        await connect_log(call)
        session = FakeAgentSession()
        left: list[int] = []
        await call.writer.end(disconnected=False)  # the finalizer ends the call log first
        await finish_handover(session, call.runtime, leave=lambda: left.append(1), fixed_line=False)
        # silenced, closed, ended once; nothing was spoken and no model text stood in for it
        assert session.order == ["input:False", "interrupt:True", "aclose"]
        assert session.said == [] and left == [1] and call.runtime.state == "ended"
        assert count(site, END_LOG) == 1 and count(site, END) == 1


async def test_the_handover_line_is_still_spoken_verbatim_on_the_pipeline_path(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        session = FakeAgentSession()
        await finish_handover(session, call.runtime, leave=lambda: None)
        assert session.said == [
            (HANDOVER_LINE, {"allow_interruptions": False, "add_to_chat_ctx": False})
        ]


def test_each_stack_knows_whether_it_can_speak_fixed_text(livekit_env: None) -> None:
    assert gemini_stack().can_speak_fixed_text is False
    assert build_voice(load_settings(PIPELINE_ENV)).can_speak_fixed_text is True


# --- the call log records the provider and model --------------------------------------------------


@pytest.mark.parametrize(
    "voice",
    [
        VoiceInfo("gemini-live", "gemini-3.8-live"),
        VoiceInfo("livekit-inference", "pipeline:livekit-inference:google/gemma-4-31b-it"),
    ],
)
async def test_the_call_summary_records_the_actual_provider_and_model(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    voice: VoiceInfo,
) -> None:
    async with open_call(site, credential, trusted_credential, voice=voice) as call:
        await connect_log(call)
        await finish(call)
        await finish(call, disconnected=True)  # the shutdown callback: still once
    assert count(site, END_LOG) == 1 and count(site, END) == 1
    (log,) = site.call_logs.values()
    assert f"Voice: {voice.provider} {voice.model}." in log.summary
    assert log.summary.startswith("AI receptionist call (structured summary, no transcript). ")
    assert len(log.summary) <= 2000


# --- the usage line -------------------------------------------------------------------------------


def make_usage(*, gemini: bool) -> AgentSessionUsage:
    items: list[Any] = [
        LLMModelUsage(
            provider="Gemini",
            model="gemini-3.8-live",
            input_tokens=1200,
            input_audio_tokens=900,
            input_text_tokens=300,
            output_tokens=450,
            output_audio_tokens=400,
            output_text_tokens=50,
            output_reasoning_tokens=7,
        )
    ]
    if not gemini:
        items += [
            STTModelUsage(provider="assemblyai", model="x", audio_duration=12.5),
            TTSModelUsage(
                provider="fishaudio", model="y", audio_duration=9.25, characters_count=80
            ),
        ]
    return AgentSessionUsage(model_usage=items)


async def test_the_usage_line_has_numbers_and_labels_only(caplog: pytest.LogCaptureFixture) -> None:
    secret_text = "SECRET-TEXT-from-an-exception-429-RESOURCE_EXHAUSTED-quota"
    ticks = iter([100.0, 161.2])
    usage = CallUsage(VoiceInfo("gemini-live", "gemini-3.8-live"), clock=lambda: next(ticks))
    session: AgentSession[None] = AgentSession()
    usage.attach(session)
    message = llm.ChatMessage(role="assistant", content=["WORDS-THE-MODEL-SAID"])
    for latency in (1.0, 2.0):
        message.metrics = {"e2e_latency": latency}
        session.emit("conversation_item_added", ConversationItemAddedEvent(item=message))
    session.emit(
        "error",
        ErrorEvent(
            error=llm.RealtimeModelError(
                timestamp=0.0, label="x", error=RuntimeError(secret_text), recoverable=False
            ),
            source=None,
        ),
    )
    caplog.set_level(logging.INFO, logger="receptionist.usage")
    usage.emit(make_usage(gemini=True))
    usage.emit(make_usage(gemini=True))  # once per call
    (record,) = [r for r in caplog.records if r.name == "receptionist.usage"]
    line = record.getMessage()
    assert line == (
        "call usage: room=unbound provider=gemini-live model=gemini-3.8-live duration_s=61.20 "
        "replies=2 e2e_latency_mean_s=1.50 e2e_latency_max_s=2.00 llm_in=1200 llm_in_audio=900 "
        "llm_in_text=300 llm_out=450 llm_out_audio=400 llm_out_text=50 llm_out_reasoning=7 "
        "errors=rate_limit(fatal):1 cost_usd=unavailable guard_cum_usd=unavailable "
        "guard_events=unavailable generations=unavailable max_prompt=unavailable "
        "unmetered_generations=unavailable unarmed_usage=unavailable "
        "allowance_remaining=unavailable first_audio_s=unavailable"
    )
    for forbidden in (*MARKERS, secret_text, "WORDS-THE-MODEL-SAID", GOOGLE_KEY):
        assert forbidden not in line


def test_the_pipeline_usage_line_adds_stt_and_tts_figures() -> None:
    usage = CallUsage(VoiceInfo("livekit-inference", "pipeline:x"), clock=lambda: 0.0)
    fields = usage.fields(make_usage(gemini=False))
    assert (fields["stt_audio_s"], fields["tts_audio_s"], fields["tts_chars"]) == (
        "12.50",
        "9.25",
        "80",
    )
    assert "stt_audio_s" not in CallUsage(VoiceInfo("gemini-live", "m")).fields(None)


@pytest.mark.parametrize(
    ("error", "label"),
    [
        (RuntimeError("429 RESOURCE_EXHAUSTED"), "rate_limit"),
        (RuntimeError("You exceeded your current quota"), "rate_limit"),
        (RuntimeError("received 1008 (policy violation) models/x is not found"), "model_rejected"),
        (RuntimeError("403 permission_denied: API key not valid"), "auth"),
        (TimeoutError("timed out"), "timeout"),
        (ConnectionError("connect failed"), "connection"),
        (ValueError("anything else"), "other"),
        (None, "other"),
    ],
)
def test_errors_are_classified_into_a_fixed_vocabulary(
    error: BaseException | None, label: str
) -> None:
    assert classify_error(error) == label


# --- the leak test, Gemini path ---


async def test_nothing_secret_reaches_the_gemini_model_its_tool_surface_the_logs_or_the_summary(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    seed_contacts(site)
    stack = gemini_stack()
    seen: list[str] = [INSTRUCTIONS]
    async with open_call(site, credential, trusted_credential, voice=stack.info) as call:
        await connect_log(call)
        agent = Receptionist(
            call.client, model=stack.model, trusted=call.trusted, clock=lambda: site.now
        )
        assert str(agent.instructions).startswith(INSTRUCTIONS)  # plus the date section
        seen.append(str(agent.instructions))
        tool_ctx = llm.ToolContext(agent.tools)
        declarations, _ = create_tools_config(
            tool_ctx,
            tool_behavior=genai_types.Behavior.NON_BLOCKING,
            use_parameters_json_schema=False,
        )
        seen.append(json.dumps([t.model_dump(mode="json") for t in declarations]))
        functions = tool_ctx.function_tools
        seen.append(await functions["search_kb"](query="opening hours"))
        seen.append(await functions["verify_customer"](contact_ref=CALLER_EMAIL))
        # The code is typed by the caller and travels only on the runtime path, never to the model.
        assert await harness_enters(site, agent) == "verified"
        seen.append(await functions["check_verification"]())
        seen.append(await functions["get_my_profile"]())
        await finish(call)
        await finish(call, disconnected=True)
    (log,) = site.call_logs.values()
    seen.append(log.summary)
    seen.append(" ".join(CallUsage(stack.info).fields(make_usage(gemini=True)).values()))
    seen.append(caplog.text)

    secrets = [
        *MARKERS,
        GOOGLE_KEY,
        *site.issued_tokens,
        *(c.code for c in site.challenges.values()),
        *site.challenges,
    ]
    assert secrets and all(secrets)
    for text in seen:
        for secret in secrets:
            assert secret not in text
    assert "Voice: gemini-live gemini-3.8-live." in log.summary
    assert count(site, END_LOG) == 1 and count(site, END) == 1


# --- S1-4b: model per session, sliding-window compression, the 3.8 thinking guard ---------------


def test_the_model_is_passed_explicitly_and_a_fresh_one_is_made_for_each_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    RecordingRealtimeModel.calls = []
    monkeypatch.setattr(voice_module, "ReconnectingRealtimeModel", RecordingRealtimeModel)
    stack = gemini_stack()
    second = stack.new_model()
    third = stack.new_model()
    assert second is not third and second is not stack.model
    assert [call["model"] for call in RecordingRealtimeModel.calls] == ["gemini-3.8-live"] * 3


def test_context_compression_is_a_sliding_window_with_the_bounded_trigger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    RecordingRealtimeModel.calls = []
    monkeypatch.setattr(voice_module, "ReconnectingRealtimeModel", RecordingRealtimeModel)
    gemini_stack()
    (kwargs,) = RecordingRealtimeModel.calls
    compression = kwargs["context_window_compression"]
    assert isinstance(compression, genai_types.ContextWindowCompressionConfig)
    assert isinstance(compression.sliding_window, genai_types.SlidingWindow)
    assert compression.trigger_tokens == CONTEXT_TRIGGER_TOKENS == 10_000
    assert 1_000 <= CONTEXT_TRIGGER_TOKENS <= 100_000


def test_no_thinking_level_is_sent_for_gemini_3_8_even_if_one_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    RecordingRealtimeModel.calls = []
    monkeypatch.setattr(voice_module, "ReconnectingRealtimeModel", RecordingRealtimeModel)
    settings = load_settings(GEMINI_ENV)
    assert settings.voice.model == "gemini-3.8-live"
    build_voice(replace(settings, voice=replace(settings.voice, thinking_level="high")))
    (kwargs,) = RecordingRealtimeModel.calls
    assert kwargs["thinking_config"] is NOT_GIVEN  # the plugin would raise ValueError otherwise


def test_a_thinking_level_still_reaches_the_extended_thinking_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    RecordingRealtimeModel.calls = []
    monkeypatch.setattr(voice_module, "ReconnectingRealtimeModel", RecordingRealtimeModel)
    settings = load_settings({**GEMINI_ENV, "AGENT_VOICE_TOOL_BEHAVIOR": "non-blocking"})
    voice = replace(settings.voice, model=GEMINI_LIVE_EXTENDED_THINKING_MODEL, thinking_level="low")
    build_voice(replace(settings, voice=voice))
    (kwargs,) = RecordingRealtimeModel.calls
    assert kwargs["thinking_config"].thinking_level == genai_types.ThinkingLevel.LOW
