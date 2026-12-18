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

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from google.genai import types as genai_types
from livekit.agents import TurnHandlingOptions, inference, llm
from livekit.agents.types import NOT_GIVEN
from livekit.plugins import google

from receptionist.config import (
    DEFAULT_CONTEXT_TRIGGER_TOKENS,
    DEFAULT_GEMINI_API_VERSION,
    DEFAULT_MAX_OUTPUT_TOKENS,
    AgentSettings,
    ConfigError,
    SpendSettings,
    VoiceInfo,
    voice_info,
)
from receptionist.llm_provider import build_llm


@dataclass(frozen=True)
class VoiceStack:
    """What one call needs from the chosen provider."""

    info: VoiceInfo
    # The conversational model handed to the ``Receptionist`` agent.
    model: llm.LLM[Any] | llm.RealtimeModel
    # ``AgentSession`` keyword arguments (STT, TTS, turn handling); empty for a realtime model.
    session_options: Mapping[str, Any]
    # Whether ``session.say()`` can speak fixed, non-model-authored text. Never true for the
    # Gemini realtime model: LiveKit's ``say()`` needs a TTS, and the plugin has no ``say()``.
    can_speak_fixed_text: bool
    # Logged when the voice session closes with an error; names settings only, never values.
    failure_hint: str


def build_voice(settings: AgentSettings, spend: SpendSettings | None = None) -> VoiceStack:
    voice = settings.voice
    info = voice_info(voice, settings.llm)
    if voice.provider == "gemini-live":
        if voice.google_api_key is None or voice.model is None or voice.voice_name is None:
            raise ConfigError("missing required setting GOOGLE_API_KEY")
        thinking = (
            genai_types.ThinkingConfig(
                thinking_level=genai_types.ThinkingLevel(voice.thinking_level.upper())
            )
            if voice.thinking_level
            else NOT_GIVEN  # the provider's default; reasoning is never switched off
        )
        trigger = spend.context_trigger_tokens if spend else DEFAULT_CONTEXT_TRIGGER_TOKENS
        max_output = spend.max_output_tokens if spend else DEFAULT_MAX_OUTPUT_TOKENS
        realtime = google.realtime.RealtimeModel(
            model=voice.model,
            voice=voice.voice_name,
            api_key=voice.google_api_key.reveal(),  # the plugin also reads GOOGLE_API_KEY
            vertexai=False,  # the Gemini API only; GOOGLE_GENAI_USE_VERTEXAI is not honoured
            thinking_config=thinking,
            api_version=voice.api_version or DEFAULT_GEMINI_API_VERSION,
            # S2-7 spend cap (spec 2.2): sliding-window compression at the trigger, and the reply
            # cap. Plugin names from livekit-plugins-google 1.8.12 (realtime_api.py:265, :276).
            context_window_compression=genai_types.ContextWindowCompressionConfig(
                trigger_tokens=trigger,
                sliding_window=genai_types.SlidingWindow(target_tokens=trigger // 2),
            ),
            max_output_tokens=max_output,
            # The plugin sends it as speech_config.language_code (realtime_api.py:1506); not given
            # = no code is sent. The instructions pin English either way.
            language=voice.language or NOT_GIVEN,
            # Always explicit: the plugin's own default for any ``3.8`` model is NON_BLOCKING.
            tool_behavior=(
                genai_types.Behavior.BLOCKING
                if voice.tool_behavior == "blocking"
                else genai_types.Behavior.NON_BLOCKING
            ),
        )
        return VoiceStack(
            info=info,
            model=realtime,
            session_options={},
            can_speak_fixed_text=False,
            failure_hint=(
                "check AGENT_VOICE_MODEL, GOOGLE_API_KEY and the Gemini API's free-tier limits; "
                "no other model or provider is tried"
            ),
        )
    # D4: LiveKit Inference STT/TTS on LiveKit Cloud (Build tier); not exercised in CI.
    return VoiceStack(
        info=info,
        model=build_llm(settings.llm),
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
    )
