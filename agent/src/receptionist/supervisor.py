"""The call supervisor (B-prime): a resident job-level driver for one receptionist call.

The job stays in the room for the whole call. The AI model is one ``AgentSession`` that the
supervisor opens and closes; between sessions the job holds the room, the guest's identity and
the state machine (:mod:`receptionist.call_state`). Every input (a participant join or leave, a
capability request, a floor verification, a timer) is processed one at a time under a lock: the
state machine steps, then the transition's effects run in their listed order.

The supervisor never reads a secret and never logs a value: audit and log lines name events and
exception classes only. Room metadata is written only by the worker, only when the epoch changes,
latest value wins, and the epoch never goes down.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine
from contextvars import ContextVar
from dataclasses import replace
from typing import Any, Protocol

from receptionist import call_contract as cc
from receptionist import hold_capability as hc
from receptionist.call_state import (
    CallStateMachine,
    CallStateSettings,
    Event,
    Refused,
    Transition,
)
from receptionist.floor import FloorController, FloorError, FloorPorts, Reconnected
from receptionist.hold_capability import CapabilityAdmission, CapabilityRefused, Claims, LiveBinding
from receptionist.secrets import Secret

logger = logging.getLogger(__name__)

# Finalization write retries: the first pause, doubling up to the cap (call-state.md section 4).
FINALIZE_RETRY_FIRST_MS = 1_000
FINALIZE_RETRY_MAX_MS = 30_000
CLOCK_MAX_MS = 3_600_000
# A room-metadata write that failed or timed out is sent again: the transfer waits for it (B4).
METADATA_TRIES = 3
METADATA_RETRY_PAUSE_S = 0.5
# P-354: the pause before the next recovery try after a failed one, outside the lock. A fault that
# answers at once would otherwise use up every try in milliseconds and end the call.
RECOVERY_RETRY_PAUSE_MS = 2_000
# B1: the pause before somebody not shown to be silent is asked about again for an owed release.
RELEASE_RETRY_PAUSE_S = 1.0
# The one row that accepts a recovery.ready and keeps its session (call-state.md, T62).
ADOPT_ROW = "T62"
# P-309 (S1-4c F1): the time limit of one AI session close, measured from the close's start. The
# pinned livekit-agents 1.8.12 close (agent_session.py _teardown_activity) first drains the
# activity: a speech that does not stop on interruption is cancelled by the SDK after
# INTERRUPTION_TIMEOUT (speech_handle.py, 5.0 s). Only then does it wait for the last user
# transcript (session_close_transcript_timeout, 2.0 s, not overridden here), and it closes the
# realtime model (a network round trip, not measured: no live call ran for this change).
#
# S1-4c F1 review round 2 (P4): the close runs under the supervisor's lock, so a guest hang-up, a
# transfer and the timers wait for it. The state machine waits at most AI_SILENCE_AFTER_MS (3 s,
# which covers the 2 s transcript wait; the output stays on until then, so a line the AI is still
# saying is heard; the C14 goodbye is never spoken, L-66); past that
# the input and output are silenced and the state machine goes on while the close runs in its
# tracked task. Only a close still open after AI_CLOSE_LIMIT_MS (8 s in total) counts as missing.
# Not a live measurement.
AI_SILENCE_AFTER_MS = 3_000
AI_CLOSE_LIMIT_MS = 8_000
# P-363: the longest the worker's connection may be away before the call ends (T07, C17).
ROOM_AWAY_LIMIT_MS = 60_000
# The longest the shutdown waits for the step ahead of a noted room loss.
ROOM_LOST_WAIT_S = 5.0
# P-364: the pause before a failed removal of an unwanted person is asked for again.
REMOVE_AGAIN_S = 1.0
# The staff's part of a call: no stop of an AI session ends it (S1-4c F1, rounds 4 and 5).
STAFF_CALL_STATES = (cc.STATE_TRANSFERRED, "staff_hold")
# The recovery start this task is, so the session starter can ask whether it is still wanted.
_START_SEQ: ContextVar[int] = ContextVar("acc_recovery_start_seq")


class StartRefused(Exception):
    """The session starter found, right before the SDK start, that it is no longer wanted."""


# The states in which the table has the AI live: only there a release of the handoff runtime counts.
RELEASE_STATES = (cc.STATE_AI_ACTIVE, cc.STATE_ESCALATION_REQUESTED)
# The states in which only the table's rows release (T31, T61): the runtime's release waits for the
# AI to be live. In all others the staff have the call or it has ended, and the release is void.
TABLE_HOLD_STATES = cc.RECOVERY_STATES | {cc.STATE_INITIAL_HOLD, cc.STATE_STAFF_ADMITTING}
# The admitted states: leaving them (or ending) revokes every capability of the call (HC section 5).
STATE_STAFF_HOLD = "staff_hold"
ADMITTED_STATES = (cc.STATE_TRANSFERRED, STATE_STAFF_HOLD)
# How a consume-time refusal is answered: the table row that decides it (HC section 4, checks 0-5).
CONSUME_CLAIMS: dict[str, str] = {
    "expired": "expired",
    "binding_mismatch": "stale",
    "revoked": "stale",
    "epoch_stale": "current",
    "call_ended": "current",
}
# An arrival refusal and its constant reply (HC section 4, checks 1-5; the body is code only).
ARRIVAL_REPLY: dict[str, tuple[int, str]] = {
    "malformed": (401, "invalid_capability"),
    "bad_signature": (401, "invalid_capability"),
    "wrong_audience": (401, "invalid_capability"),
    "not_yet_valid": (401, "invalid_capability"),
    "expired": (401, "invalid_capability"),
    "ttl_too_long": (401, "invalid_capability"),
    "binding_mismatch": (403, "capability_mismatch"),
    "revoked": (403, "capability_mismatch"),
    "replayed": (409, "capability_replayed"),
    "call_ended": (409, "call_ended"),
}
UNAVAILABLE: tuple[int, str] = (503, "unavailable")


class StepClaim:
    """The one atomic claim of a staff action (hold-capability.md section 7, "Timeout"). The route
    creates it with an absolute monotonic deadline. The step takes it "started" under the call's
    lock, directly before the consume and the state step. The route takes it "abandoned" when its
    wait ends. The first one wins: a step that finds "abandoned", or the deadline past, applies
    nothing; the route's 503 then means "not applied". The answer is set once, at the commit (or
    with the refusal or failure that ends the step), and is read by the route on its own loop.
    Thread-safe: the route and the call run on different event loops."""

    def __init__(self, deadline: float = float("inf")) -> None:
        self._guard = threading.Lock()
        self._state = "open"
        self._deadline = deadline
        self.answer: concurrent.futures.Future[tuple[int, str | None]] = concurrent.futures.Future()

    def start(self) -> bool:
        """The step's claim: True only when the route has not abandoned it and the deadline is not
        past. A claim the deadline has passed is abandoned here (nothing is applied)."""
        with self._guard:
            if self._state != "open":
                return False
            if time.monotonic() >= self._deadline:
                self._state = "abandoned"
                return False
            self._state = "started"
            return True

    def abandon(self) -> bool:
        """The route's claim: True only when the step has not started (the wait ended first)."""
        with self._guard:
            if self._state != "open":
                return False
            self._state = "abandoned"
            return True

    @property
    def started(self) -> bool:
        with self._guard:
            return self._state == "started"

    def outcome(self) -> tuple[int, str | None]:
        """The settled answer, or UNAVAILABLE when nothing was settled."""
        if self.answer.done() and not self.answer.cancelled():
            return self.answer.result()
        return UNAVAILABLE

    def settle(self, reply: tuple[int, str | None]) -> None:
        """The answer, set once: the first settle wins, and a settle after a cancelled route is a
        no-op."""
        try:
            if not self.answer.done():
                self.answer.set_result(reply)
        except concurrent.futures.InvalidStateError:
            pass


class AISession(Protocol):
    async def aclose(self) -> None: ...

    def silence(self) -> None:
        """Input and output of this session off (no audio in or out). Called at the silence
        window (S1-4c F1, P4), before the state machine goes on. May raise: nothing is then proven
        silent."""
        ...


class SupervisorPorts(Protocol):
    """Everything the supervisor does to the outside world. The worker's adapter implements it;
    tests implement it with fakes. Names here are the only room calls the supervisor makes."""

    @property
    def floor(self) -> FloorPorts: ...

    def now_ms(self) -> int: ...

    def audit(self, name: str) -> None: ...

    async def start_ai_session(self) -> AISession: ...

    async def unpublish_ai_audio(self) -> None: ...

    async def revoke_pending_grants(self) -> None: ...

    async def remove_participant(self, identity: str, revoke_token_ts_ms: int) -> None: ...

    async def delete_room(self) -> None: ...

    async def write_metadata(self, payload: bytes) -> None: ...

    async def effect(self, name: str) -> None: ...

    async def sleep_ms(self, ms: int) -> None: ...


def disconnect_reason(livekit_name: str) -> str:
    """The state machine's reason for a LiveKit disconnect reason name."""
    return cc.DISCONNECT_REASONS.get(livekit_name, cc.REASON_TRANSIENT)


class CallSupervisor:
    def __init__(
        self,
        ports: SupervisorPorts,
        *,
        call_key: str,
        guest_identity: str,
        settings: CallStateSettings | None = None,
        on_transition: Callable[[Event, Transition], None] | None = None,
        before_finalize: Callable[[int], Awaitable[None]] | None = None,
        on_close_timeout: Callable[[AISession], None] | None = None,
        on_close_open: Callable[[AISession], None] | None = None,
        on_close_failed: Callable[[AISession], None] | None = None,
        stopping: Callable[[], bool] | None = None,
        spend_blocked: Callable[[], bool] | None = None,
        close_limit_ms: int = AI_CLOSE_LIMIT_MS,
        silence_after_ms: int | None = None,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._ports = ports
        # Capabilities are checked against wall-clock seconds (their iat and exp); the revocation
        # instant is recorded in the same clock. One jti store per call (HC section 4, check 5).
        self._wall = wall_clock
        self._revoked_at: int | None = None
        self._jti = hc.MemoryJtiStore(clock=wall_clock)
        # S1-4c PR B: settles the in-flight reset and unanswered mark before end_session (bounded).
        self._before_finalize = before_finalize
        # S1-4c F1 (P-309): the worker charges a session that did not close in time (worst case).
        self._on_close_timeout = on_close_timeout
        # S1-4c F1, review round 3 (B5): a close still open at the silence window is announced.
        self._on_close_open = on_close_open
        # S1-4c F1, review round 4: a close that raised (its usage is missing for good).
        self._on_close_failed = on_close_failed
        # True once the call is stopping (the end trigger), and True when the spend ceiling
        # allows no new session (the guard then ends the call): no recovery session starts.
        self._stopping = stopping
        self._spend_blocked = spend_blocked
        self._close_limit_ms = close_limit_ms
        # Never after the limit: a silence window longer than the limit is the limit.
        silence_after = AI_SILENCE_AFTER_MS if silence_after_ms is None else silence_after_ms
        self._silence_after_ms = min(silence_after, close_limit_ms)
        # Sessions already recorded as missing (a close is counted once).
        self._missing: set[int] = set()
        # Closes that went past the limit and are still running (tracked; see _close_bounded).
        self._closing: set[asyncio.Task[None]] = set()
        # Sessions that could not be silenced and are not known to be gone: no second AI session
        # may start while there is one (the same rule as a failed hold release, #190). And those
        # that were silenced, which stay silent whatever their close does.
        self._blocked: dict[int, AISession] = {}
        self._silent: dict[int, AISession] = {}
        self._call_key = call_key
        self._guest_identity = guest_identity
        self._on_transition = on_transition
        self._closed = False
        # The staff identity handoff.validate returned, with the escalation number it is for.
        self._admitted: tuple[int, str] | None = None
        self._hold_since: int | None = None
        self._machine = CallStateMachine(settings)
        self._floor = FloorController(ports.floor, self._identity_for, self.may_publish)
        self._lock = asyncio.Lock()
        self._ai: AISession | None = None
        # S1-4c F2: started sessions the machine has not accepted yet. Each leaves this table
        # exactly once: adopted, or closed by the one that took it out. And those the SDK closed
        # while they waited, which are never adopted.
        self._pending: dict[int, AISession] = {}
        self._pending_lost: set[int] = set()
        self._recovery_seq = 0
        # A microphone grant that failed: the staff leave the call after the step that asked.
        self._grant_failed = False
        # ... and whether it failed before it was sent (somebody else not shown silent).
        self._grant_unsent = False
        # A microphone grant sent and not confirmed: no handoff completes meanwhile.
        self._grant_open = False
        # A step that asked for a grant is still running: it is not settled until the step ends.
        self._granting = False
        # The newest joined connection of each identity (a replaced one may leave after it).
        self._latest_sid: dict[str, str] = {}
        # The connection each staff join notice was about, by (identity, sid).
        self._joined_on: dict[tuple[str | None, str | None], int] = {}
        self._grant_confirmed: Callable[[], None] | None = None
        self._grant_withdraw: Callable[[], None] | None = None
        self._grant_committed: Callable[[], bool] = lambda: False
        # Staff whose failed grant was never undone for certain (neither the revoke nor the
        # removal got its answer): no AI audio until each is shown to be silent.
        self._unshown: set[str] = set()
        # The person whose failed grant was answered: the row that follows does not remove again.
        self._answered_out: str | None = None
        # Staff whose microphone was granted, or may have been, and not taken back for certain:
        # for them a mute is no silence.
        self._granted: set[str] = set()
        # The handoff runtime's release that waits for the gate, and the one task that pays it.
        self._owed_release: Callable[[], None] | None = None
        self._owed_wanted: Callable[[], bool] = lambda: True
        # Identities whose failed grant was never undone for certain: it may still take effect.
        self._doubtful: set[str] = set()
        self._ejecting: dict[str, asyncio.Task[None]] = {}
        self._admissions: dict[str, int] = {}  # A01s per identity (see admission_mark)
        self._releaser: asyncio.Task[Any] | None = None
        # The latest hold release (T31, T61) and the one whose recovery.ready is still owed.
        self._release_seq = 0
        self._release_token: int | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        # The pauses before a next recovery try that are running now.
        self._pauses: set[asyncio.Task[Any]] = set()
        # The hard end of the loss of the worker's connection that is running now, if any.
        self._away: set[asyncio.Task[Any]] = set()
        # The room was lost before the call ended or shut down: noted at once.
        self._lost = False
        self._timer: asyncio.TimerHandle | None = None
        # The escalation count at which the worker refused admissions (recovery or return to AI).
        self._admissions_closed_at: int | None = None
        self._meta_latest: tuple[int, bytes] | None = None
        self._meta_written = 0
        # Set, then replaced, each time a metadata write confirms an epoch (see metadata_written).
        self._meta_moved = asyncio.Event()
        self._meta_task: asyncio.Task[None] | None = None
        self._finalizer: asyncio.Task[None] | None = None
        self._keepalive: asyncio.Task[None] | None = None
        self._done = asyncio.Event()

    # -- read-only views -----------------------------------------------------------------------

    @property
    def machine(self) -> CallStateMachine:
        return self._machine

    @property
    def ai_session(self) -> AISession | None:
        return self._ai

    @property
    def done(self) -> asyncio.Event:
        """Set when the call has ended (the end flush has run). The entrypoint awaits it."""
        return self._done

    @property
    def guest_identity(self) -> str:
        return self._guest_identity

    def admitting(self) -> bool:
        """Whether a human may still be admitted. False once recovery or an end has begun; the
        handoff runtime ANDs this into its own admission check."""
        if self._machine.ended:
            return False
        # Closed for one escalation only: a recovery closes admissions at the current count, and
        # the next escalation (which raises the count) reopens them (V09).
        return self._admissions_closed_at != self._machine.ctx.escalations

    def escalation_allowed(self) -> bool:
        ctx = self._machine.ctx
        return (
            not self._machine.ended
            and ctx.state == cc.STATE_AI_ACTIVE
            and ctx.escalations < self._machine.settings.max_escalations
        )

    @property
    def _unsilenced(self) -> int:
        return len(self._blocked)

    def start_current(self) -> bool:
        """Whether this task's recovery start is still the newest one of a live call in a
        recovery state that is not stopping."""
        seq = _START_SEQ.get(self._recovery_seq)
        return (
            seq == self._recovery_seq
            and not self._closed
            and not self._machine.ended
            and self._machine.state in cc.RECOVERY_STATES
            and not (self._stopping is not None and self._stopping())
        )

    def start_allowed(self) -> bool:
        """The one gate of a recovery start, read right before it with no await after it. When
        only the spend ceiling forbids it, the guard ends the call here."""
        return (
            self.start_current()
            and not self._blocked
            and not (self._spend_blocked is not None and self._spend_blocked())
        )

    def block_session(self, session: AISession) -> None:
        """A start that raised and could not be silenced: no second AI session while it may
        still speak (the rule of a raised close)."""
        self._blocked[id(session)] = session

    def unblock_session(self, session: AISession) -> None:
        """That session is gone."""
        self._blocked.pop(id(session), None)

    def may_stop_for_charge(self) -> bool:
        """Whether a charge past the spend ceiling may end the call: not once it has ended."""
        return not self._closed and not self._machine.ended

    def staff_has_call(self) -> bool:
        """Whether staff have the call: no stop of an AI session ends it then (the spend guard)."""
        return self._machine.state in STAFF_CALL_STATES

    def _admitted_identity(self) -> str | None:
        """The staff identity the handoff returned for the current escalation, or None."""
        if self._admitted is None or self._admitted[0] != self._machine.ctx.escalations:
            return None
        return self._admitted[1]

    def takes_part(self, identity: str) -> bool:
        """The guest, the staff of the call and the admitted one: nobody else's wait holds
        anything up (P-363)."""
        staff = (self._machine.ctx.staff.identity, self._admitted_identity())
        return identity == self._guest_identity or identity in staff

    def _identity_for(self, role: str) -> str | None:
        if role == cc.ROLE_GUEST:
            return self._guest_identity
        if role == cc.ROLE_STAFF:
            return self._machine.ctx.staff.identity
        return None

    def may_complete(self) -> bool:
        """Whether the handoff may be completed: the staff have the floor and the server has
        confirmed their microphone grant. Live audio is no proof of it."""
        return self._machine.ctx.floor == cc.FLOOR_STAFF and not self._grant_open

    def watch_grants(
        self,
        *,
        confirmed: Callable[[], None],
        failed: Callable[[], None],
        committed: Callable[[], bool] | None = None,
    ) -> None:
        """The handoff runtime's hooks: a grant was confirmed (a completion that waited for it
        may run), an admission's grant failed (the admission is withdrawn), and whether the
        server has committed the handoff of that admission all the same. All are called under
        the call's lock and must not wait."""
        self._grant_confirmed, self._grant_withdraw = confirmed, failed
        if committed is not None:
            self._grant_committed = committed

    def _call_hook(self, hook: Callable[[], None] | None) -> None:
        if hook is None:
            return
        try:
            hook()
        except Exception as exc:
            logger.warning("handoff hook failed (%s)", type(exc).__name__)

    # -- inputs --------------------------------------------------------------------------------

    def _event(self, name: str, **fields: Any) -> Event:
        return Event(name=name, at_ms=self._ports.now_ms(), **fields)

    def event(self, name: str, **fields: Any) -> Event:
        """A public event stamped with the call clock (the worker's lifecycle and line callers)."""
        return self._event(name, **fields)

    async def submit(
        self,
        event: Event | None = None,
        *,
        when: Callable[[], bool] | None = None,
        recheck: bool = False,
        adopt: Callable[[], None] | None = None,
    ) -> Transition | Refused | None:
        """Process one input (``None`` only advances the clock to now). Safe to call from any
        task; the lock keeps one transition at a time. ``when`` is read inside the lock: when it
        is false the input is dropped (nothing changes). An input keeps the time it arrived with:
        the clamp to the machine's own now is made in :meth:`_dispatch`, for every input. A timer
        pass is an input too: its time is read here, before the lock, so a pass queued behind a
        slow step never runs a timer that an input waiting behind it was in time for. With
        ``recheck`` the same ``when`` is read once more after the due timers have run and before
        the input is dispatched (S1-4c F2, P-327); it must have no side effects. ``adopt`` makes a
        pending session the call's AI when the input is accepted as ``recovery.ready`` (row T62),
        before the transition's effects run."""
        arrived = self._ports.now_ms() if event is None else event.at_ms
        async with self._lock:
            if self._closed:  # shut down: no input changes the call or starts anything
                return None
            if when is not None and not when():
                return None
            await self._advance_timers(arrived)
            if self._closed:  # shut down during a timer's effect: the input is not applied
                return None
            if recheck and when is not None and not when():
                self._rearm()
                return None
            result: Transition | Refused | None = None
            if event is not None:
                result = await self._dispatch(event, adopt=adopt)
            self._rearm()
            return result

    def _spawn(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # -- timers --------------------------------------------------------------------------------

    def arm_timers(self) -> None:
        """Arm the next timer before any input: the connect timeout must fire when nobody ever
        joins. The entrypoint calls it once; every input re-arms from then on."""
        self._rearm()

    def _rearm(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._closed:  # no timer is armed after the shutdown
            return
        nxt = self._machine.next_deadline()
        if nxt is None:
            return
        at, _name = nxt
        loop = asyncio.get_running_loop()
        delay = max(0, at - self._ports.now_ms()) / 1000
        self._timer = loop.call_at(loop.time() + delay, self._on_timer_handle)

    def _on_timer_handle(self) -> None:
        self._timer = None
        self._spawn(self.submit(None))

    async def _advance_timers(self, now: int) -> None:
        while not self._closed:  # a shutdown during one timer's effects runs no further timer
            nxt = self._machine.next_deadline()
            if nxt is None or nxt[0] > now:
                return
            at, name = nxt
            # A silence-check timer carries the stamp of the check it belongs to (row G11).
            check = self._machine.ctx.verify_seq if name == cc.TIMER_FLOOR_VERIFY else None
            event = Event(f"{cc.TIMER_EVENT_PREFIX}{name}", at_ms=at, check=check)
            result = await self._dispatch(event)
            if isinstance(result, Refused) and self._machine.ctx.timers.get(name) == at:
                # Not possible for a timer the machine armed. Left armed it would be retried for
                # ever, under the lock: drop it, loudly, and run the rest.
                logger.error("timer refused and dropped (%s: %s)", name, result.reason)
                self._ports.audit("timer.dropped")
                self._machine.drop_timer(name)

    # -- transitions ---------------------------------------------------------------------------

    async def _dispatch(
        self,
        event: Event,
        on_commit: Callable[[tuple[int, str | None]], None] | None = None,
        adopt: Callable[[], None] | None = None,
    ) -> Transition | Refused:
        try:
            return await self._apply(event, on_commit, adopt)
        finally:  # however the step ended: a grant of it is settled
            self._granting = False
            if self._machine.ended or self._machine.state not in cc.RECOVERY_STATES:
                self._cancel_pauses()
            if self._machine.ended:
                self.room_away(False)

    def _cancel_pauses(self) -> None:
        for pause in self._pauses:
            pause.cancel()

    async def _pause_before_retry(self) -> None:
        """Called outside the lock, before a failed try is reported. Ended by the call's end, a
        newer start (also the one of ``recovery_start``) and :meth:`aclose`. None after the last
        try: nothing is left to wait for."""
        attempts = self._machine.settings.recovery_start_attempts
        if self._blocked or self._machine.ctx.recovery_attempt >= attempts:
            return  # a session that could not be silenced fails at once (L-67)
        pause = self._spawn(self._ports.sleep_ms(RECOVERY_RETRY_PAUSE_MS))
        self._pauses.add(pause)
        try:
            await asyncio.wait({pause})  # a cancelled pause does not raise here
        finally:
            pause.cancel()
            self._pauses.discard(pause)

    async def _apply(
        self,
        event: Event,
        on_commit: Callable[[tuple[int, str | None]], None] | None,
        adopt: Callable[[], None] | None,
    ) -> Transition | Refused:
        before = self._machine.state
        at_ms = event.at_ms
        if not event.name.startswith(cc.TIMER_EVENT_PREFIX):
            # The one clamp for every input (round 4): an input that waited keeps its arrival time,
            # but never an earlier time than the machine's own now. Timers keep their deadline.
            at_ms = max(at_ms, self._machine.ctx.now)
        # When this step takes effect: read once, under the lock. The row's new timers and the
        # published durations count from it (round 5).
        effect_ms = max(self._ports.now_ms(), at_ms)
        event = replace(event, at_ms=at_ms, effect_ms=effect_ms)
        result = self._machine.step(event)
        if adopt is not None and isinstance(result, Transition) and result.row_id == ADOPT_ROW:
            adopt()  # no await between the accepted ready and the adoption
        if isinstance(result, Refused) and result.reason == "time_backwards":
            # Not possible for an input of the supervisor after the clamp: loud, never silent.
            logger.warning("input refused as time_backwards (%s)", event.name)
            self._ports.audit("event.time_backwards")
        if on_commit is not None:  # the commit: the answer is handed over before any effect runs
            on_commit(_reply_of(result))
        if isinstance(result, Refused):
            self._ports.audit("event.refused")
            return result
        # Hold and resume keep the same admission: only leaving the admitted states, or the end,
        # revokes (hold-capability.md section 5). It is recorded before the transition's effects.
        left = before in ADMITTED_STATES and self._machine.state not in ADMITTED_STATES
        if left or self._machine.ended:
            self._revoke()
        for name in result.audit:
            self._ports.audit(name)
        self._track_hold(effect_ms)
        self._notify_transition(event, result)
        effects = result.effects
        # call-state.md section 4: the final metadata is written before the effects settle the
        # ledger and end the session, so an ended call's record is never behind its end.
        final = result.epoch_changed and self._machine.ended
        if final:
            self._publish(result, effect_ms)
        if cc.EFFECT_AWAIT_FINALIZATION in effects:
            # The finalization task runs the Frappe writes listed before the barrier and the
            # effects after it (the end session last), outside this serial queue, retrying each
            # until it is confirmed or the finalize window closes (call-state.md section 4). Nothing
            # after the barrier runs here.
            cut = effects.index(cc.EFFECT_AWAIT_FINALIZATION)
            for effect in effects[:cut]:
                if not effect.startswith("frappe."):
                    await self._run_guarded(effect)
            deferred = tuple(effect for effect in effects[:cut] if effect.startswith("frappe."))
            self._start_finalization(deferred + effects[cut + 1 :])
        else:
            for effect in effects:
                await self._run_guarded(effect)
        if result.epoch_changed and not final:
            self._publish(result, effect_ms)
        if self._grant_failed:
            self._grant_failed = False
            await self._drop_ungranted_staff()
        return result

    async def _drop_ungranted_staff(self) -> None:
        """The microphone grant failed. A request that was cut off may still have worked, so the
        microphone is revoked and the person removed. During an admission it is a failed admission
        (T45: back to the hold) and nothing was committed. After the handoff committed the guest
        goes back to the AI at once (T54): we locked the person out ourselves, so no grace could
        bring them back. The committed completion stays (the call log and its summary); the
        ticket's ``ai_handoff_status`` is cleared by T54's reset, as for every staff member who
        leaves. A grant given up for a
        changed connection does not come here: nothing is revoked and the ordinary rows apply.
        Runs under the lock, as the next step after the one that asked for the grant."""
        unsent, self._grant_unsent = self._grant_unsent, False
        identity = self._machine.ctx.staff.identity
        if identity is None or self._closed or self._machine.ended:
            return
        self._ports.audit("floor.grant_failed")
        sid = self._machine.ctx.staff.sid
        committed = self._machine.state in STAFF_CALL_STATES
        if not committed:
            self._call_hook(self._grant_withdraw)  # before any await: it completes nothing
            # Locked out: a rejoin with the old token, should the removal fail, is not admitted.
            self._admitted = None
        confirmed = False
        try:
            await self._floor.revoke(cc.ROLE_STAFF)
            confirmed = True
        except Exception as exc:
            logger.warning("staff microphone not revoked (%s)", type(exc).__name__)
            self._ports.audit("effect.failed")
        try:
            await self._ports.remove_participant(identity, self._ports.now_ms())
            confirmed = True
            self._doubtful.discard(identity)
        except Exception as exc:
            logger.warning("ungranted staff not removed (%s)", type(exc).__name__)
            self._ports.audit("effect.failed")
        # P-356: the server committed the handoff before the hold was back (before the grant
        # failed or during the tries). The record says transferred, so the table is told first
        # (T41) and the loss below is T54: the guest is with the AI, not in a hold nobody ends.
        running = not self._closed and not self._machine.ended
        if running and not committed and self._grant_committed():
            await self._dispatch(Event(cc.EVENT_ADMISSION_COMPLETED, at_ms=self._machine.ctx.now))
            committed = self._machine.state in STAFF_CALL_STATES
        # A person who was never granted anything has nothing to be shown silent about.
        if confirmed:
            self._shown_silent(identity)
        if not confirmed and (committed or not unsent):
            self._unshown.add(identity)
            self._doubtful.add(identity)
            self._keep_removing(identity)
        if self._closed or self._machine.ended:
            return
        # Stamped with the machine's own time, not the clock's: the tries took seconds, and a
        # later stamp would move the machine past a timer that fell due meanwhile, which is then
        # refused and dropped. It stays armed and runs right after this step.
        self._answered_out = identity if confirmed else None  # a second try would use up the
        try:  # silence window of the row that follows
            await self._dispatch(
                Event(
                    cc.EVENT_STAFF_DISCONNECTED,
                    at_ms=self._machine.ctx.now,
                    sid=sid,
                    reason=cc.REASON_CLIENT_INITIATED,
                    locked_out=True,
                )
            )
        finally:  # whatever happened: no later removal of them is skipped
            self._answered_out = None
        self._grant_open = False  # settled: the person is out, whatever the grant did

    async def _staff_shown_silent(self, but: str | None = None) -> bool:
        """Whether the AI may be heard again. Unknown is not silent: the room's list of tracks
        says nothing about a grant that may still take effect. A removal that is answered (not
        found counts) shows it; it is asked for again here. ``but`` is left alone."""
        shown = True
        marks = {identity: self.admission_mark(identity) for identity in self._unshown - {but}}
        for identity, mark in sorted(marks.items()):
            try:
                if mark == self.admission_mark(identity):  # not admitted since
                    await self._ports.remove_participant(identity, self._ports.now_ms())
            except Exception as exc:
                logger.warning("staff not shown silent (%s)", type(exc).__name__)
                self._ports.audit("floor.staff_unshown")
                shown = False
                continue
            if mark != self.admission_mark(identity):
                shown = False  # admitted meanwhile: an old removal says nothing about them
                continue
            self._removed(identity)
        return shown

    def not_shown_silent(self, identity: str) -> None:
        """The handoff runtime's removal of ``identity`` was never answered and they can still
        be heard: no AI audio (release or recovery start) until a removal is answered."""
        if not self._closed:
            self._unshown.add(identity)
            self._keep_removing(identity)

    def may_publish(self, identity: str) -> bool:
        """Whether the microphone of ``identity`` may be on: a mute can be undone at any moment."""
        return identity in self._granted

    def _shown_silent(self, identity: str | None) -> None:
        """A revoke or removal of ``identity`` was answered, or they have left the room."""
        if identity is not None:
            self._unshown.discard(identity)
            self._granted.discard(identity)
            self._stop_removing(identity)

    def _removed(self, identity: str) -> None:
        """A removal was answered: silent, and no doubt left about a late grant."""
        self._doubtful.discard(identity)
        self._shown_silent(identity)

    def admission_mark(self, identity: str) -> int:
        """Changes with every A01 of ``identity``. Taken before a removal that is awaited outside
        the lock: one that has changed since means the removal is about an older admission."""
        return self._admissions.get(identity, 0)

    def _keep_removing(self, identity: str) -> None:
        """Ask for the removal of ``identity`` until it is answered, they have left, they are
        admitted again or the call ends (P-364). Nothing is held or silenced for it."""
        if identity not in self._ejecting and not self._closed:
            mark = self.admission_mark(identity)
            self._ejecting[identity] = self._spawn(self._remove_until_answered(identity, mark))

    def _stop_removing(self, identity: str) -> None:
        task = self._ejecting.pop(identity, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()  # a removal on its way is given up: it never runs a transition

    async def _remove_until_answered(self, identity: str, mark: int) -> None:
        while True:
            await asyncio.sleep(REMOVE_AGAIN_S)
            if self._closed or self._machine.ended or mark != self.admission_mark(identity):
                return
            remove = getattr(self._ports, "remove_again", self._ports.remove_participant)
            try:
                await remove(identity, self._ports.now_ms())
            except Exception as exc:
                logger.warning("unwanted participant not removed (%s)", type(exc).__name__)
                continue
            self._removed(identity)
            return

    def gate_release(
        self, release: Callable[[], None], wanted: Callable[[], bool] = lambda: True
    ) -> None:
        """The handoff runtime's release of its hold on the AI: at once where the table has the AI
        live, unless a grant is not settled (the microphone may be on without an answer) or
        somebody is not shown to be silent. Otherwise it stays owed, the newest one, until all of
        that is over or ``wanted`` says it is void."""
        live = self._machine.state in RELEASE_STATES
        if live and not self._unshown and not self._granting:
            self._owed_release = None
            release()
        elif not self._closed:
            self._owed_release, self._owed_wanted = release, wanted
            if self._releaser is None or self._releaser.done():
                self._releaser = self._spawn(self._release_when_shown())

    async def _release_when_shown(self) -> None:
        """Pays the owed release. The removals take time: everything is read again, with no wait
        before the release. It ends when the release is made or void (held again by a row, or the
        staff have the call), at the call's end and at :meth:`aclose`. Nothing waits under the
        lock, and a failed round is followed by a pause."""
        while self._owed_release is not None and not self._closed and not self._machine.ended:
            # A grant runs, and is settled, inside one step under the lock: confirmed, or failed
            # (and the admission then withdrawn, which voids this release), or given up.
            while self._granting:
                async with self._lock:
                    pass
                await asyncio.sleep(0)  # a free lock does not yield: never block the loop
            if not self._owed_wanted():
                self._owed_release = None  # void: nothing more is asked for it
                return
            shown = await self._staff_shown_silent() and not self._unshown
            if self._granting:
                continue
            # The table releases by its own row first; this one (and its note) waits for it.
            if shown and self._machine.state not in TABLE_HOLD_STATES:
                release, self._owed_release = self._owed_release, None
                in_time = not self._closed and self._machine.state in RELEASE_STATES
                if release is not None and in_time:
                    release()
                continue
            await asyncio.sleep(RELEASE_RETRY_PAUSE_S)

    def _notify_transition(self, event: Event, result: Transition) -> None:
        """The worker's observer of each accepted transition, before its effects. Its failure is
        audited by name and never stops the call."""
        if self._on_transition is None:
            return
        try:
            self._on_transition(event, result)
        except Exception as exc:
            logger.warning("transition observer failed (%s)", type(exc).__name__)
            self._ports.audit("lifecycle.failed")

    async def _run_guarded(self, effect: str) -> None:
        try:
            await self._run_effect(effect)
        except Exception as exc:  # one failed effect never stops the rest of the call
            logger.warning("call effect failed (%s)", type(exc).__name__)
            self._ports.audit("effect.failed")

    def _track_hold(self, effect_ms: int) -> None:
        """Note when the current hold began, for the clock in the room metadata."""
        if self._machine.ctx.hold is None:
            self._hold_since = None
        elif self._hold_since is None:
            self._hold_since = effect_ms

    async def _run_effect(self, effect: str) -> None:
        head, _, arg = effect.partition(":")
        if head == "ai.session_close":
            await self._close_ai_session()
        elif head == "ai.session_start":
            if not self._closed:  # nothing starts a session after the shutdown
                # The newer start supersedes every older one from here, not only once its task
                # runs, and an older session still waiting is silent before it can begin.
                self._recovery_seq += 1
                self._cancel_pauses()
                self._silence_pending()
                self._spawn(self._start_recovery_session(self._recovery_seq))
        elif head == "floor.verify_silent":
            if not self._closed:  # the rest of a row may run after the shutdown: no new task
                # The window is the check's own: the row's requests do not use it up (P-462).
                self._machine.restart_timer(cc.TIMER_FLOOR_VERIFY, self._ports.now_ms())
                self._spawn(self._verify_floor(arg, self._machine.ctx.verify_seq))
        elif head == "lk.revoke_publish":
            await self._floor.revoke(arg)
            if arg == cc.ROLE_STAFF:
                self._shown_silent(self._identity_for(arg))
        elif head == "lk.grant_publish":
            # Only the microphone, only server-side, only into the staff floor (T40, T56, T70).
            self._grant_open = self._granting = True
            identity = self._identity_for(cc.ROLE_STAFF)
            sid = self._machine.ctx.staff.sid
            connection = self._joined_on.get((identity, sid), self._connection(identity))
            # Never a second staff microphone: everybody else is shown to be silent first.
            shown = await self._staff_shown_silent(but=identity)
            if self._connection(identity) != connection:  # gone since the join, or while waiting
                if self._machine.state not in STAFF_CALL_STATES:
                    self._grant_failed = self._grant_unsent = True
                raise Reconnected("the connection changed before the grant")
            if not shown:
                self._grant_failed = self._grant_unsent = True
                raise FloorError("another staff member is not shown to be silent")
            # The hold can be released between the good check and here (a release owed since an
            # earlier staff member left): asked again, with no wait before the request. From here
            # to the answer such a release waits (``_granting``). After T41 no AI is open.
            if self._machine.state not in STAFF_CALL_STATES and not self._floor.silent(cc.FLOOR_AI):
                self._grant_failed = self._grant_unsent = True
                raise FloorError("the AI is not silent any more")
            if identity is not None:
                self._granted.add(identity)  # from the send: an unanswered grant may work
            try:
                await self._floor.restore(arg.partition(":")[0])
            except Reconnected:
                # The staff have the call: the join (T56) or the leave that changed the
                # connection is queued behind this step and decides. An admission has no row
                # that grants on a reconnect, so it fails and the person joins again.
                if self._machine.state not in STAFF_CALL_STATES:
                    self._grant_failed = True
                raise
            except FloorError:
                raise
            except Exception:
                self._grant_failed = True
                raise
            self._grant_open = False
            if identity is not None:
                self._unshown.discard(identity)  # admitted again
                self._doubtful.discard(identity)
            self._call_hook(self._grant_confirmed)
        elif head == "lk.remove_participant":
            identity = self._identity_for(arg)
            if identity is not None and identity != self._answered_out:
                await self._ports.remove_participant(identity, self._ports.now_ms())
                self._removed(identity)
        elif head == "lk.remove_participants" and arg == "non_agent":
            # The flush removes the guest and any staff participant; the room stays (E01, E06).
            for role in (cc.ROLE_GUEST, cc.ROLE_STAFF):
                identity = self._identity_for(role)
                if identity is not None:
                    try:
                        await self._ports.remove_participant(identity, self._ports.now_ms())
                    except Exception as exc:  # one stalled removal never skips the other
                        logger.warning("participant not removed (%s)", type(exc).__name__)
                        self._ports.audit("effect.failed")
        elif head == "lk.delete_room":
            if not self._lost:
                await self._ports.delete_room()
            else:  # the room is gone for us: the records do not wait for its deletion (B2)
                deleting = asyncio.ensure_future(self._delete_unwaited())
                self._closing.add(deleting)  # never cancelled, and referenced until done
                deleting.add_done_callback(self._closing.discard)
        elif effect == cc.EFFECT_ABANDON_FINALIZATION:
            if self._finalizer is not None:
                self._finalizer.cancel()
        elif effect == "ai.hold":
            self._owed_release = None  # held again by the table: its own rows release
            await self._ports.effect(effect)
        elif effect == cc.EFFECT_AI_RELEASE_HOLD:
            await self._release_hold()
        elif head == "worker.refuse_admissions":
            self._admissions_closed_at = self._machine.ctx.escalations
        elif head == "job.shutdown":
            if self._keepalive is not None:
                self._keepalive.cancel()
            self._done.set()
        else:
            await self._ports.effect(effect)

    async def _delete_unwaited(self) -> None:
        try:
            await self._ports.delete_room()
        except Exception as exc:  # tried again by the ports and by the shutdown
            logger.warning("call effect failed (%s)", type(exc).__name__)
            self._ports.audit("effect.failed")

    async def _verify_floor(self, role: str, check: int) -> None:
        ok = await self._floor.verify_silent(role, self._machine.settings.floor_verify_ms)
        if ok:
            self._spawn(self.submit(self._event(cc.EVENT_FLOOR_VERIFIED, party=role, check=check)))
        # On timeout nothing is sent: the floor_verify timer ends the call (fail closed).

    def _start_finalization(self, rest: tuple[str, ...]) -> None:
        if self._closed:  # no finalizer starts after the shutdown (P-324); CallShutdown settles
            self._ports.audit("finalization.not_started")
            return
        deadline = self._ports.now_ms() + self._machine.settings.finalize_window_ms
        self._finalizer = self._spawn(self._finalize(rest, deadline))

    async def _finalize(self, rest: tuple[str, ...], deadline: int) -> None:
        """Run the final writes and the end session in order, each retried until it is confirmed
        or the finalize window closes, then report finalization.done. A write that is not
        confirmed is logged and audited by name only."""
        settled = False
        for effect in rest:
            if effect in cc.EFFECTS_END_SESSION and not settled:
                # The in-flight resets and marks settle here, after the other final writes, with
                # the whole remaining window: end_session must not run while one can be retried.
                settled = True
                await self._settle_before_end(deadline)
            if not await self._write_until_confirmed(effect, deadline):
                logger.warning("final call write not confirmed (%s)", effect.partition(":")[0])
                self._ports.audit("finalization.write_lost")
        # P-379: in its own task. Past the window the step also abandons the finalizer.
        self._spawn(self.submit(self._event(cc.EVENT_FINALIZATION_DONE)))

    async def _settle_before_end(self, deadline: int) -> None:
        if self._before_finalize is None:
            return
        try:
            await self._before_finalize(max(deadline - self._ports.now_ms(), 0))
        except Exception as exc:
            logger.warning("finalization pre-write wait failed (%s)", type(exc).__name__)

    async def _write_until_confirmed(self, effect: str, deadline: int) -> bool:
        """Try the effect; while the window is open, try again after a growing pause. Every
        attempt is the same effect, so it carries the same idempotency key. At least one attempt
        is always made."""
        delay = FINALIZE_RETRY_FIRST_MS
        while True:
            try:
                await self._ports.effect(effect)
                return True
            except Exception as exc:
                logger.warning("final call write failed (%s)", type(exc).__name__)
                self._ports.audit("finalization.retry")
            if self._ports.now_ms() + delay >= deadline:
                return False
            await self._ports.sleep_ms(delay)
            delay = min(delay * 2, FINALIZE_RETRY_MAX_MS)

    def start_keepalive(self) -> None:
        """Start the session-bound keep-alive. The worker calls it once the AI Session starts."""
        if self._keepalive is None and not self._closed:
            self._keepalive = self._spawn(self._keepalive_loop())

    async def _keepalive_loop(self) -> None:
        while not self._done.is_set():
            await asyncio.sleep(cc.SESSION_KEEPALIVE_MS / 1000)
            if self._done.is_set():
                return
            try:
                await self._ports.effect(cc.EFFECT_SESSION_KEEPALIVE)
            except Exception as exc:
                logger.warning("session keep-alive failed (%s)", type(exc).__name__)
                self._ports.audit("keepalive.failed")

    def _silence_pending(self) -> None:
        for pending in self._pending.values():
            self._silence_session(pending)

    async def _close_ai_session(self) -> None:
        """Close the adopted session and every pending one: a step that closes the AI session
        (a timeout, an end, the shutdown) comes before a pending session could be adopted."""
        session, self._ai = self._ai, None
        self._silence_pending()  # before any await
        claimed = list(self._pending.values())
        self._pending.clear()
        self._pending_lost.clear()
        late: list[asyncio.Task[None]] = []
        for pending in claimed:
            self._ports.audit("recovery.late_session_closed")
            # Its own task: a cancel of this step does not cancel the close.
            closing = asyncio.ensure_future(self._close_bounded(pending, silence_now=True))
            self._closing.add(closing)
            closing.add_done_callback(self._closing.discard)
            late.append(closing)
        if session is not None:
            await self._close_bounded(session)
        if late:
            await asyncio.wait(late)
        # RoomIO.aclose does not unpublish the agent's audio track: do it here, then the floor
        # check reads the room (no local audio publication may remain).
        await self._ports.unpublish_ai_audio()

    async def _aclose_one(self, session: AISession) -> None:
        try:
            await session.aclose()
        except BaseException as exc:  # a raised close is not a finished one (review round 4)
            logger.warning("ai session close failed (%s)", type(exc).__name__)
            self._ports.audit("ai.close_failed")
            self._close_raised(session)
            if not isinstance(exc, Exception):
                raise
        else:
            self._blocked.pop(id(session), None)  # the session is gone

    def _close_raised(self, session: AISession) -> None:
        """The session may still be open: it is silenced, and its usage is missing for good."""
        self._silence_session(session)
        if self._on_close_failed is not None:
            try:
                self._on_close_failed(session)
            except Exception as exc:  # the charge is best effort; the call goes on
                logger.warning("failed session charge failed (%s)", type(exc).__name__)

    def _silence_session(self, session: AISession) -> None:
        """Input and output off. A failure blocks a second session unless this one was silenced
        before; the block is lifted only when the session is silent or gone."""
        try:
            session.silence()
        except Exception as exc:
            logger.warning("ai session not silenced (%s)", type(exc).__name__)
            self._ports.audit("ai.silence_failed")
            if id(session) not in self._silent:
                self._blocked[id(session)] = session
            return
        self._silent[id(session)] = session
        self._blocked.pop(id(session), None)

    async def _close_bounded(self, session: AISession, *, silence_now: bool = False) -> None:
        """Close one AI session within the windows (P-309, S1-4c F1, P4). A normal close finishes
        inside the silence window, with its output on: a line still playing (for example a
        recovery line) is heard there; the C14 goodbye is never spoken (L-66). Past the window the
        session is silenced
        (input and output off; a failed silencing keeps its rule: no second AI session may start
        while it is open) and the state machine goes on; the close runs on in a tracked task. A
        close still open at the limit counts as missing (its usage is charged once by the worker's
        hook). A close that ends between the two is measured normally."""
        closing = asyncio.ensure_future(self._aclose_one(session))
        silenced = False
        if silence_now:
            # A late recovery session has no goodbye to finish: its input and output go off at once.
            self._silence(session, closing)
            silenced = True
        try:
            await asyncio.wait({closing}, timeout=self._silence_after_ms / 1000)
        except asyncio.CancelledError:
            # A shutdown cancels the wait. A close that is still open goes on in its task, recorded
            # as missing; one that has just finished is not missing (review round 3, item 4).
            if not closing.done():
                if not silenced:
                    self._silence(session, closing)
                self._missing_close(session, closing)
            raise
        if closing.done():
            return
        if not silenced:
            self._silence(session, closing)
        self._spawn(self._watch_close(session, closing))

    async def _watch_close(self, session: AISession, closing: asyncio.Task[None]) -> None:
        """The rest of the limit after the silence window: a close still open then is missing."""
        try:
            await asyncio.wait(
                {closing}, timeout=(self._close_limit_ms - self._silence_after_ms) / 1000
            )
        except asyncio.CancelledError:
            self._missing_close(session, closing)
            raise
        if not closing.done():
            self._missing_close(session, closing)

    def _silence(self, session: AISession, closing: asyncio.Task[None]) -> None:
        self._ports.audit("ai.close_silenced")
        self._closing.add(closing)
        closing.add_done_callback(self._closing.discard)
        self._silence_session(session)
        if self._on_close_open is not None and not closing.done():
            try:
                self._on_close_open(session)
            except Exception as exc:  # the expectation is best effort; the call goes on
                logger.warning("open session not expected (%s)", type(exc).__name__)

    def _missing_close(self, session: AISession, closing: asyncio.Task[None]) -> None:
        if id(session) in self._missing:
            return
        self._missing.add(id(session))
        self._closing.add(closing)
        closing.add_done_callback(self._closing.discard)
        self._ports.audit("ai.close_timeout")
        if self._on_close_timeout is not None:
            try:
                self._on_close_timeout(session)
            except Exception as exc:  # the charge is best effort; the call goes on
                logger.warning("unfinished session charge failed (%s)", type(exc).__name__)

    def attach_ai_session(self, session: AISession) -> None:
        """Adopt the first session (started by the entrypoint) so it is closed on transfer. One
        whose start returned after the call ended or shut down is silenced and closed."""
        if self._closed or self._machine.ended:
            self._ports.audit("ai.late_session_closed")
            self._silence_session(session)
            # A close only: nothing is started, so it is not one of the supervisor's tasks.
            closing = asyncio.ensure_future(self._close_late_first(session))
            self._closing.add(closing)
            closing.add_done_callback(self._closing.discard)
            return
        self._ai = session

    async def _close_late_first(self, session: AISession) -> None:
        await self._close_bounded(session, silence_now=True)
        await self._ports.unpublish_ai_audio()

    async def _release_hold(self) -> None:
        """ai.release_hold (T31, T61). The release runs in the serial step; the recovery signal
        is a spawned task (awaiting submit here would deadlock). A release that fails signals
        recovery.failed instead, never recovery.ready. It closes the held session first: T64 then
        starts another one, and the room must never have two AI sessions."""
        self._release_seq += 1
        token = self._release_seq
        self._release_token = token
        try:
            if not await self._staff_shown_silent():
                raise FloorError("the staff member is not shown to be silent")
            await self._ports.effect(cc.EFFECT_AI_RELEASE_HOLD)
        except Exception as exc:
            logger.warning("hold release failed (%s)", type(exc).__name__)
            self._ports.audit("effect.failed")
            try:
                await self._close_ai_session()
            except Exception as close_exc:  # the signal must follow: no timer bounds this state
                logger.warning("held session close failed (%s)", type(close_exc).__name__)
                self._ports.audit("ai.close_failed")
            if not self._closed:
                self._spawn(self._signal_recovery(cc.EVENT_RECOVERY_FAILED, token))
            return
        if not self._closed:
            self._spawn(self._signal_recovery(cc.EVENT_RECOVERY_READY, token))

    async def _signal_recovery(self, name: str, token: int) -> None:
        if name == cc.EVENT_RECOVERY_FAILED:
            await self._pause_before_retry()
        await self.submit(self._event(name), when=lambda: self._claim_release(token))

    def _claim_release(self, token: int) -> bool:
        """Read inside the lock. The signal of ``token`` is owed only while it is the latest
        release, the call is in a recovery state (not ended, not moved on), and no silence check
        is open (an open check is answered first; T61 then releases again). It is consumed here,
        so a release is signalled once."""
        if self._release_token != token or self._machine.ended:
            return False
        if self._machine.state not in cc.RECOVERY_STATES or self._machine.ctx.verify != "none":
            return False
        self._release_token = None
        return True

    async def _start_recovery_session(self, seq: int) -> None:
        _START_SEQ.set(seq)  # this task's own context
        if self._blocked:
            # P-309: an old session that could not be silenced may still speak. No second AI
            # session starts (it would be a second voice); the recovery fails as a failed release.
            await self._start_skipped()
            return
        if not await self._staff_shown_silent():  # no new voice either: the recovery fails
            if self.start_current():
                await self._submit_start_failed()
            return
        # Pending grants die before any session can speak again (invariant 5).
        try:
            await self._ports.revoke_pending_grants()
            if not self.start_allowed():  # no await between this and the start
                await self._start_skipped()
                return
            session = await self._ports.start_ai_session()
        except StartRefused:
            await self._start_skipped()
            return
        except Exception as exc:
            logger.warning("recovery session did not start (%s)", type(exc).__name__)
            self._ports.audit("recovery.start_failed")
            # Takes down a track already on the room. A publish still in flight when the start
            # raised can appear later, silent, and stay until the job ends (L-73).
            if self._ai is None and seq == self._recovery_seq:
                try:
                    await self._ports.unpublish_ai_audio()
                except Exception as unpublish_exc:
                    logger.warning("ai audio not unpublished (%s)", type(unpublish_exc).__name__)
            if self.start_current():
                await self._submit_start_failed()
            return
        # S1-4c F2: PENDING until the machine accepts its recovery.ready inside the lock. Nothing
        # sees it as the call's AI before that; whatever comes first makes it late.
        self._pending[id(session)] = session
        try:
            if self._claim_start(session):
                await self.submit(
                    self._event(cc.EVENT_RECOVERY_READY),
                    when=lambda: self._claim_start(session),
                    recheck=True,
                    adopt=lambda: self._adopt(session),
                )
        except Exception as exc:
            logger.warning("recovery session not adopted (%s)", type(exc).__name__)
            self._ports.audit("recovery.start_failed")
        finally:  # also on a cancel: never left neither adopted nor closed
            await self._close_unadopted(session, seq)

    def _claim_start(self, session: AISession) -> bool:
        """Read inside the lock, with no side effects: this session still waits, it did not close
        by itself, its start is still the newest of a live recovery, and no unsilenced session
        forbids a second one."""
        return (
            id(session) in self._pending
            and id(session) not in self._pending_lost
            and self.start_current()
            and not self._blocked
        )

    def _adopt(self, session: AISession) -> None:
        del self._pending[id(session)]
        self._ai = session

    def session_closed_early(self, agent_session: object) -> None:
        """An AgentSession that closed by itself. If it is still pending it is never adopted."""
        for key, pending in self._pending.items():
            if getattr(pending, "session", None) is agent_session:
                self._pending_lost.add(key)

    async def _close_unadopted(self, session: AISession, seq: int) -> None:
        """The late path of a started session that was not adopted: it never speaks. Nothing to do
        when it was adopted, or when a step that closed the AI session took it."""
        if self._pending.pop(id(session), None) is None:
            return
        lost = id(session) in self._pending_lost
        self._pending_lost.discard(id(session))
        self._ports.audit("recovery.late_session_closed")
        # The same windows as any close (review P1); silenced at its start (review round 3).
        await self._close_bounded(session, silence_now=True)
        # Unpublish only when no newer AI can own the track on the room: no session is adopted,
        # and either this is the newest start or the state is not a recovery state (STAFF holds
        # the call, or it ended). In a recovery state a newer start may be pending: leave it.
        if self._ai is None and (
            seq == self._recovery_seq or self._machine.state not in cc.RECOVERY_STATES
        ):
            await self._ports.unpublish_ai_audio()
        if self._blocked and self.start_current():
            await self._start_skipped()
        elif lost and self.start_current():  # it died while it waited: as a start that failed
            await self._submit_start_failed()

    async def _submit_start_failed(self) -> None:
        """``recovery.failed`` for this task's start, read again after the due timers (P-335): a
        timeout that replaced the start has spent its attempt, and the failure is dropped. A pause
        comes first (P-354)."""
        if self.start_current():
            await self._pause_before_retry()
        await self.submit(
            self._event(cc.EVENT_RECOVERY_FAILED), when=self.start_current, recheck=True
        )

    async def _start_skipped(self) -> None:
        """No session for this start. A standing block on a wanted start fails the recovery (the
        retries, then the call's end); otherwise what made it unwanted ends or moves the call. A
        stop remembered from the staff's part comes first: it ends the call here."""
        if self.start_current() and self._spend_blocked is not None and self._spend_blocked():
            self._ports.audit("recovery.start_skipped")
            return
        if self._blocked and self.start_current():
            self._ports.audit("recovery.refused_unsilenced")
            await self._submit_start_failed()
            return
        self._ports.audit("recovery.start_skipped")

    # -- participants --------------------------------------------------------------------------

    def current_connection(self, identity: str, sid: str) -> bool:
        """Whether a leave notice of ``sid`` is about the newest connection of ``identity``."""
        return self._latest_sid.get(identity, sid) == sid

    async def guest_joined(self, identity: str, sid: str) -> None:
        self._latest_sid[identity] = sid
        if identity != self._guest_identity:
            await self.unknown_participant(identity)
            return
        name = (
            cc.EVENT_CALL_CONNECTED
            if self._machine.state == cc.STATE_CONNECTING
            else cc.EVENT_GUEST_RECONNECTED
        )
        await self.submit(self._event(name, sid=sid))

    async def guest_left(self, sid: str, livekit_reason: str) -> None:
        await self.submit(
            self._event(
                cc.EVENT_GUEST_DISCONNECTED, sid=sid, reason=disconnect_reason(livekit_reason)
            )
        )

    async def staff_token_request(
        self, identity: str, wanted: Callable[[], bool] = lambda: True
    ) -> Transition | Refused | None:
        """A staff member asked for a room token and handoff.validate returned ``identity`` (A01).
        Only a request the state machine takes as A01 records the identity, for the current
        escalation; a later join is admitted against that record (see :meth:`staff_joined`)."""
        previous = self._admitted
        request = self._event(cc.EVENT_STAFF_TOKEN_REQUEST, identity=identity)
        result = await self.submit(request, when=wanted, recheck=True)
        if isinstance(result, Transition) and result.row_id == "A01":
            self._admitted = (self._machine.ctx.escalations, identity)
            self._admissions[identity] = self.admission_mark(identity) + 1
            self._stop_removing(identity)
            if identity in self._unshown:
                # Admitted again: a release asked for before is void, and sends them no removal.
                # The table holds the AI in the states that admit, and its rows release it.
                self._owed_release = None
            supersede = getattr(self._ports, "supersede", None)
            if supersede is not None:  # a late removal must not reach the admitted person
                supersede(identity)
            if self._unshown - {identity}:  # somebody else is admitted: the unshown one goes
                self._spawn(self._staff_shown_silent(but=identity))
            if previous is not None and previous[1] != identity:
                self._revoke()  # another person is admitted: the previous one's capabilities end
        return result

    def _connection(self, identity: str | None) -> int:
        connection = getattr(self._ports.floor, "connection", None)
        return 0 if connection is None or identity is None else connection(identity)

    async def staff_joined(self, identity: str, sid: str) -> None:
        # Noted before any wait: a grant made for this notice is for this connection only.
        self._latest_sid[identity] = sid
        self._joined_on[(identity, sid)] = self._connection(identity)
        admitted = self._admitted_identity()
        if not self.admitting() or admitted is None or identity != admitted:
            # A late or unadmitted join: the supervisor refuses it (fail closed).
            self._ports.audit("participant.refused")
            mark = self.admission_mark(identity)
            try:
                await self.unknown_participant(identity)
            except Exception:
                if mark == self.admission_mark(identity):  # not admitted while it was tried
                    self._keep_removing(identity)
                    if identity in self._doubtful:  # a late grant may have reached them
                        self.not_shown_silent(identity)
                raise
            return
        # The first join of the admitted identity claims the escalation (T22, T32); after a claim
        # the same identity is a reconnect of a transferred or held call (T56, T77).
        claiming = self._machine.state in (cc.STATE_ESCALATION_REQUESTED, cc.STATE_INITIAL_HOLD)
        name = cc.EVENT_STAFF_CLAIMED if claiming else cc.EVENT_STAFF_RECONNECTED
        await self.submit(self._event(name, sid=sid, identity=identity))

    async def staff_left(self, identity: str, sid: str, livekit_reason: str) -> None:
        if self.current_connection(identity, sid):
            self._shown_silent(identity)  # gone from the room: nothing of theirs can be heard
        if identity != self._machine.ctx.staff.identity:
            return
        await self.submit(
            self._event(
                cc.EVENT_STAFF_DISCONNECTED, sid=sid, reason=disconnect_reason(livekit_reason)
            )
        )

    @property
    def end_reason(self) -> str | None:
        """The one end reason of every writer: the machine's, else that of a noted room loss."""
        lost = "provider_error" if self._lost else None
        return self._machine.ctx.end_reason or lost

    def note_room_lost(self) -> None:
        """Without the lock, so that a step holding it cannot lose the loss. After a shutdown
        has begun, or after the end, it is our own doing."""
        if not self._lost and not self._closed and not self._machine.ended:
            logger.warning("room.lost: the call ends")
            self._lost = True

    async def room_lost(self) -> None:
        """The worker lost its room: the call ends (rows T07, C17)."""
        self.note_room_lost()
        if self._lost:
            await self.submit(self._event(cc.EVENT_ROOM_LOST))

    def room_away(self, away: bool) -> None:
        """The worker's room connection is not up (``away``) or is back. One hard end per loss,
        from its first notice; it is no table timer."""
        if not away:
            for task in list(self._away):
                task.cancel()
                self._away.discard(task)
        elif not self._away and not self._closed and not self._machine.ended:
            task = self._spawn(self._end_when_away_too_long())
            self._away.add(task)
            task.add_done_callback(self._away.discard)

    async def _end_when_away_too_long(self) -> None:
        await self._ports.sleep_ms(ROOM_AWAY_LIMIT_MS)
        self._away.clear()  # expired: nothing but the shutdown cancels the end from here
        await self.room_lost()

    async def late_commit(self, escalation: int) -> bool:
        """The server committed a handoff of ``escalation`` that this call does not take: back
        to the hold if need be (T43), and from there to the AI (T34). True when T34 took it."""
        arrived = self._ports.now_ms()
        async with self._lock:
            if self._closed:
                return False
            await self._advance_timers(arrived)
            current = escalation == self._machine.ctx.escalations
            # Stamped with the arrival: a timer that fell due meanwhile stays ahead of the
            # machine's time and runs next. A later stamp would have it refused and dropped.
            if current and self._machine.state == cc.STATE_STAFF_ADMITTING:
                await self._dispatch(Event(cc.EVENT_ADMISSION_REFUSED, at_ms=arrived))
            taken = current and self._machine.state == cc.STATE_INITIAL_HOLD
            if taken:
                await self._dispatch(Event(cc.EVENT_ADMISSION_COMPLETED, at_ms=arrived))
            self._rearm()
            return taken

    async def unknown_participant(self, identity: str) -> None:
        self._ports.audit("participant.removed")
        mark = self.admission_mark(identity)
        await self._ports.remove_participant(identity, self._ports.now_ms())
        if mark == self.admission_mark(identity):
            self._doubtful.discard(identity)

    async def capability(
        self, name: str, epoch: int, claims: str = "current"
    ) -> Transition | Refused | None:
        """A staff capability (cap.*). Only the verifier calls this; RPC and data packets never
        reach it. The claims are the verifier's result: current, stale or expired."""
        return await self.submit(self._event(name, epoch=epoch, claims=claims))

    @property
    def revocation_instant(self) -> int | None:
        """The wall-clock second of the call's last revocation (HC section 5), or None."""
        return self._revoked_at

    def _revoke(self) -> None:
        """Every capability of the call issued at or before this second is refused from now on."""
        instant = int(self._wall())
        self._revoked_at = instant if self._revoked_at is None else max(self._revoked_at, instant)

    def _live_binding(self, live_of: Callable[[], CapabilityAdmission | None]) -> LiveBinding:
        """The binding a capability must match now. With no admission, a binding that matches
        nothing (every check then refuses it as a mismatch)."""
        admission = live_of()
        epoch = self._machine.ctx.epoch
        if admission is None:
            return LiveBinding(
                session_id="",
                room=self._call_key,
                ticket="",
                staff_user="",
                staff_identity=None,
                generation="",
                epoch=epoch,
                allowed_actions=frozenset(),
            )
        return LiveBinding(
            session_id=admission.session_id,
            room=self._call_key,
            ticket=admission.ticket,
            staff_user=admission.staff_user,
            staff_identity=admission.staff_identity,
            generation=admission.generation,
            epoch=epoch,
            allowed_actions=frozenset(hc.ACTIONS),
        )

    async def capability_token(
        self,
        token: str,
        *,
        key: Secret,
        now: float,
        live_of: Callable[[], CapabilityAdmission | None],
        claim: StepClaim | None = None,
    ) -> tuple[int, str | None]:
        """One staff call action, as the worker's route presents it (HC section 4).

        The arrival checks run first and synchronously (no await before the jti is reserved), so
        two identical presentations cannot both pass them. The verified claims then run as the
        call's own step (:meth:`capability_input`), and this returns its answer. ``code`` is None
        on success. A refusal here changes nothing in the call."""
        claim = claim if claim is not None else StepClaim()
        arrived = self._ports.now_ms()  # the press keeps its arrival time (round 4, rule 1)
        if self._closed:  # the call has ended (shut down): E02 answers every capability first
            return _answer(claim, ARRIVAL_REPLY["call_ended"])
        try:
            claims = hc.verify(
                token,
                key=key,
                now=now,
                live=self._live_binding(live_of),
                revoked_generations=frozenset(),
                revocation_instant=self._revoked_at,
                call_ended=self._machine.ended,
                jti_store=self._jti,
            )
        except CapabilityRefused as refusal:
            return _answer(claim, ARRIVAL_REPLY.get(refusal.reason, UNAVAILABLE))
        except Exception:  # an arrival failure is not applied; the route is answered now
            return _answer(claim, UNAVAILABLE)
        step = self._spawn(
            self.capability_input(claims, live_of=live_of, claim=claim, arrived_ms=arrived)
        )
        try:
            answer: tuple[int, str | None] = await step
            return answer
        except asyncio.CancelledError:
            # aclose cancelled the step: its claim is settled (call_ended while it was queued, 503
            # once it had started). A cancel of this caller itself still propagates.
            task = asyncio.current_task()
            if step.cancelled() and not (task is not None and task.cancelling()):
                return claim.outcome()
            raise

    async def capability_input(
        self,
        claims: Claims,
        *,
        live_of: Callable[[], CapabilityAdmission | None],
        claim: StepClaim | None = None,
        arrived_ms: int | None = None,
    ) -> tuple[int, str | None]:
        """The queued step of a verified capability, under the same lock as every transition: the
        consume-time recheck (HC section 4, checks 0-5), then the state table. The recheck reads the
        wall clock when the step runs, not when the request arrived. The input keeps its arrival
        time (``arrived_ms``; without one, the time read before the lock). A refused
        input that the table does not own leaves no state behind.

        The claim (:class:`StepClaim`) is taken "started" after the timers and the closed checks,
        directly before the consume and the state step, with no await between the claim and the
        commit. The answer is handed over at the commit, before the effects run. Any exception
        before the commit is not applied (503); after it, the answer stays as given."""
        claim = claim if claim is not None else StepClaim()
        try:
            arrived = self._ports.now_ms() if arrived_ms is None else arrived_ms
            async with self._lock:
                return await self._claimed_step(
                    claims, live_of=live_of, claim=claim, arrived_ms=arrived
                )
        except BaseException as exc:
            # Cancelled while it waited behind the lock (the shutdown): the call has ended, so the
            # answer is call_ended. Any other exception, or a cancel after the start, is not
            # applied (503). After the commit the settled answer stands (a no-op here).
            queued = isinstance(exc, asyncio.CancelledError) and not claim.started
            claim.settle(ARRIVAL_REPLY["call_ended"] if queued and self._closed else UNAVAILABLE)
            raise

    async def _claimed_step(
        self,
        claims: Claims,
        *,
        live_of: Callable[[], CapabilityAdmission | None],
        claim: StepClaim,
        arrived_ms: int,
    ) -> tuple[int, str | None]:
        """The step under the lock (see :meth:`capability_input`). The timers run up to the press's
        arrival, not the lock: a timer that fell due after the press arrived waits for it (the
        press arrived in time). Its validity checks are made at consume time, on the wall clock."""
        if self._closed:  # shut down while this input waited: E02, and nothing else runs
            return _answer(claim, ARRIVAL_REPLY["call_ended"])
        await self._advance_timers(arrived_ms)
        if self._closed:  # a shutdown landed during the advance: checked again, after it
            return _answer(claim, ARRIVAL_REPLY["call_ended"])
        if not claim.start():  # the route's wait ended first, or the deadline is past
            self._rearm()
            return _answer(claim, UNAVAILABLE)
        tag, epoch = "current", claims.epoch
        try:
            hc.consume(
                claims,
                now=self._wall(),
                live=self._live_binding(live_of),
                revoked_generations=frozenset(),
                revocation_instant=self._revoked_at,
                call_ended=self._machine.ended,
                jti_store=self._jti,
            )
        except CapabilityRefused as refusal:
            if refusal.reason == "replayed":
                self._rearm()
                return _answer(claim, ARRIVAL_REPLY["replayed"])
            tag = CONSUME_CLAIMS.get(refusal.reason, "stale")
        result = await self._dispatch(
            replace(self._event(f"cap.{claims.action}", epoch=epoch, claims=tag), at_ms=arrived_ms),
            on_commit=claim.settle,
        )
        self._rearm()
        return _reply_of(result)

    async def escalate(self, *, live: bool, recipients: int | None) -> Transition | Refused | None:
        """The AI asked for a person (ai.escalate); ``live`` and ``recipients`` come from the
        trusted tool result, never from model text."""
        return await self.submit(
            self._event(cc.EVENT_AI_ESCALATE, live=live, recipients=recipients)
        )

    async def admit_staff(self, identity: str) -> bool:
        """Record the staff identity handoff.validate returned. True only when the machine took it
        as A01 (the admission of this escalation); the handoff runtime mints nothing otherwise."""
        waiting = [True]  # P-378: the input outlives a caller who gives up, the admission does not
        request = self._spawn(self.staff_token_request(identity, lambda: bool(waiting)))
        try:
            result = await asyncio.shield(request)  # a due timer's row is never cut off
        except asyncio.CancelledError:
            waiting.clear()
            raise
        return isinstance(result, Transition) and result.row_id == "A01"

    async def aclose(self) -> None:
        """Stop the timer and the tasks, close the live AI session and release :attr:`done`.
        Idempotent: the second call does nothing."""
        if self._closed:
            return
        if self._lost and not self._machine.ended:  # the step ahead of it is waited for
            ending = asyncio.ensure_future(self.submit(self._event(cc.EVENT_ROOM_LOST)))
            await asyncio.wait({ending}, timeout=ROOM_LOST_WAIT_S)
        self._closed = True
        # A shutdown is an end for every capability: a call that did not go through `ended` still
        # revokes what was issued before this second (hold-capability.md section 5).
        self._revoke()
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        current = asyncio.current_task()
        tasks = [task for task in self._tasks if task is not current]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await self._close_ai_session()
        except Exception as exc:
            logger.warning("ai session close failed at shutdown (%s)", type(exc).__name__)
        self._done.set()

    async def flush_metadata(self, timeout_ms: int) -> bool:
        """Wait for the pending room-metadata write, at most ``timeout_ms``. True when nothing is
        pending or the write finished; False on timeout (audited by name) or when the write itself
        was cancelled first. A cancel of the caller propagates (P-324)."""
        task = self._meta_task
        if task is None or task.done():
            return True
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout_ms / 1000)
        except TimeoutError:
            self._ports.audit("metadata.flush_timeout")
            return False
        except asyncio.CancelledError:
            # The caller's own cancel (a shutdown that cancelled this step or finalizer) must go on
            # as a cancel. Only the metadata write being cancelled first is "not confirmed" (P-324).
            current = asyncio.current_task()
            own = current is not None and current.cancelling() > 0
            if task.cancelled() and not own:
                return False
            raise
        return True

    # -- metadata ------------------------------------------------------------------------------

    async def metadata_written(self, epoch: int, timeout_ms: int) -> bool:
        """Whether the room metadata of ``epoch`` (or a later epoch) is written, waiting at most
        ``timeout_ms``. False on timeout or when the write failed; never raises. The worker waits
        on it before a Frappe ping, so Desk never shows a state the room has not yet recorded."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(timeout_ms, 0) / 1000
        while self._meta_written < epoch:
            moved = self._meta_moved
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            try:
                await asyncio.wait_for(moved.wait(), remaining)
            except TimeoutError:
                return False
        return True

    def _clock(self, now: int) -> dict[str, int | None]:
        """Durations at this write (``now``: when its step took effect), from the call's own clock
        (room-metadata.md). Clients add their own elapsed time since the write arrived."""
        ctx = self._machine.ctx
        timers = ctx.timers

        def ahead(name: str) -> int | None:
            return None if name not in timers else timers[name] - now

        def bounded(value: int | None) -> int | None:
            return None if value is None else min(max(value, 0), CLOCK_MAX_MS)

        limit = cc.TIMER_STAFF_HOLD_HARD
        if limit not in timers:
            limit = cc.TIMER_INITIAL_HOLD_MAX
        return {
            "call_elapsed_ms": bounded(
                None if ctx.state == cc.STATE_CONNECTING else now - ctx.connected_at
            ),
            "hold_elapsed_ms": bounded(
                None if self._hold_since is None else now - self._hold_since
            ),
            "hold_warn_in_ms": bounded(ahead(cc.TIMER_STAFF_HOLD_SOFT)),
            "hold_limit_in_ms": bounded(ahead(limit)),
            "max_call_in_ms": bounded(ahead(cc.TIMER_MAX_CALL)),
        }

    def _publish(self, result: Transition, effect_ms: int) -> None:
        meta: dict[str, Any] = dict(result.metadata)
        meta[cc.META_ESCALATIONS] = {
            "count": meta[cc.META_ESCALATIONS],
            "max": self._machine.settings.max_escalations,
        }
        doc: dict[str, Any] = {
            cc.META_V: cc.METADATA_VERSION,
            cc.META_EPOCH: result.epoch,
            cc.META_CALL_KEY: self._call_key,
            **meta,
            cc.META_CLOCK: self._clock(effect_ms),
        }
        payload = json.dumps(doc, separators=(",", ":"), sort_keys=True).encode("utf-8")
        latest = self._meta_latest
        if latest is None or result.epoch > latest[0]:
            self._meta_latest = (result.epoch, payload)
        if not self._closed and (self._meta_task is None or self._meta_task.done()):
            self._meta_task = self._spawn(self._write_metadata())

    async def _write_metadata(self) -> None:
        failed = tried = 0  # the failures of epoch ``tried``: each epoch has its own tries
        while self._meta_latest is not None and self._meta_latest[0] > self._meta_written:
            epoch, payload = self._meta_latest  # always the newest: never an older one over it
            if epoch != tried:
                tried, failed = epoch, 0
            try:
                await self._ports.write_metadata(payload)
            except Exception as exc:
                logger.warning("room metadata not written (%s)", type(exc).__name__)
                self._ports.audit("metadata.write_failed")
                failed += 1
                if failed >= METADATA_TRIES and self._meta_latest[0] == epoch:
                    return  # given up on the newest epoch: the next one writes again
                await asyncio.sleep(METADATA_RETRY_PAUSE_S)
                if self._closed:
                    return
                continue
            self._meta_written = epoch
            moved, self._meta_moved = self._meta_moved, asyncio.Event()
            moved.set()


def _reply_of(result: Transition | Refused | None) -> tuple[int, str | None]:
    """The reply a capability transition carries (its ``worker.reply`` effect). A transition
    without one, or a refused input, is unavailable: the call itself is not changed by it."""
    if isinstance(result, Transition):
        for effect in result.effects:
            if effect.startswith("worker.reply:"):
                status, _, code = effect[len("worker.reply:") :].partition(" ")
                return int(status), code or None
    return UNAVAILABLE


def _answer(claim: StepClaim, reply: tuple[int, str | None]) -> tuple[int, str | None]:
    """Settle the claim with a reply and return it (the step's own refusals and the arrival)."""
    claim.settle(reply)
    return reply
