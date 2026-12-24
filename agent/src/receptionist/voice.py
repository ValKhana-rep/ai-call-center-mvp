"""Builds the voice stack from configuration (INF-01): one factory, two providers.

* ``gemini-live`` (default): one speech-to-speech model, ``livekit-plugins-google``'s
  ``google.realtime.RealtimeModel``, which reads and speaks audio itself and calls the same
  function tools. No STT, TTS or turn detector is configured: the model's own voice-activity turn
  detection ends turns (LiveKit docs "Turn detection and VAD").
* ``livekit-inference``: the existing STT + LLM + TTS pipeline on LiveKit Inference (D4), exactly
  as before, kept as the fallback and comparison path.

Constructing either stack makes no network call; the model connects when the session starts.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from google.genai import types as genai_types
from livekit.agents import TurnHandlingOptions, inference, llm
from livekit.agents.types import NOT_GIVEN
from livekit.plugins import google

from receptionist.config import (
    CONTEXT_TRIGGER_TOKENS,
    DEFAULT_GEMINI_API_VERSION,
    DEFAULT_GEMINI_LIVE_MODEL,
    DEFAULT_MAX_OUTPUT_TOKENS,
    AgentSettings,
    ConfigError,
    SpendSettings,
    ThinkingLevel,
    VoiceInfo,
    VoiceSettings,
    voice_info,
)
from receptionist.gemini_reconnect import ReconnectingRealtimeModel
from receptionist.llm_provider import build_llm


@dataclass(frozen=True)
class VoiceStack:
    """What one call needs from the chosen provider."""

    info: VoiceInfo
    # The conversational model handed to the ``Receptionist`` agent (the first one, built here).
    model: llm.LLM[Any] | llm.RealtimeModel
    # ``AgentSession`` keyword arguments (STT, TTS, turn handling); empty for a realtime model.
    session_options: Mapping[str, Any]
    # Whether ``session.say()`` can speak fixed, non-model-authored text. Never true for the
    # Gemini realtime model: LiveKit's ``say()`` needs a TTS, and the plugin has no ``say()``.
    can_speak_fixed_text: bool
    # Logged when the voice session closes with an error; names settings only, never values.
    failure_hint: str
    # A new conversational model for each model session. A closed Gemini RealtimeSession is dead
    # and its client is closed, so a second session must never reuse a model's session object.
    new_model: Callable[[], Any]


def _thinking_config(model: str, level: ThinkingLevel | None) -> Any:
    # gemini-3.8-live rejects thinking_level on the Gemini API (the plugin raises ValueError for
    # it), so the guard omits the setting for that model. The provider's default stays in force.
    if level is None or model.removeprefix("models/") == DEFAULT_GEMINI_LIVE_MODEL:
        return NOT_GIVEN
    return genai_types.ThinkingConfig(thinking_level=genai_types.ThinkingLevel(level.upper()))


def _context_compression(trigger_tokens: int) -> genai_types.ContextWindowCompressionConfig:
    # Without compression the Live session ends at the provider's time limit; the sliding window
    # keeps a call alive past it. The trigger is the context size, in tokens, that starts it, and
    # the window keeps half of it (S2-7 spend cap, spec 2.2).
    return genai_types.ContextWindowCompressionConfig(
        sliding_window=genai_types.SlidingWindow(target_tokens=trigger_tokens // 2),
        trigger_tokens=trigger_tokens,
    )


def _realtime_model(
    voice: VoiceSettings, spend: SpendSettings | None = None
) -> google.realtime.RealtimeModel:
    if voice.google_api_key is None or voice.model is None or voice.voice_name is None:
        raise ConfigError("missing required setting GOOGLE_API_KEY")
    return ReconnectingRealtimeModel(
        # Explicit: the plugin's own default model is the 2.5 preview, not the owner's model.
        model=voice.model,
        voice=voice.voice_name,
        api_key=voice.google_api_key.reveal(),  # the plugin also reads GOOGLE_API_KEY
        vertexai=False,  # the Gemini API only; GOOGLE_GENAI_USE_VERTEXAI is not honoured
        thinking_config=_thinking_config(voice.model, voice.thinking_level),
        api_version=voice.api_version or DEFAULT_GEMINI_API_VERSION,
        # The plugin sends it as speech_config.language_code (realtime_api.py:1506); not given
        # = no code is sent. The instructions pin English either way.
        language=voice.language or NOT_GIVEN,
        # Always explicit: the plugin's own default for any ``3.8`` model is NON_BLOCKING.
        tool_behavior=(
            genai_types.Behavior.BLOCKING
            if voice.tool_behavior == "blocking"
            else genai_types.Behavior.NON_BLOCKING
        ),
        # S2-7 spend cap (spec 2.2): compression at the trigger and the reply cap, from the
        # worker's own CALL_* settings. Plugin names from livekit-plugins-google 1.8.12
        # (realtime_api.py:265, :276).
        context_window_compression=_context_compression(
            spend.context_trigger_tokens if spend else CONTEXT_TRIGGER_TOKENS
        ),
        max_output_tokens=spend.max_output_tokens if spend else DEFAULT_MAX_OUTPUT_TOKENS,
    )


def build_voice(settings: AgentSettings, spend: SpendSettings | None = None) -> VoiceStack:
    voice = settings.voice
    info = voice_info(voice, settings.llm)
    if voice.provider == "gemini-live":
        first = _realtime_model(voice, spend)  # validates the key, model and voice; no network call

        def new_realtime() -> Any:
            return _realtime_model(voice, spend)

        return VoiceStack(
            info=info,
            model=first,
            session_options={},
            can_speak_fixed_text=False,
            failure_hint=(
                "check AGENT_VOICE_MODEL, GOOGLE_API_KEY and the Gemini API's free-tier limits; "
                "no other model or provider is tried"
            ),
            new_model=new_realtime,
        )

    # D4: LiveKit Inference STT/TTS on LiveKit Cloud (Build tier); not exercised in CI.
    def new_pipeline() -> Any:
        return build_llm(settings.llm)

    return VoiceStack(
        info=info,
        model=new_pipeline(),
        session_options={
            "stt": inference.STT(model="assemblyai/assemblyai-stt-3-7-realtime-agent"),
            "tts": inference.TTS(
                model="fishaudio/s2.1-pro", voice="fa4c9eb3dccc4806b382b40d61c6b10a"
            ),
            "turn_handling": TurnHandlingOptions(
                turn_detection=inference.TurnDetector(),
                preemptive_generation={"enabled": True},
            ),
        },
        can_speak_fixed_text=True,
        failure_hint="check the LiveKit Inference and AGENT_LLM_* settings",
        new_model=new_pipeline,
    )
