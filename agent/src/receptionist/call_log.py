"""The call log's client (S1-4c PR C; call-logs.md sections 3-4, ``calls.start_call_log`` and
``calls.end_call_log``). One writer per call.

- :meth:`CallLogWriter.start` runs at ``call.connected`` (the ``frappe.call_log_start`` effect). It
  returns at once: the write is a tracked task, so the supervisor's serial queue never waits on
  HTTP. Up to three logical attempts, all with the key ``start-<call_key>``, on an uncertain or
  retryable answer.
- :meth:`CallLogWriter.end` runs in the finalization before ``end_session`` (the
  ``frappe.call_log_end`` effect) and at shutdown. Before it freezes the summary it runs the
  ``flag_evidence`` hook (an unconfirmed handoff completion is flagged there). It raises
  :class:`CallLogNotConfirmed` on an uncertain or retryable answer so the finalizer retries it with
  the same key. A ``policy_refused`` answer is retried with the next body of
  :func:`fallback_bodies`: without the ticket, then with the ticket but without the receiver, then
  without both (at most three extra sends). Each dropped field is audited by name the first time.
  The end time is the transcript's
  instant of the transition into ``ended``; the clock is only a fallback.
- :meth:`CallLogWriter.end_at_shutdown` makes one attempt if the end is still pending.

Nothing here ends, holds or delays the call or ``end_session``: a failure of the summary or of the
flag never reaches the caller, and a log that cannot be confirmed is audited by name. The call log
never carries a caller's text, a contact or a secret.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any, Final

from receptionist.booking import Clock, utc_now
from receptionist.contract import UNCERTAIN_STATUSES, CallOutcome
from receptionist.frappe_client import FrappeClient
from receptionist.session_runtime import CALL_DIRECTION, SessionRuntime
from receptionist.transcript import TERMINAL

logger = logging.getLogger("receptionist.call_log")

START_METHOD: Final = "calls.start_call_log"
END_METHOD: Final = "calls.end_call_log"
MAX_START_ATTEMPTS: Final = 3
START_RETRY_S: Final = 1.0  # a pause before the next logical start attempt
START_WAIT_S: Final = 3.0  # how long the end waits for a start still in flight
COMPLETED_REASONS: Final = frozenset({"guest_hangup", "staff_hangup", "max_duration"})
DROP_AUDIT: Final = {"ticket_id": "call_log.ticket_dropped", "staff_user": "call_log.staff_dropped"}
# The fields dropped in each fallback body, in order (S1-4c F1, item B): the full body first.
FALLBACK_DROPS: Final[tuple[tuple[str, ...], ...]] = (
    (),
    ("ticket_id",),
    ("staff_user",),
    ("ticket_id", "staff_user"),
)


def fallback_bodies(params: dict[str, Any]) -> list[tuple[tuple[str, ...], dict[str, Any]]]:
    """The bodies a policy refusal is retried with, in order: the full body, then without the
    ticket, then with the ticket but without the receiver, then without both. A drop only applies
    to a field the body has, and a body equal to an earlier one is not sent again. Each entry is
    the fields it drops and the body."""
    out: list[tuple[tuple[str, ...], dict[str, Any]]] = []
    for drop in FALLBACK_DROPS:
        if not all(field in params for field in drop):
            continue
        body = {key: value for key, value in params.items() if key not in drop}
        if any(body == earlier for _drop, earlier in out):
            continue
        out.append((drop, body))
    return out


class CallLogNotConfirmed(RuntimeError):
    """The end is not confirmed yet: the finalizer retries it. The message is fixed."""

    def __init__(self) -> None:
        super().__init__("call log end not confirmed")


def _no_audit(name: str) -> None:
    del name


def _no_reason() -> str | None:
    return None


def _no_time() -> datetime | None:
    return None


def _no_flag() -> None:
    return None


class CallLogWriter:
    """The call log of one call: started at connect, ended once at the true end."""

    def __init__(
        self,
        trusted: FrappeClient,
        runtime: SessionRuntime,
        *,
        call_key: str,
        clock: Clock = utc_now,
        audit: Callable[[str], None] = _no_audit,
        end_reason: Callable[[], str | None] = _no_reason,
        staff_user: Callable[[], str | None] = _no_reason,
        ended_at: Callable[[], datetime | None] = _no_time,
        flag_evidence: Callable[[], None] = _no_flag,
    ) -> None:
        self._trusted = trusted
        self._runtime = runtime
        self._start_key = f"start-{call_key}"
        self._end_key = f"end-{call_key}"
        self._clock = clock
        self._audit = audit
        self._end_reason = end_reason
        self._staff_user = staff_user
        self._ended_at = ended_at  # the transcript's instant of the transition into ended
        self._flag_evidence = flag_evidence
        self._connected_at: datetime | None = None  # set once by start()
        self._start_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._params: dict[str, Any] | None = None  # built once: every retry sends it
        self._bodies: list[tuple[tuple[str, ...], dict[str, Any]]] = []  # fallback_bodies
        self._body_at = 0  # the index of the body the last send used (kept across retries)
        self._audited_drops: set[str] = set()
        self._state = "pending"  # pending | ended | refused | lost | skipped

    @property
    def state(self) -> str:
        return self._state

    @property
    def end_params(self) -> dict[str, Any] | None:
        """The end body, built once and sent on every retry; None before the first send."""
        return dict(self._params) if self._params is not None else None

    def __repr__(self) -> str:
        return f"CallLogWriter(state={self._state})"

    def start(self) -> None:
        """The ``frappe.call_log_start`` effect: records the connect time and starts the write as a
        tracked task. Skipped unless the runtime's session is active."""
        if self._connected_at is not None or self._runtime.state != "active":
            return
        self._connected_at = self._clock()
        params = {"direction": CALL_DIRECTION, "started_at": self._connected_at.isoformat()}
        self._start_task = asyncio.ensure_future(self._start_attempts(params))

    async def _start_attempts(self, params: dict[str, Any]) -> None:
        for attempt in range(MAX_START_ATTEMPTS):
            try:
                outcome: CallOutcome | None = await self._trusted.call(
                    START_METHOD, params, idempotency_key=self._start_key, max_attempts=1
                )
            except Exception as exc:
                logger.warning("call log start not confirmed (%s)", type(exc).__name__)
                outcome = None
            if outcome is not None:
                if outcome.succeeded:
                    self._audit("call_log.started")
                    return
                if not (outcome.status in UNCERTAIN_STATUSES or outcome.retryable):
                    self._audit("call_log.start_refused")
                    return
            if attempt + 1 < MAX_START_ATTEMPTS:
                await asyncio.sleep(START_RETRY_S)
        self._audit("call_log.start_lost")  # the end repairs a lost start (started_at)

    async def _await_start(self) -> None:
        task = self._start_task
        if task is not None and not task.done():
            await asyncio.wait({task}, timeout=START_WAIT_S)

    async def end(self, *, disconnected: bool) -> None:
        """The ``frappe.call_log_end`` effect: one end, retried by the finalizer until confirmed.
        Raises :class:`CallLogNotConfirmed` only while the answer is uncertain."""
        async with self._lock:
            if self._state != "pending":
                return
            if not self._may_end():
                self._skip()
                return
            await self._send(disconnected=disconnected)

    async def end_at_shutdown(self, *, disconnected: bool, again: bool = False) -> bool:
        """One attempt if the end is still pending. Never raises. True: not confirmed, and still
        pending for the second try ``again`` announces."""
        try:
            async with self._lock:
                if self._state != "pending":
                    return False
                if not self._may_end():
                    self._skip()
                    return False
                await self._send(disconnected=disconnected)
        except CallLogNotConfirmed:
            if again:
                return True
            self._state = "lost"
            self._audit("call_log.end_lost")
        except Exception as exc:
            self._state = "lost"
            logger.warning("call log not ended at shutdown (%s)", type(exc).__name__)
            self._audit("call_log.end_lost")
        return False

    def _may_end(self) -> bool:
        # No end without a connect, and none once the session is ended (the server would refuse).
        return self._connected_at is not None and self._runtime.state == "active"

    def _skip(self) -> None:
        # Connected, but the session is already gone: nothing can be written, nothing is retried.
        if self._connected_at is not None:
            self._state = "skipped"
            self._audit("call_log.end_skipped")

    async def _send(self, *, disconnected: bool) -> None:
        await self._await_start()
        if self._params is None:
            try:
                self._params = self._build(disconnected=disconnected)
            except Exception as exc:  # the body is built from fixed fields: a bug, not a retry
                logger.warning("call log body not built (%s)", type(exc).__name__)
                self._state = "lost"
                self._audit("call_log.end_lost")
                return
            self._bodies = fallback_bodies(self._params)
            self._body_at = 0
        outcome = await self._attempt()
        while outcome.code == "policy_refused" and self._body_at + 1 < len(self._bodies):
            # The refusal wrote nothing, so the same key carries the end in the next body.
            self._body_at += 1
            drop, body = self._bodies[self._body_at]
            self._params = body
            for field in drop:
                if field not in self._audited_drops:
                    self._audited_drops.add(field)
                    self._audit(DROP_AUDIT[field])
            outcome = await self._attempt()
        self._settle(outcome)

    async def _attempt(self) -> CallOutcome:
        try:
            return await self._trusted.call(
                END_METHOD, dict(self._params or {}), idempotency_key=self._end_key, max_attempts=1
            )
        except Exception as exc:
            self._audit("call_log.end_retry")
            logger.warning("call log end failed (%s)", type(exc).__name__)
            raise CallLogNotConfirmed() from exc

    def _settle(self, outcome: CallOutcome) -> None:
        if outcome.succeeded:
            self._state = "ended"
            self._audit("call_log.ended")
            return
        if outcome.code in TERMINAL:
            self._state = "lost"
            self._audit("call_log.session_gone")
            return
        if outcome.status in UNCERTAIN_STATUSES or outcome.retryable:
            self._audit("call_log.end_retry")
            raise CallLogNotConfirmed()
        self._state = "refused"
        self._audit("call_log.end_refused")

    def _build(self, *, disconnected: bool) -> dict[str, Any]:
        self._flag()  # before the summary is frozen: an unconfirmed completion is flagged first
        frozen = self._runtime.freeze_outcome(disconnected=disconnected)  # never raises
        reason = self._end_reason()
        connected = self._connected_at
        if connected is None:  # _may_end checked it
            raise RuntimeError("call log body built before connect")
        ended = max(self._ended_at() or self._clock(), connected)
        params: dict[str, Any] = {
            "started_at": connected.isoformat(),
            "ended_at": ended.isoformat(),
            "status": "Completed" if reason in COMPLETED_REASONS else "Failed",
            "outcome": frozen.outcome,
            "summary": frozen.summary,
        }
        tickets = self._runtime.evidence.tickets
        if tickets:
            params["ticket_id"] = tickets[-1]
        staff = self._staff_user()
        if staff:
            params["staff_user"] = staff
        return params

    def _flag(self) -> None:
        try:
            self._flag_evidence()
        except Exception as exc:  # the flag never stops the log or end_session
            logger.warning("handoff evidence not flagged (%s)", type(exc).__name__)
            self._audit("call_log.evidence_failed")
