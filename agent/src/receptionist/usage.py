"""One secret-free usage line per call (INF-01): what the SDK already measures, nothing more.

Owner: "Measure actual inference usage during ordinary integration testing" (duration, token
consumption, latency, rate-limit or concurrency errors) without "a separate extensive benchmarking
exercise". This reads ``AgentSession.usage`` (LiveKit's per-model usage collector, fed by the
Gemini plugin's usage metadata) and two session events; it adds no instrumentation of its own.

The line holds numbers and a fixed vocabulary of labels only: never a transcript, a tool argument
or result, an exception message, a credential or a verification value. It is logged locally and
is not sent to the server: ``calls.log_call`` accepts only its fixed fields.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Callable
from typing import Any

from livekit.agents import AgentSession
from livekit.agents.metrics import (
    AgentSessionUsage,
    LLMModelUsage,
    STTModelUsage,
    TTSModelUsage,
)
from livekit.agents.voice.events import ConversationItemAddedEvent, ErrorEvent

from receptionist.config import VoiceInfo

logger = logging.getLogger("receptionist.usage")

_RATE_WORDS = ("429", "resource_exhausted", "quota", "rate limit", "too many")
_AUTH_WORDS = ("401", "403", "api key", "api_key", "permission_denied", "unauthenticated")
_MODEL_WORDS = ("1008", "policy violation", "not found", "404", "unsupported model")
_TIMEOUT_WORDS = ("timeout", "timed out", "deadline")
_LLM_KEYS = (
    "llm_in",
    "llm_in_audio",
    "llm_in_text",
    "llm_out",
    "llm_out_audio",
    "llm_out_text",
    "llm_out_reasoning",
)


def classify_error(error: object) -> str:
    """A label from a fixed vocabulary. The exception's text is inspected here, never kept."""
    if error is None:
        return "other"
    inner = getattr(error, "error", None)
    if isinstance(inner, BaseException):
        error = inner
    status = getattr(error, "status_code", None) or getattr(error, "code", None)
    text = f"{status} {type(error).__name__} {error}".lower()
    if any(word in text for word in _RATE_WORDS):
        return "rate_limit"
    if any(word in text for word in _AUTH_WORDS):
        return "auth"
    if any(word in text for word in _MODEL_WORDS):
        return "model_rejected"
    if any(word in text for word in _TIMEOUT_WORDS):
        return "timeout"
    if "connect" in text or "websocket" in text or "closed" in text:
        return "connection"
    return "other"


def _num(value: float) -> str:
    return f"{value:.2f}"


def _totals(usage: AgentSessionUsage | None) -> tuple[Counter[str], dict[str, float]]:
    """Token counts, TTS characters and STT/TTS audio seconds, summed over the SDK's model usage."""
    counts: Counter[str] = Counter()
    seconds: dict[str, float] = {"stt_audio_s": 0.0, "tts_audio_s": 0.0}
    for item in usage.model_usage if usage is not None else ():
        if isinstance(item, LLMModelUsage):
            counts["llm_in"] += item.input_tokens
            counts["llm_in_audio"] += item.input_audio_tokens
            counts["llm_in_text"] += item.input_text_tokens
            counts["llm_out"] += item.output_tokens
            counts["llm_out_audio"] += item.output_audio_tokens
            counts["llm_out_text"] += item.output_text_tokens
            counts["llm_out_reasoning"] += item.output_reasoning_tokens
        elif isinstance(item, STTModelUsage):
            seconds["stt_audio_s"] += item.audio_duration
        elif isinstance(item, TTSModelUsage):
            seconds["tts_audio_s"] += item.audio_duration
            counts["tts_chars"] += item.characters_count
    return counts, seconds


class CallUsage:
    """Collects the per-call numbers the SDK exposes and renders the one usage line."""

    def __init__(self, info: VoiceInfo, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._info = info
        self._clock = clock
        self._started = clock()
        self._errors: Counter[str] = Counter()
        self._latencies: list[float] = []
        self._emitted = False

    def attach(self, session: AgentSession[Any]) -> None:
        session.on("error", self._on_error)
        session.on("conversation_item_added", self._on_item)

    def _on_error(self, event: ErrorEvent) -> None:
        label = classify_error(event.error)
        recoverable = getattr(event.error, "recoverable", None)
        self._errors[label if recoverable is not False else f"{label}(fatal)"] += 1

    def _on_item(self, event: ConversationItemAddedEvent) -> None:
        item = event.item
        if item.type != "message" or item.role != "assistant":
            return
        latency = item.metrics.get("e2e_latency")
        if isinstance(latency, int | float):
            self._latencies.append(float(latency))

    def fields(self, usage: AgentSessionUsage | None) -> dict[str, str]:
        out: dict[str, str] = {
            "provider": self._info.provider,
            "model": self._info.model,
            "duration_s": _num(max(self._clock() - self._started, 0.0)),
            "replies": str(len(self._latencies)),
            "e2e_latency_mean_s": (
                _num(sum(self._latencies) / len(self._latencies))
                if self._latencies
                else "unavailable"
            ),
            "e2e_latency_max_s": _num(max(self._latencies)) if self._latencies else "unavailable",
        }
        counts, seconds = _totals(usage)
        for key in _LLM_KEYS:
            out[key] = str(counts[key])
        if self._info.provider == "livekit-inference":
            out["stt_audio_s"] = _num(seconds["stt_audio_s"])
            out["tts_audio_s"] = _num(seconds["tts_audio_s"])
            out["tts_chars"] = str(counts["tts_chars"])
        out["errors"] = (
            ",".join(f"{name}:{count}" for name, count in sorted(self._errors.items())) or "none"
        )
        # The SDK reports no money and no remaining allowance, and the Gemini plugin reports no
        # time-to-first-audio (RealtimeModelMetrics.ttft is -1 there): say so, do not guess.
        out["cost_usd"] = "unavailable"
        out["allowance_remaining"] = "unavailable"
        out["first_audio_s"] = "unavailable"
        return out

    def measured(self, usage: AgentSessionUsage | None) -> dict[str, Any]:
        """The measured numbers the server stores on the AI Session (I4, ``session.end_session``).

        Only what the SDK measured: a value it did not report is left out, never sent as zero. The
        mean and max latency exist only when a reply was measured. Counts and quantities hold no
        content; the labels are the configured provider and model name."""
        counts, seconds = _totals(usage)
        out: dict[str, Any] = {
            "provider": self._info.provider,
            "model": self._info.model,
            "turns": len(self._latencies),
            "error_count": sum(self._errors.values()),
            "rate_limit_count": self._error_count("rate_limit"),
            "auth_error_count": self._error_count("auth"),
        }
        if usage is not None:
            out["llm_input_tokens"] = counts["llm_in"]
            out["llm_output_tokens"] = counts["llm_out"]
        if self._latencies:
            out["e2e_latency_mean_seconds"] = round(sum(self._latencies) / len(self._latencies), 3)
            out["e2e_latency_max_seconds"] = round(max(self._latencies), 3)
        if usage is not None and self._info.provider == "livekit-inference":
            out["stt_audio_seconds"] = round(seconds["stt_audio_s"], 3)
            out["tts_audio_seconds"] = round(seconds["tts_audio_s"], 3)
            out["tts_characters"] = counts["tts_chars"]
        return out

    def _error_count(self, label: str) -> int:
        """Errors of one class, fatal or not (the label may carry a ``(fatal)`` suffix)."""
        return sum(count for name, count in self._errors.items() if name.split("(")[0] == label)

    def emit(self, usage: AgentSessionUsage | None) -> None:
        """Log the usage line once per call; later calls do nothing."""
        if self._emitted:
            return
        self._emitted = True
        fields = self.fields(usage)
        logger.info("call usage: %s", " ".join(f"{k}={v}" for k, v in fields.items()))
