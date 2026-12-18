"""The worker's own per-call spend guard (S2-7 Sol r12, spec section 2.3).

The guard is numeric only. It reads the token counts the Gemini plugin reports for each model
turn, costs them at conservative rates, and ends the call before the call's cost can pass the
ceiling the worker was started with. It never sees or keeps a transcript, a tool argument or an
exception message, and every line it writes carries the dispatched room.

Enforcement lives here, in the worker, so it does not depend on the harness or on any log reader.
The harness repeats the same arithmetic from the room-bound log lines (lib/usage.mjs).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from receptionist.config import SpendSettings

logger = logging.getLogger("receptionist.spend")

# USD per 1M tokens, the conservative paid-tier rates in docs/receptionist/PRICING-2026-12-18.md.
RATE_IN_AUDIO = 3.00
RATE_IN_TEXT = 0.75
RATE_OUT_AUDIO = 12.00
RATE_OUT_TEXT = 4.50
RATE_REASONING = 12.00

# `RealtimeModelMetrics.type` (livekit-agents 1.8.12, metrics/base.py:187).
REALTIME_METRICS_TYPE = "realtime_model_metrics"

# Generations that may be awaiting their usage event at once (a barge-in overlaps two).
MAX_UNMETERED = 2

Scheduler = Callable[[float, Callable[[], None]], None]


def _count(value: Any) -> int:
    """A token count from the usage metadata; a missing or non-numeric value counts as zero."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0
    return max(int(value), 0)


def _details(metrics: Any, name: str) -> Any:
    return getattr(metrics, name, None)


def turn_usd(prompt_tokens: int, max_output_tokens: int) -> float:
    """One model turn at the audio rates: the prompt, plus a full reply of the output cap."""
    return (prompt_tokens * RATE_IN_AUDIO + max_output_tokens * RATE_OUT_AUDIO) / 1e6


def event_usd(metrics: Any) -> tuple[float, dict[str, int]]:
    """The conservative cost of one usage event, and the token split it was costed from.

    Input audio, and any input the details do not account for, is costed at the audio rate.
    Cached input is costed again at the audio rate on top (over-counting is the safe direction).
    Reasoning tokens are not exposed by the plugin, so they are derived as the usage total minus
    input and output (``total_tokens`` counts thinking) and costed at the audio output rate on top.
    """
    prompt = _count(getattr(metrics, "input_tokens", 0))
    reply = _count(getattr(metrics, "output_tokens", 0))
    total = _count(getattr(metrics, "total_tokens", 0))
    in_details = _details(metrics, "input_token_details")
    out_details = _details(metrics, "output_token_details")
    in_audio = _count(getattr(in_details, "audio_tokens", 0))
    in_text = _count(getattr(in_details, "text_tokens", 0))
    in_cached = _count(getattr(in_details, "cached_tokens", 0))
    in_other = max(prompt - in_audio - in_text, 0)
    out_audio = _count(getattr(out_details, "audio_tokens", 0))
    out_text = _count(getattr(out_details, "text_tokens", 0))
    out_other = max(reply - out_audio - out_text, 0)
    reasoning = max(total - prompt - reply, 0)
    split = {
        "in_audio": in_audio,
        "in_text": in_text,
        "in_cached": in_cached,
        "in_other": in_other,
        "out_audio": out_audio,
        "out_text": out_text,
        "out_other": out_other,
        "out_reasoning": reasoning,
        "prompt": prompt,
    }
    usd = (
        (in_audio + in_other + in_cached) * RATE_IN_AUDIO
        + in_text * RATE_IN_TEXT
        + (out_audio + out_other) * RATE_OUT_AUDIO
        + out_text * RATE_OUT_TEXT
        + reasoning * RATE_REASONING
    ) / 1e6
    return usd, split


def _call_later(delay: float, fn: Callable[[], None]) -> None:
    asyncio.get_running_loop().call_later(delay, fn)


class CallSpendGuard:
    """Meters one call. ``end_call(reason)`` must end the call (agent.py wires it to shutdown)."""

    def __init__(
        self,
        settings: SpendSettings,
        room: str,
        end_call: Callable[[str], None],
        clock: Callable[[], float] = time.monotonic,
        schedule: Scheduler | None = None,
    ) -> None:
        self._settings = settings
        self._room = room
        self._end_call = end_call
        self._clock = clock
        self._schedule_fn: Scheduler | None = schedule
        self._session: Any = None
        self._cum = 0.0
        self._events = 0
        self._generations = 0
        self._seen_requests: set[str] = set()
        self._unmetered: deque[int] = deque()
        self._serial = 0
        self._max_prompt = 0
        self._stopped = False
        self._started = clock()

    @property
    def stopped(self) -> bool:
        return self._stopped

    @property
    def reserve_usd(self) -> float:
        """Two worst-case turns at the context cap: what the guard keeps back for a breach."""
        return 2 * turn_usd(self._settings.context_cap_tokens, self._settings.max_output_tokens)

    def attach(self, session: Any) -> None:
        """Subscribe to the session, log the budget line once and start the max-duration timer."""
        self._session = session
        s = self._settings
        logger.info(
            "call budget: room=%s guard=on ceiling_usd=%g reserve_usd=%.6f "
            "context_trigger_tokens=%d context_cap_tokens=%d max_output_tokens=%d "
            "model_context_tokens=%s max_turns=%d max_call_s=%d",
            self._room,
            s.ceiling_usd,
            self.reserve_usd,
            s.context_trigger_tokens,
            s.context_cap_tokens,
            s.max_output_tokens,
            s.model_context_tokens,
            s.max_model_turns,
            s.max_call_seconds,
        )
        session.on("metrics_collected", self._on_metrics)
        session.on("speech_created", self._on_speech)
        session.on("agent_state_changed", self._on_state)
        schedule = self._schedule_fn or _call_later
        schedule(float(s.max_call_seconds), lambda: self.stop("max-duration"))

    def _on_metrics(self, event: Any) -> None:
        self.observe(getattr(event, "metrics", event))

    def _on_state(self, event: Any) -> None:
        # Subscribed so the guard sees agent state; no decision reads it yet.
        del event

    def _on_speech(self, event: Any) -> None:
        # Every realtime generation (spoken or tool-call-only) creates a speech handle and this
        # event; `say` is TTS text, not a Gemini generation.
        if getattr(event, "source", "generate_reply") != "say":
            self._generation_started()

    def _generation_started(self) -> None:
        """A Gemini generation began; it keeps its own watchdog until its usage arrives.

        A guest barge-in can start a generation before the previous one reports usage, so up to
        two may be outstanding (the breach allowance covers two full-window turns). A third ends
        the call.
        """
        if self._stopped:
            return
        if len(self._unmetered) >= MAX_UNMETERED:
            self.stop("usage-missing")
            return
        self._serial += 1
        serial = self._serial
        self._unmetered.append(serial)
        if self._cum + self._cut_reserve() >= self._settings.ceiling_usd:
            self.stop("spend-ceiling")
            return
        schedule = self._schedule_fn or _call_later
        schedule(
            float(self._settings.usage_watchdog_s),
            lambda: self._check_watchdog(serial),
        )

    def _check_watchdog(self, serial: int) -> None:
        # The generation is still unmetered after the watchdog: its cost is unobserved.
        if not self._stopped and serial in self._unmetered:
            self.stop("usage-missing")

    def observe(self, metrics: Any) -> None:
        """Cost one Gemini usage event, log it and run the stop checks in order.

        Only a realtime-model metric counts: STT, TTS, VAD and turn-detection metrics arrive on
        the same session event and are not usage of the Gemini generation.
        """
        if self._stopped or getattr(metrics, "type", None) != REALTIME_METRICS_TYPE:
            return
        usd, split = event_usd(metrics)
        self._cum += usd
        self._events += 1
        request = getattr(metrics, "request_id", None)
        if isinstance(request, str) and request:
            if request not in self._seen_requests:
                self._seen_requests.add(request)
                self._generations += 1
                self._match_generation()
        else:
            self._generations += 1
            self._match_generation()
        self._max_prompt = max(self._max_prompt, split["prompt"])
        s = self._settings
        logger.info(
            "call usage turn: room=%s n=%d gen=%d prompt=%d in_audio=%d in_text=%d in_cached=%d "
            "in_other=%d out_audio=%d out_text=%d out_reasoning=%d out_other=%d "
            "event_usd=%.6f cum_usd=%.6f ceiling_usd=%g",
            self._room,
            self._events,
            self._generations,
            split["prompt"],
            split["in_audio"],
            split["in_text"],
            split["in_cached"],
            split["in_other"],
            split["out_audio"],
            split["out_text"],
            split["out_reasoning"],
            split["out_other"],
            usd,
            self._cum,
            s.ceiling_usd,
        )
        if split["prompt"] > s.context_cap_tokens:
            self.stop("context-breach")
        elif self._cum + self._cut_reserve() >= s.ceiling_usd:
            self.stop("spend-ceiling")
        elif self._generations >= s.max_model_turns:
            self.stop("max-turns")

    def _cut_reserve(self) -> float:
        """max(2, outstanding + 1) worst-case turns: the unmetered work plus the next turn."""
        turns = max(2, len(self._unmetered) + 1)
        return turns * self.reserve_usd / 2

    def _match_generation(self) -> None:
        """A new response id (or an id-less event) is the usage of the oldest open generation."""
        if self._unmetered:
            self._unmetered.popleft()

    def stop(self, reason: str) -> None:
        """End the call once. The session stops generating audio first (best effort)."""
        if self._stopped:
            return
        self._stopped = True
        logger.warning(
            "call spend stop: room=%s reason=%s cum_usd=%.6f", self._room, reason, self._cum
        )
        if self._session is not None:
            try:
                self._session.interrupt()
            except Exception as exc:  # best effort: the call ends either way
                logger.warning("call spend interrupt not sent (%s)", type(exc).__name__)
        try:
            self._end_call(reason)
        except Exception as exc:
            logger.error("call spend end not signalled (%s)", type(exc).__name__)

    def summary(self) -> dict[str, float | int]:
        """The guard's totals for the final usage line."""
        return {
            "cum_usd": round(self._cum, 6),
            "events": self._events,
            "generations": self._generations,
            "max_prompt": self._max_prompt,
        }
