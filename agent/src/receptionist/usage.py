"""One secret-free usage line per call (INF-01): what the SDK already measures, nothing more.

Owner: "Measure actual inference usage during ordinary integration testing" (duration, token
consumption, latency, rate-limit or concurrency errors) without "a separate extensive benchmarking
exercise". This reads ``AgentSession.usage`` (LiveKit's per-model usage collector, fed by the
Gemini plugin's usage metadata) and two session events; it adds no instrumentation of its own.

The line holds numbers and a fixed vocabulary of labels only: never a transcript, a tool argument
or result, an exception message, a credential or a verification value. It is logged locally and
is not sent to the server: ``calls.end_call_log`` accepts only its fixed fields.

A logical call can run more than one AgentSession (A-2). ``CallUsageLedger`` keeps each finalized
session usage and produces one aggregate over all of them; its ``settle`` is the single settle
the call-binding port receives (C-2).
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from livekit.agents import AgentSession
from livekit.agents.metrics import (
    AgentSessionUsage,
    LLMModelUsage,
    STTModelUsage,
    TTSModelUsage,
)
from livekit.agents.voice.events import ConversationItemAddedEvent, ErrorEvent

from receptionist.config import VoiceInfo

if TYPE_CHECKING:
    from receptionist.call_binding import CallBinder
    from receptionist.spend import CallSpendGuard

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

_UsageArg = AgentSessionUsage | None | Sequence[AgentSessionUsage | None]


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


def _as_usages(usage: _UsageArg) -> list[AgentSessionUsage | None]:
    if usage is None or isinstance(usage, AgentSessionUsage):
        return [usage]
    return list(usage)


class CallUsage:
    """Collects the per-call numbers the SDK exposes and renders the one usage line."""

    def __init__(
        self,
        info: VoiceInfo,
        *,
        clock: Callable[[], float] = time.monotonic,
        room: str | None = None,
        guard: CallSpendGuard | None = None,
    ) -> None:
        self._info = info
        self._room = room
        self._guard = guard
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

    def fields(self, usage: _UsageArg) -> dict[str, str]:
        """The usage line's fields. A single usage, or a list summed over every session."""
        usages = _as_usages(usage)
        out: dict[str, str] = {
            "room": self._room or "unbound",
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
        counts: Counter[str] = Counter()
        seconds: dict[str, float] = {"stt_audio_s": 0.0, "tts_audio_s": 0.0}
        llm_seen = False
        for session_usage in usages:
            if session_usage is None:
                continue
            for item in session_usage.model_usage:
                if isinstance(item, LLMModelUsage):
                    llm_seen = True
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
        # No provider usage (none reported, or any session's usage or LLM usage missing) is
        # "unavailable", never a zero or a partial sum: either would under-count the spend cap.
        measured = llm_seen and all(
            u is not None and any(isinstance(item, LLMModelUsage) for item in u.model_usage)
            for u in usages
        )
        for key in _LLM_KEYS:
            out[key] = str(counts[key]) if measured else "unavailable"
        if self._info.provider == "livekit-inference":
            out["stt_audio_s"] = _num(seconds["stt_audio_s"]) if measured else "unavailable"
            out["tts_audio_s"] = _num(seconds["tts_audio_s"]) if measured else "unavailable"
            out["tts_chars"] = str(counts["tts_chars"]) if measured else "unavailable"
        out["errors"] = (
            ",".join(f"{name}:{count}" for name, count in sorted(self._errors.items())) or "none"
        )
        # The SDK reports no money and no remaining allowance, and the Gemini plugin reports no
        # time-to-first-audio (RealtimeModelMetrics.ttft is -1 there): say so, do not guess.
        out["cost_usd"] = "unavailable"
        guard = self._guard.summary() if self._guard is not None else None
        out["guard_cum_usd"] = f"{guard['cum_usd']:.6f}" if guard else "unavailable"
        out["guard_events"] = str(guard["events"]) if guard else "unavailable"
        out["generations"] = str(guard["generations"]) if guard else "unavailable"
        out["max_prompt"] = str(guard["max_prompt"]) if guard else "unavailable"
        # Generations with no usage event when the call ended; each is already charged at the
        # full-window worst case inside guard_cum_usd (spend.py close()).
        out["unmetered_generations"] = (
            str(guard["unmetered_generations"]) if guard else "unavailable"
        )
        out["unarmed_usage"] = str(guard["unarmed_usage"]) if guard else "unavailable"
        out["allowance_remaining"] = "unavailable"
        out["first_audio_s"] = "unavailable"
        return out

    def close_guard(self) -> None:
        """Close the call's spend guard (idempotent); call only after every session is closed."""
        if self._guard is not None:
            self._guard.close()

    def emit_unavailable(self, missing: int, model_sessions: int) -> None:
        """The whole-call line when a session's usage is missing: no measured fields, so the line
        is never read as a full measurement. Logged once, like :meth:`emit`."""
        if self._emitted:
            return
        self._emitted = True
        # The room is the same field as the normal line, so the harness reads it as its own record.
        logger.info(
            "call usage: room=%s unavailable=1 missing_sessions=%d model_sessions=%d",
            self._room or "unbound",
            missing,
            model_sessions,
        )

    def charge_unfinished(self, token: object) -> None:
        """A session still expected when the call settles: its usage is unknown, so the guard
        charges it at the worst case, once (review round 3, B5). Its agent session is the token's
        ``session``; the guard dedupes, and it charges nothing once closed."""
        if self._guard is not None:
            self._guard.charge_unfinished(getattr(token, "session", None))

    def emit(self, usage: _UsageArg) -> None:
        """Log the usage line once per call; later calls do nothing. A single usage, or a list
        summed over every session of the call."""
        if self._emitted:
            return
        self._emitted = True
        fields = self.fields(usage)
        logger.info("call usage: %s", " ".join(f"{k}={v}" for k, v in fields.items()))


@dataclass(eq=False)
class PendingStart:
    """A session whose SDK start is running: the ledger's token until it has a ModelSession.
    ``session`` is its AgentSession, the one the guard charges."""

    session: object


@dataclass(frozen=True)
class UsageAggregate:
    """One call's usage over all of its AgentSessions: numbers and labels only."""

    fields: dict[str, str] = field(default_factory=dict)
    model_sessions: int = 0


class CallUsageLedger:
    """Append-only finalized usages of one logical call, and the single aggregate of them."""

    def __init__(self, collector: CallUsage) -> None:
        self._collector = collector
        self._usages: list[AgentSessionUsage] = []
        # Sessions whose close went past the limit and whose snapshot has not arrived (S1-4c F1,
        # review B2), and the sessions already counted (a late snapshot is counted once).
        self._expected: list[object] = []
        self._counted: list[object] = []
        # Sessions whose close raised: missing for good.
        self._failed: list[object] = []
        self._settled = False
        self._emitted = False

    @property
    def model_sessions(self) -> int:
        return len(self._usages)

    def expect(self, token: object) -> None:
        """A session whose close went past the limit: its snapshot is missing until it arrives.
        Until then the aggregate is not measured, so the reservation settles at its full value. A
        session already counted (its snapshot arrived first) is not expected again (review P6)."""
        if any(item is token for item in self._counted):
            return
        if not any(item is token for item in self._expected):
            self._expected.append(token)

    def withdraw(self, token: object) -> None:
        """A pending start that ended: its ModelSession takes over, or no session ran."""
        self._expected = [item for item in self._expected if item is not token]

    def fail(self, token: object) -> None:
        """A session whose close raised: its usage is missing, also if a snapshot arrives later,
        and the guard charges it at once (once per session)."""
        self._failed.append(token)
        if not any(item is token for item in self._expected):
            self._expected.append(token)
        self._collector.charge_unfinished(token)

    def fail_start(self, session: object) -> None:
        """A start that raised after the SDK began: its session's usage is missing for good and
        charged once. The pending token of a recovery start is the one kept."""
        pending = next(
            (
                item
                for item in self._expected
                if isinstance(item, PendingStart) and item.session is session
            ),
            None,
        )
        self.fail(pending or PendingStart(session))

    def add(self, usage: AgentSessionUsage, token: object | None = None) -> None:
        """Keep one session's finalized usage. Usages are never replaced or removed. A snapshot of a
        session that was expected clears the expectation; a session already counted adds nothing."""
        if token is not None:
            if any(item is token for item in self._failed + self._counted):
                return
            self._counted.append(token)
            self._expected = [item for item in self._expected if item is not token]
        self._usages.append(usage)

    def aggregate(self) -> UsageAggregate:
        if self._expected:
            # A session's usage is missing: not measured (no fields), so the full reservation
            # settles.
            return UsageAggregate(fields={}, model_sessions=len(self._usages))
        return UsageAggregate(
            fields=self._collector.fields(list(self._usages)),
            model_sessions=len(self._usages),
        )

    def _charge_expected(self) -> None:
        """Charge every session still expected (its close is open): once per session, on the guard,
        before the guard closes. A session whose snapshot arrives first is no longer expected."""
        for token in list(self._expected):
            self._collector.charge_unfinished(token)

    def emit(self) -> None:
        """Log one usage.aggregate line and one ``call usage`` line for the whole call; later calls
        do nothing. Order: the expected sessions are charged, then the guard closes, then the lines
        (review round 3, B5)."""
        if self._emitted:
            return
        self._emitted = True
        # S2-7: the guard closes after the last session is closed (timers off, unmetered turns
        # charged) and before any final line, so no stop line can follow them.
        self._charge_expected()
        self._collector.close_guard()
        aggregate = self.aggregate()
        line = " ".join(f"{k}={v}" for k, v in aggregate.fields.items())
        logger.info("usage.aggregate: %s model_sessions=%d", line, aggregate.model_sessions)
        if self._expected:
            # A session is still missing (review P7): the line says so and gives no measured fields.
            self._collector.emit_unavailable(len(self._expected), len(self._usages))
            return
        # The harness's whole-call line (call usage:, with the guard fields) over every session.
        self._collector.emit(list(self._usages))

    async def settle(self, binder: CallBinder, reservation_id: str) -> bool:
        """Settle the call once with the aggregate. A second call audits and does nothing."""
        if self._settled:
            logger.info("ledger.settle_duplicate")
            return False
        self._settled = True
        self._charge_expected()  # before the settlement reads the aggregate (review round 3, B5)
        await binder.settle(reservation_id, self.aggregate())
        return True
