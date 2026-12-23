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

# Extra seconds a generation that is armed but never speaks may stay unmetered before the backstop
# deadline ends the call: usage_watchdog_s plus this. Gemini sends usage at turn_complete, after
# the whole spoken reply (livekit-plugins-google realtime_api.py:1657-1658: "gemini delays
# turn_complete until it thinks client-side playback finished"), and a reply is at most
# max_output_tokens (~2048 tokens, about 80 s of audio at the observed ~25 tokens/s, in practice
# 10-15 s). 60 s covers a long reply that is still playing; it only bounds a generation that never
# reaches the speaking -> listening transition (a tool-only generation, L-32).
USAGE_REPLY_ALLOWANCE_S = 60.0

# `AgentStateChangedEvent.old_state` / `new_state` values (livekit-agents 1.8.12
# voice/events.py:328 and :338-342): "initializing", "idle", "listening", "thinking", "speaking".
_REPLYING_STATES = ("speaking", "thinking")

# The call's single scheduling primitive. It may return a handle with ``cancel()`` (asyncio's
# ``TimerHandle`` does); a scheduler that returns nothing is tolerated, the closed flag then
# makes the callbacks inert.
Scheduler = Callable[[float, Callable[[], None]], Any]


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


def _call_later(delay: float, fn: Callable[[], None]) -> Any:
    return asyncio.get_running_loop().call_later(delay, fn)


class CallSpendGuard:
    """Meters one call. ``end_call(reason)`` must end the call (agent.py wires it to shutdown)."""

    def __init__(
        self,
        settings: SpendSettings,
        room: str,
        end_call: Callable[[str], None],
        clock: Callable[[], float] = time.monotonic,
        schedule: Scheduler | None = None,
        charge_stops: Callable[[], bool] | None = None,
        staff_call: Callable[[], bool] | None = None,
    ) -> None:
        self._settings = settings
        self._room = room
        self._end_call = end_call
        # Whether a charge past the ceiling may end the call now (not after it ended).
        self._charge_stops = charge_stops
        # Whether staff have the call now (S1-4c F1, round 5): then only the duration limit ends it.
        self._staff_call = staff_call
        self._reason: str | None = None  # the reason of the stop now in effect
        self._held_back: str | None = None  # a stop remembered while staff have the call
        self._duration_over = False
        self._duration_armed = False
        self._logged: set[str] = set()
        # Sessions attached whose close has not finished: a held-back stop silences each of them.
        self._live: list[Any] = []
        self._clock = clock
        self._schedule_fn: Scheduler | None = schedule
        self._session: Any = None
        self._attached = False
        self._cum = 0.0
        self._events = 0
        self._generations = 0
        # request id -> sequence number of the last usage event that carried it.
        self._seen_requests: dict[str, int] = {}
        # Outstanding generations, oldest first: (serial, sequence number when armed).
        self._unmetered: deque[tuple[int, int]] = deque()
        self._serial = 0
        # The highest serial armed when the current reply began speaking (or thinking): only those
        # generations belong to the reply, so only their deadlines restart when it finishes.
        self._reply_serial = 0
        self._seq = 0
        self._unarmed_usage = 0
        self._closed = False
        self._charged_unmetered = 0
        # Sessions that did not close within the close limit (P-309), each charged once.
        self._unfinished: list[Any] = []
        self._timers: list[Any] = []
        # serial -> (clock time armed, deadline token, deadline handle). The token makes a
        # replaced deadline inert even if its handle cannot be cancelled.
        self._armed: dict[int, tuple[float, int, Any]] = {}
        # The AgentSession whose realtime model started each open generation (S1-4b: a call can
        # run several), so a session that closes retires only its own generations.
        self._owner: dict[int, Any] = {}
        # id(realtime session) -> (realtime session, owning AgentSession). The session is kept so
        # its id cannot be reused; the owner is the AgentSession current when it was bound.
        self._bound_rt: dict[int, tuple[Any, Any]] = {}
        # AgentSessions attached and not yet closed, oldest first.
        self._open: list[Any] = []
        self._deadline_token = 0
        self._max_prompt = 0
        self._stopped = False
        self._started = clock()

    @property
    def stopped(self) -> bool:
        return self._stopped

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def reserve_usd(self) -> float:
        """Two worst-case turns at the context cap: what the guard keeps back for a breach."""
        return 2 * turn_usd(self._settings.context_cap_tokens, self._settings.max_output_tokens)

    def attach(self, session: Any) -> None:
        """Subscribe to a model session of the call.

        A logical call can run several AgentSessions (S1-4b: the first, and one per recovery);
        the guard is one per call and is attached to each of them before it starts. The first
        attach logs the budget line (the max-duration timer starts at :meth:`call_connected`);
        a later one only
        subscribes to the new session and makes it the one the guard interrupts and binds (until
        it closes: see session_closed). The cumulative cost, the outstanding generations and the
        ceiling carry over.
        """
        self._session = session
        if not any(item is session for item in self._open):
            self._open.append(session)
            self._live.append(session)
        session.on("metrics_collected", self._on_metrics)
        session.on("speech_created", self._on_speech)
        session.on("agent_state_changed", self._on_state)
        if self._attached:
            return
        self._attached = True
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

    def call_connected(self) -> None:
        """The guest is in the call (``call.connected``): the max-duration timer counts from
        here, once. Before that the connect timeout ends a call nobody joins."""
        if self._duration_armed or self._closed:
            return
        self._duration_armed = True
        limit = float(self._settings.max_call_seconds)
        self._set_timer(limit, lambda: self.stop("max-duration"))

    def _set_timer(self, delay: float, fn: Callable[[], None]) -> None:
        handle = (self._schedule_fn or _call_later)(delay, fn)
        if handle is not None:
            self._timers.append(handle)

    def bind_realtime(self, rt_session: Any) -> bool:
        """Arm on the realtime model's ``generation_created``: the proof a Gemini turn started.

        livekit-agents 1.8.12: ``AgentActivity`` subscribes to the same event
        (agent_activity.py:1300) and only the plugin emits it, from ``_start_new_generation``
        (livekit-plugins-google realtime_api.py:1577), for a server turn and for the turn a
        ``generate_reply`` waits on alike. A speech handle that is interrupted before it is
        authorized returns from ``_realtime_reply_task`` without calling the model
        (agent_activity.py:4366-4368), so it never emits the event and never arms.
        Each realtime session is bound once and remembers the AgentSession that was current when
        it was bound: every generation it reports is owned by that session.
        Returns True when this call bound a session not bound before.
        """
        if rt_session is None or id(rt_session) in self._bound_rt:
            return False
        owner = self._session
        self._bound_rt[id(rt_session)] = (rt_session, owner)
        rt_session.on("generation_created", lambda _event, o=owner: self._generation_started(o))
        return True

    @property
    def bound(self) -> bool:
        """True once the guard listens to a realtime session's ``generation_created``."""
        return bool(self._bound_rt)

    def bind_current(self) -> bool:
        """Bind to the session's current realtime model, if the agent is running one.

        Returns True only when this call bound a session not bound before.
        """
        if self._session is None:
            return False
        try:
            rt_session = self._session.current_agent.realtime_llm_session
        except Exception:  # not running yet, or no realtime session: nothing to bind
            return False
        return self.bind_realtime(rt_session)

    def _on_metrics(self, event: Any) -> None:
        self.observe(getattr(event, "metrics", event))

    def _on_state(self, event: Any) -> None:
        """Track reply boundaries: a reply starts (speaking, or thinking from outside a reply)
        and then finishes (speaking or thinking -> listening).

        When a reply starts, its serial is recorded, so a generation armed later (a guest who
        talks over the playback tail) belongs to the next reply. When it finishes, the usage
        watchdog of every unmetered generation of that reply is armed afresh.

        Gemini reports usage at turn_complete, after the whole spoken reply, so the usage
        deadline of an unmetered generation can only start counting once that reply is over.
        """
        if self._deaf():
            return
        old = getattr(event, "old_state", None)
        new = getattr(event, "new_state", None)
        if new == "speaking" or (new == "thinking" and old not in _REPLYING_STATES):
            # A generation armed after this point (a guest who talks over the playback tail)
            # belongs to the next reply and keeps its backstop until that reply ends.
            self._reply_serial = self._serial
            return
        if new != "listening" or old not in _REPLYING_STATES:
            return
        for item in list(self._unmetered):
            if item[0] <= self._reply_serial:
                self._arm_deadline(item[0], float(self._settings.usage_watchdog_s))

    def _on_speech(self, event: Any) -> None:
        # A speech handle is NOT a generation (it can be interrupted before the model is called),
        # so this event never arms on its own. It binds a realtime session the guard missed
        # (created after attach: the greeting, or a handoff) and arms only a server-initiated
        # speech: its generation_created already fired on the unbound session (livekit-agents
        # 1.8.12 agent_activity.py:2456-2473 emits speech_created from inside that handler). A
        # generate_reply speech (user_initiated=True, agent_activity.py:1897-1900) is emitted
        # BEFORE the model is asked, so the generation_created that follows on the now-bound
        # session arms it exactly once; arming here as well would count it twice.
        if getattr(event, "source", "generate_reply") == "say":
            return
        if self.bind_current() and getattr(event, "user_initiated", True) is False:
            self._generation_started(self._session)

    def _generation_started(self, owner: Any) -> None:
        """A Gemini generation began; it keeps its own watchdog until its usage arrives.

        A guest barge-in can start a generation before the previous one reports usage, so up to
        two may be outstanding (the breach allowance covers two full-window turns). A third ends
        the call.
        """
        if self._deaf():
            return
        if len(self._unmetered) >= MAX_UNMETERED:
            # generation_created fires when the turn opens, before its usage can exist: the
            # call ends here, so exposure stays the two unmetered turns already in flight.
            self.stop("usage-missing")
            if not self._staff_has_call():
                return  # in a staff call the turn is still counted
        self._serial += 1
        self._seq += 1
        serial = self._serial
        self._unmetered.append((serial, self._seq))
        self._owner[serial] = owner
        if self._held_back is not None:
            # P-330 (a): a generation opened after a held-back stop is interrupted again.
            self._silence_live()
        if self._over_ceiling():
            self.stop("spend-ceiling")
            if not self._staff_has_call():
                return
        now = self._clock()
        logger.info(
            "call generation: room=%s serial=%d t=%.1f", self._room, serial, now - self._started
        )
        # Backstop: a generation that never speaks (and so never goes speaking -> listening)
        # still cannot stay unmetered for ever. A reply that finishes restarts it at the watchdog.
        self._arm_deadline(
            serial, float(self._settings.usage_watchdog_s) + USAGE_REPLY_ALLOWANCE_S, armed_at=now
        )

    def _arm_deadline(self, serial: int, delay: float, armed_at: float | None = None) -> None:
        previous = self._armed.get(serial)
        if armed_at is None:
            armed_at = previous[0] if previous else self._clock()
        if previous is not None:
            cancel = getattr(previous[2], "cancel", None)
            if callable(cancel):
                try:
                    cancel()
                except Exception as exc:  # the token below makes the old deadline inert anyway
                    logger.warning("call spend timer not cancelled (%s)", type(exc).__name__)
        self._deadline_token += 1
        token = self._deadline_token
        handle = (self._schedule_fn or _call_later)(
            delay, lambda: self._check_watchdog(serial, token)
        )
        if handle is not None:
            self._timers.append(handle)
        self._armed[serial] = (armed_at, token, handle)

    def _check_watchdog(self, serial: int, token: int) -> None:
        # The generation is still unmetered after its deadline: its cost is unobserved.
        if self._deaf():
            return
        armed = self._armed.get(serial)
        if armed is None or armed[1] != token:  # retired, or replaced by a later deadline
            return
        if any(item[0] == serial for item in self._unmetered):
            self.stop("usage-missing")

    def observe(self, metrics: Any) -> None:
        """Cost one Gemini usage event, log it and run the stop checks in order.

        Only a realtime-model metric counts: STT, TTS, VAD and turn-detection metrics arrive on
        the same session event and are not usage of the Gemini generation.
        """
        if self._deaf():
            return
        if getattr(metrics, "type", None) != REALTIME_METRICS_TYPE:
            return
        usd, split = event_usd(metrics)
        self._cum += usd
        self._events += 1
        self._seq += 1
        retired: tuple[int, float] | None = None
        request = getattr(metrics, "request_id", None)
        if isinstance(request, str) and request:
            previous = self._seen_requests.get(request)
            self._seen_requests[request] = self._seq
            if previous is None:
                self._generations += 1
                retired = self._match_generation()
            elif self._unmetered and self._unmetered[0][1] < previous:
                # The plugin stamps every usage message with the *current* generation's id
                # (realtime_api.py:1806-1840), so a late message for an older turn repeats the
                # newer turn's id. A repeat that finds a serial armed before the last event with
                # that id is then the usage of that serial, not a duplicate.
                retired = self._match_generation()
        else:
            self._generations += 1
            retired = self._match_generation()
        self._max_prompt = max(self._max_prompt, split["prompt"])
        s = self._settings
        logger.info(
            "call usage turn: room=%s n=%d gen=%d serial=%s age_s=%s prompt=%d in_audio=%d "
            "in_text=%d in_cached=%d "
            "in_other=%d out_audio=%d out_text=%d out_reasoning=%d out_other=%d "
            "event_usd=%.6f cum_usd=%.6f ceiling_usd=%g",
            self._room,
            self._events,
            self._generations,
            retired[0] if retired else "none",
            f"{retired[1]:.1f}" if retired else "none",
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
        elif self._over_ceiling():
            self.stop("spend-ceiling")
        elif self._generations >= s.max_model_turns:
            self.stop("max-turns")

    def _cut_reserve(self) -> float:
        """max(2, outstanding + 1) worst-case turns: the unmetered work plus the next turn."""
        turns = max(2, len(self._unmetered) + 1)
        return turns * self.reserve_usd / 2

    def _over_ceiling(self) -> bool:
        """The ceiling rule: the cost so far and the reserve for the work ahead reach it."""
        return self._cum + self._cut_reserve() >= self._settings.ceiling_usd

    def _stop_after_charge(self) -> None:
        """After a worst-case charge (S1-4c F1, review round 4): end the call at once when another
        AI session is open and the ceiling rule holds. With none open there is nothing to stop;
        no new session may start (:meth:`refuses_new_session`). While staff have the call the stop
        is held back at once, open or not: every live session is silenced (round 6)."""
        if not self._over_ceiling():
            return
        if self._staff_has_call():
            self.stop("spend-ceiling")
            return
        if not self._open:
            return
        if self._charge_stops is None or self._charge_stops():
            self.stop("spend-ceiling")

    def refuses_new_session(self) -> bool:
        """Read before a new model session of the call starts: True when a stop is remembered from
        the staff's part or the ceiling rule holds, and the call is then ended."""
        if not self._stopped:
            reason = self._held_back or ("spend-ceiling" if self._over_ceiling() else None)
            if reason is not None:
                self.stop(reason)
        return self._stopped

    def _match_generation(self) -> tuple[int, float] | None:
        """A new response id (or an id-less event) is the usage of the oldest open generation.

        Returns the retired serial and its age in seconds, or None when none was open.
        """
        if self._unmetered:
            serial = self._unmetered.popleft()[0]
            self._owner.pop(serial, None)
            armed = self._armed.pop(serial, None)
            if armed is not None:
                cancel = getattr(armed[2], "cancel", None)
                if callable(cancel):
                    try:
                        cancel()
                    except Exception as exc:  # a retired serial's deadline is inert anyway
                        logger.warning("call spend timer not cancelled (%s)", type(exc).__name__)
                return serial, max(self._clock() - armed[0], 0.0)
            return serial, 0.0
        # Usage with no generation open: a turn the activity never announced (drain or
        # handoff, agent_activity.py:2461). Counted so the canary shows it.
        self._unarmed_usage += 1
        return None

    def stop(self, reason: str) -> None:
        """End the call once. The session stops generating audio first (best effort).

        The one place that holds a stop back (S1-4c F1, round 5): while staff have the call only
        the duration limit ends it. Any other stop silences the AI sessions at once and is
        remembered; :meth:`refuses_new_session` ends the call when it would go back to an AI."""
        if self._closed:  # after close() no stop line may follow the final line
            return
        if reason == "max-duration":
            self._duration_over = True  # also read by a stop already queued (stop_applies)
        if self._stopped:
            return
        if reason not in self._logged:
            self._logged.add(reason)
            logger.warning(
                "call spend stop: room=%s reason=%s cum_usd=%.6f", self._room, reason, self._cum
            )
        if not self._duration_over and self._staff_has_call():
            self._hold_back(reason)
            return
        self._stopped = True
        self._reason = reason
        if self._session is not None:
            self._quiet(self._session, output=False)
        try:
            self._end_call(reason)
        except Exception as exc:
            logger.error("call spend end not signalled (%s)", type(exc).__name__)

    def stop_applies(self) -> bool:
        """The ``when`` of the queued ``spend.stop``, read under the supervisor's lock. False when
        staff have the call by now: the stop is then held back, not lost."""
        if self._duration_over or not self._staff_has_call():
            return True
        self._stopped = False
        self._hold_back(self._reason or "spend-ceiling")
        return False

    def _staff_has_call(self) -> bool:
        return self._staff_call is not None and self._staff_call()

    def _deaf(self) -> bool:
        """Whether model events are dropped: after the final line, or after a stop that ends the
        call. While staff have the call they are still counted."""
        return self._closed or (self._stopped and not self._staff_has_call())

    def _hold_back(self, reason: str) -> None:
        """Remember a stop and stop the model now: every session not yet closed is interrupted and
        its input and output go off."""
        self._held_back = self._held_back or reason
        self._silence_live()

    def _silence_live(self) -> None:
        for session in self._live:
            self._quiet(session, output=True)

    def _quiet(self, session: Any, *, output: bool) -> None:
        """Best effort: interrupt the session and switch its input (and output) off."""
        # Forced: an uninterruptible line does not keep the model talking (S1-4c F1, review P3).
        try:
            session.interrupt(force=True)
        except Exception as exc:  # best effort: the call goes on to its end either way
            logger.warning(
                "call spend interrupt not sent: room=%s (%s)", self._room, type(exc).__name__
            )
        # The caller's input is off: no new turn opens while the lock is busy with the close.
        # P-330 (b): the two switches are separate, so one failing does not skip the other.
        try:
            session.input.set_audio_enabled(False)
        except Exception as exc:
            logger.warning(
                "call spend input not switched off: room=%s (%s)", self._room, type(exc).__name__
            )
        if output:
            try:
                session.output.set_audio_enabled(False)
            except Exception as exc:
                logger.warning(
                    "call spend output not switched off: room=%s (%s)",
                    self._room,
                    type(exc).__name__,
                )

    def session_closed(self, session: Any) -> None:
        """A model session closed: its open generations can no longer report usage.

        A logical call outlives its model sessions (S1-4b: the AI session closes when staff are
        admitted, and a recovery session may follow). A generation still open at that moment
        would otherwise reach its deadline and stop the call (usage-missing) during the staff
        part of it. Charge each one at the full-window worst case, as close() does, retire its
        deadline and let the call go on; the max-duration timer keeps running. Only generations
        that session started are retired: a discarded late recovery closing leaves the live
        session's generations on their deadlines (P-55). The closed session also stops being the
        one the guard interrupts and binds: that falls back to the newest session still open.
        """
        if self._closed:
            return
        self._retire(session)  # first: a stop held back by its charge silences it too
        self._live = [item for item in self._live if item is not session]

    def _retire(self, session: Any) -> None:
        """Charge and retire the generations of a session that can report no more."""
        self._open = [item for item in self._open if item is not session]
        if session is self._session:
            self._session = self._open[-1] if self._open else None
        mine = [item for item in self._unmetered if self._owner.get(item[0]) is session]
        if not mine:
            return
        window = self._settings.model_context_tokens or self._settings.context_cap_tokens
        worst = turn_usd(window, self._settings.max_output_tokens)
        outstanding = len(mine)
        for item in mine:
            self._unmetered.remove(item)
            serial = item[0]
            self._owner.pop(serial, None)
            armed = self._armed.pop(serial, None)
            cancel = getattr(armed[2], "cancel", None) if armed is not None else None
            if callable(cancel):
                try:
                    cancel()
                except Exception as exc:  # a retired serial's deadline is inert anyway
                    logger.warning("call spend timer not cancelled (%s)", type(exc).__name__)
        self._cum += outstanding * worst
        self._charged_unmetered += outstanding
        logger.warning(
            "call spend unmetered at session close: room=%s unmetered_generations=%d "
            "charged_usd=%.6f cum_usd=%.6f",
            self._room,
            outstanding,
            outstanding * worst,
            self._cum,
        )
        self._stop_after_charge()

    def charge_unfinished(self, session: Any) -> None:
        """A model session that did not close within the close limit (S1-4c F1, P-309). Its usage
        is not known, so it is charged at the guard's worst case: one reserve (two worst-case turns
        at the context cap), once per session. Its open generations are charged and retired here
        too (session_closed), so a close that finishes late charges nothing a second time; its
        usage snapshot is added once when that close finishes, as for any session."""
        if self._closed or session is None or any(item is session for item in self._unfinished):
            return
        self._unfinished.append(session)
        self._cum += self.reserve_usd
        logger.warning(
            "call spend unfinished session: room=%s charged_usd=%.6f cum_usd=%.6f",
            self._room,
            self.reserve_usd,
            self._cum,
        )
        self._retire(session)  # it stays live: its close has not finished
        self._stop_after_charge()

    def close(self) -> None:
        """Freeze the guard at the end of the call; idempotent, never raises.

        Cancels the max-duration and watchdog timers, makes later events and timers inert (no
        stop line can follow the final usage line) and charges every generation still without
        usage at the worst-case turn of the full model window, so the final line carries it.
        """
        if self._closed:
            return
        self._closed = True
        for handle in self._timers:
            cancel = getattr(handle, "cancel", None)
            if callable(cancel):
                try:
                    cancel()
                except Exception as exc:  # a timer that cannot be cancelled is inert anyway
                    logger.warning("call spend timer not cancelled (%s)", type(exc).__name__)
        self._timers.clear()
        outstanding = len(self._unmetered)
        if outstanding:
            window = self._settings.model_context_tokens or self._settings.context_cap_tokens
            worst = turn_usd(window, self._settings.max_output_tokens)
            self._cum += outstanding * worst
            self._charged_unmetered += outstanding
            self._unmetered.clear()
            logger.warning(
                "call spend unmetered at close: room=%s unmetered_generations=%d "
                "charged_usd=%.6f cum_usd=%.6f",
                self._room,
                outstanding,
                outstanding * worst,
                self._cum,
            )

    def summary(self) -> dict[str, float | int]:
        """The guard's totals for the final usage line."""
        return {
            "cum_usd": round(self._cum, 6),
            "events": self._events,
            "generations": self._generations,
            "max_prompt": self._max_prompt,
            "unmetered_generations": len(self._unmetered) + self._charged_unmetered,
            "unarmed_usage": self._unarmed_usage,
        }
