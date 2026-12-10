"""The per-call ``AI Session`` lifecycle held by the trusted runtime (docs/12 §1.4). Not a tool.

- On job start :meth:`SessionRuntime.start` calls ``session.start_session`` with the
  trusted-runtime client (the only principal allowed to start one) and binds the returned
  credential, as a :class:`Secret`, to the :class:`SessionContext` the conversational client
  shares; that client then sends it as ``X-AI-Session``. A lost response is recovered by replaying
  with the same key: the server issues a fresh credential and invalidates the lost one (OC-2, S3),
  so only the credential actually received is ever used.
- On close :meth:`SessionRuntime.close` first writes the call log (``calls.log_call``, CALL-01)
  and then calls ``session.end_session``, both with the trusted-runtime client and the outcome
  derived from :class:`SessionEvidence` — the outcomes of the runtime's own calls — never from
  model text. ``log_call`` needs the still-bound session, so it runs before ``end_session``; a
  failure of ``log_call`` (refusal, error, timeout or exception) never prevents ``end_session``.
  The context is then final: no header is sent again, and the runtime never starts a
  replacement session (a new call starts a new job).

The call-log summary (:meth:`SessionEvidence.summary`) is built only from structured evidence:
the outcome, how the call ended, whether verification was established (``yes``: a validated
completion was adopted; ``unknown``: a completion was sent or answered but its result was not
adopted or is still open; ``no``: none, or only definite refusals), the last handoff status, the
number of tickets created, and per business method the count of each envelope status; with a
configured voice provider (INF-01) also that provider and model name. It never
contains model or caller text, a transcript, identifiers (ticket, appointment, contact or session
IDs), contact references, verification codes, challenge IDs, credentials or confirmation tokens.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final, Literal

from receptionist.booking import TRUSTED_RUNTIME_PRINCIPAL, Clock, _timestamp, utc_now
from receptionist.config import VoiceInfo
from receptionist.contract import (
    ERROR_STATUSES,
    HANDOFF_STATUSES,
    UNCERTAIN_STATUSES,
    CallOutcome,
    SessionChannel,
    SessionOutcome,
    settles,
)
from receptionist.frappe_client import FrappeClient, new_idempotency_key
from receptionist.secrets import Secret

logger = logging.getLogger("receptionist.session")

START_METHOD: Final = "session.start_session"
END_METHOD: Final = "session.end_session"
LOG_METHOD: Final = "calls.log_call"
HANDOFF_COMPLETE_METHOD: Final = "handoff.complete"  # HANDOFF-01: the only `transferred` writer
VERIFY_COMPLETE_METHOD: Final = "verification.complete_verification"
CALL_DIRECTION: Final = "inbound"  # the caller reached the receptionist (browser channel)
CALL_SUMMARY_MAX: Final = 2000  # call-01 api/calls.py: `summary: text(1, 2000)`
TICKET_ID_MAX: Final = 140  # call-01 api/calls.py: `ticket_id: text(1, 140)`
EXTERNAL_REF_MAX: Final = 140  # docs/12 §1.4: external_session_ref 1-140 characters
MAX_START_ATTEMPTS: Final = 3  # logical attempts, each with the client's own transport retry

HANDOFF_METHODS: Final = frozenset({"ticket.create_ticket", "ticket.escalate"})
BOOKING_WRITES: Final = frozenset({"booking.book", "booking.reschedule", "booking.cancel"})
PROFILE_METHODS: Final = frozenset({"customer.get_my_profile", "customer.update_profile_field"})
BUSINESS_METHODS: Final = (
    HANDOFF_METHODS
    | BOOKING_WRITES
    | PROFILE_METHODS
    | {"kb.search_kb", "booking.find_slots", "booking.get_my_appointments"}
)


# An open write (opened by `SessionEvidence.begin` before its first send) is closed only by
# `contract.settles` (see SETTLING_CODES there), or by a definite non-settling answer to its first
# send; non-settling answers to a retry of an ambiguous operation leave it open.


class SessionEvidence:
    """What the conversational client's calls actually did, for the session outcome (docs/12 §2
    ``end_session``: "derive outcome from evidence"). Model text is never an input.

    Precedence: a committed ticket or escalation (staff follow-up) → ``escalated``; else a write
    whose outcome is still open → ``unknown``; else a business call that failed or a KB search
    without an answer → ``unresolved``; else a committed booking change or a KB answer →
    ``resolved_by_ai``; else ``abandoned`` when the caller left, otherwise ``unknown``.
    """

    def __init__(self) -> None:
        self.handed_off = False
        self.resolved = False
        self.unresolved = False
        # A `complete_verification` envelope reported success. NOT proof of verification: the
        # runtime adopts only a reply that passes its validation (`SessionContext.ever_verified`).
        self.verified = False
        self._completions: set[str | None] = set()  # completion keys without a final answer
        self._completions_ambiguous: set[str | None] = set()
        self.human_took_over = False  # a `handoff.complete` committed (HANDOFF-01)
        self.handoff_diverged = False  # committed, but the staff member was gone when it settled
        self.handoff_unconfirmed = False  # a completion was sent and never confirmed
        self.handoff_status: str | None = None  # the last escalation's server-reported status
        self.tickets: list[str] = []  # ticket IDs the server returned for this session's writes
        # Writes whose last outcome is uncertain, by logical operation: (method, idempotency key). A
        # committed write with another key never settles them.
        self._open: set[tuple[str, str | None]] = set()
        # Open operations with an attempt that may have landed and no settling answer yet.
        self._ambiguous: set[tuple[str, str | None]] = set()
        self._settled: set[tuple[str, str | None]] = set()  # closed by a settling response
        self._counts: Counter[tuple[str, str]] = Counter()  # (method, envelope status)

    def begin(self, method: str, idempotency_key: str | None) -> None:
        """A keyed call is about to be sent: its operation is open from now until a response
        that settles it. A call that never returns (cancellation, an exception) stays open."""
        if method == VERIFY_COMPLETE_METHOD:
            if idempotency_key in self._completions:
                self._completions_ambiguous.add(idempotency_key)
            self._completions.add(idempotency_key)
            return
        if method not in BUSINESS_METHODS:
            return
        operation = (method, idempotency_key)
        if operation in self._open:
            self._ambiguous.add(operation)  # the earlier send never produced a settling answer
        self._open.add(operation)
        self._settled.discard(operation)

    def observe(self, outcome: CallOutcome) -> None:
        method = outcome.method
        if method == VERIFY_COMPLETE_METHOD:
            self._observe_completion(outcome)
            return
        if method == HANDOFF_COMPLETE_METHOD:
            # Only a committed completion is a transfer; a refused or uncertain one is counted
            # and nothing more (the call stays with the AI and is never reported as transferred).
            self._counts[(method, outcome.status)] += 1
            if (
                outcome.status == "committed"
                and outcome.data.get("handoff_status") == "transferred"
            ):
                self.handed_off = True
                self.human_took_over = True
                self._handoff(outcome.data)
            return
        if method not in BUSINESS_METHODS:
            return
        operation = (method, outcome.idempotency_key)
        self._counts[(method, outcome.status)] += 1
        if outcome.idempotency_key is not None and operation in self._settled:
            # A late reply (of any class) of an overlapping send of a write that is already
            # settled changes nothing; only `begin` for a new send may reopen it. (Unkeyed calls
            # have no operation identity and are never "settled".)
            return
        if method in HANDOFF_METHODS and outcome.succeeded:
            self._handoff(outcome.data)
        if outcome.status in UNCERTAIN_STATUSES:
            self._open.add(operation)
            self._ambiguous.add(operation)
            return
        if settles(outcome):
            self._open.discard(operation)
            self._ambiguous.discard(operation)
            if outcome.idempotency_key is not None:
                self._settled.add(operation)
        elif operation in self._ambiguous:
            # A refusal of a retry says nothing about the attempt that may have landed: the
            # operation stays open and the refusal is no sticky failure of the call.
            return
        else:
            # A definite answer to the first send (a local `session_ended` refusal included, which
            # was never sent): the operation did not run.
            self._open.discard(operation)
        if outcome.status in ERROR_STATUSES:
            if outcome.code not in ("session_ended", "session_expired"):
                self.unresolved = True
        elif method in HANDOFF_METHODS:
            self.handed_off = True
        elif method in BOOKING_WRITES or method in PROFILE_METHODS:
            self.resolved = True
        elif method == "kb.search_kb":
            items = outcome.data.get("items")
            if isinstance(items, list) and items:
                self.resolved = True
            else:
                self.unresolved = True

    def _observe_completion(self, outcome: CallOutcome) -> None:
        # Verification evidence only (never part of the outcome, the counts or the flags): the
        # completion is open from its send until a final answer; a refusal that does not settle,
        # after an attempt that may have landed, leaves it open (the rule of every keyed write).
        key = outcome.idempotency_key
        if outcome.succeeded:
            self.verified = True
        if outcome.status in UNCERTAIN_STATUSES:
            self._completions.add(key)
            self._completions_ambiguous.add(key)
        elif outcome.succeeded or settles(outcome) or key not in self._completions_ambiguous:
            self._completions.discard(key)
            self._completions_ambiguous.discard(key)

    def verification(self, *, adopted: bool) -> Literal["yes", "no", "unknown"]:
        """``yes`` only when a validated completion was adopted for the session (``adopted``,
        from ``SessionContext.ever_verified``); ``unknown`` when a completion was reported
        successful but not adopted (a malformed reply) or its outcome is still open (lost,
        cancelled, or refused only after an earlier attempt); ``no`` otherwise."""
        if adopted:
            return "yes"
        return "unknown" if self.verified or self._completions else "no"

    def handoff_report(self) -> dict[str, Any]:
        """The handoff fields of the measured usage (I4): the last server-reported status (``none``
        when no status the server defines was seen) and whether a human took over."""
        status = self.handoff_status if self.handoff_status in HANDOFF_STATUSES else None
        return {"handoff_status": status or "none", "human_took_over": self.human_took_over}

    def diverged(self) -> None:
        """A ``handoff.complete`` committed on the server, but the human was no longer in the call
        when it settled: the worker does not claim a transfer (the AI resumed with the caller).
        The server's ticket may still say ``transferred``; the contract has no method to reopen
        it, so the divergence is only recorded here, in the call summary."""
        self.human_took_over = False
        self.handoff_diverged = True
        self.handoff_status = "requested"

    def unconfirmed(self) -> None:
        """A ``handoff.complete`` was sent and its result never confirmed (the attempts of a grant
        ran out or the grant expired, or the call ended first): the worker claims no transfer."""
        self.handoff_unconfirmed = True

    def _handoff(self, data: dict[str, Any]) -> None:
        ticket_id = data.get("ticket_id")
        if isinstance(ticket_id, str) and 1 <= len(ticket_id.strip()) <= TICKET_ID_MAX:
            ticket_id = ticket_id.strip()
            if ticket_id in self.tickets:
                self.tickets.remove(ticket_id)
            self.tickets.append(ticket_id)  # the most recent last
        status = data.get("handoff_status")
        if isinstance(status, str) and status in HANDOFF_STATUSES:  # a list is not hashable
            self.handoff_status = status

    def summary(
        self,
        outcome: SessionOutcome,
        *,
        disconnected: bool,
        verified: bool = False,
        voice: VoiceInfo | None = None,
    ) -> str:
        """The call-log summary: fixed sentences over structured evidence only (see the module
        docstring for exactly what is and is never included). ``voice`` is the configured
        provider and model that served the call (INF-01; configuration, never a secret)."""
        ended_by = _ended_by(disconnected=disconnected, transferred=self.human_took_over)
        requests = "; ".join(
            f"{method} {status} x{count}"
            for (method, status), count in sorted(self._counts.items())
        )
        text = " ".join(
            (
                "AI receptionist call (structured summary, no transcript).",
                *((f"Voice: {voice.provider} {voice.model}.",) if voice is not None else ()),
                f"Outcome: {outcome}.",
                f"Ended by: {ended_by}.",
                f"Caller verified: {self.verification(adopted=verified)}.",
                f"Handoff: {self.handoff_status or 'none'}.",
                *((HANDOFF_DIVERGENCE_TEXT,) if self.handoff_diverged else ()),
                *((HANDOFF_UNCONFIRMED_TEXT,) if self.handoff_unconfirmed else ()),
                f"Tickets: {len(self.tickets)}.",
                f"Requests: {requests or 'none'}.",
            )
        )
        return text[:CALL_SUMMARY_MAX]

    def outcome(self, *, disconnected: bool) -> SessionOutcome:
        if self.handed_off:
            return "escalated"
        if self._open:
            return "unknown"
        if self.unresolved:
            return "unresolved"
        if self.resolved:
            return "resolved_by_ai"
        return "abandoned" if disconnected else "unknown"

    def __repr__(self) -> str:
        return (
            f"SessionEvidence(handed_off={self.handed_off}, resolved={self.resolved}, "
            f"unresolved={self.unresolved}, open={sorted(m for m, _ in self._open)})"
        )


def _ended_by(*, disconnected: bool, transferred: bool) -> str:
    if transferred and not disconnected:
        return "completed human handoff"
    return "caller disconnect" if disconnected else "call close"


HANDOFF_UNCONFIRMED_TEXT: Final = (
    "Handoff unconfirmed: a completion was sent but its result was not confirmed."
)
HANDOFF_DIVERGENCE_TEXT: Final = (
    "Handoff divergence: the server recorded a completed transfer but the staff member was "
    "no longer in the call; the AI resumed."
)

RuntimeState = Literal["new", "active", "ended"]


class SessionRuntime:
    """Starts, holds and ends one call's ``AI Session`` (trusted runtime only)."""

    def __init__(
        self,
        conversational: FrappeClient,
        trusted: FrappeClient,
        *,
        external_session_ref: str,
        channel: SessionChannel = "browser",
        clock: Clock = utc_now,
        voice: VoiceInfo | None = None,
    ) -> None:
        if trusted.principal != TRUSTED_RUNTIME_PRINCIPAL:
            raise ValueError("sessions are started by the trusted-runtime principal")
        if conversational.principal == TRUSTED_RUNTIME_PRINCIPAL:
            raise ValueError("the conversational client must not use the trusted principal")
        if trusted.session is not conversational.session:
            raise ValueError("the trusted-runtime client must share the conversation's session")
        ref = external_session_ref.strip()
        if not 1 <= len(ref) <= EXTERNAL_REF_MAX:
            raise ValueError("external session reference must be 1-140 characters")
        self._conversational = conversational
        self._trusted = trusted
        self._params: dict[str, str] = {"channel": channel, "external_session_ref": ref}
        self._start_key = new_idempotency_key()  # one logical start per runtime
        self._log_key = new_idempotency_key()  # one logical call log per runtime (CALL-01)
        self._clock = clock
        self._voice = voice
        self._state: RuntimeState = "new"
        self.evidence = SessionEvidence()
        conversational.add_send_observer(self.evidence.begin)
        conversational.add_observer(self.evidence.observe)
        trusted.add_send_observer(self.evidence.begin)
        trusted.add_observer(self.evidence.observe)  # verification completion only
        self.session_id: str | None = None
        self.expires_at: datetime | None = None
        self.started_at: datetime | None = None
        self.final_outcome: SessionOutcome | None = None
        self.call_log: CallOutcome | None = None  # the `log_call` outcome, if one was sent

    @property
    def state(self) -> RuntimeState:
        if self._state == "active" and self._trusted.session.ended:
            return "ended"  # the server ended or expired it
        return self._state

    async def start(self) -> bool:
        """Start the session once. A lost response is replayed with the same key; the fresh
        credential the replay returns is the only one bound. Never starts a second session."""
        if self._state != "new":
            return False
        self._state = "active"
        for _ in range(MAX_START_ATTEMPTS):
            outcome = await self._trusted.call(
                START_METHOD, self._params, idempotency_key=self._start_key
            )
            if outcome.succeeded and self._adopt(outcome):
                return True
            if not (
                outcome.succeeded
                or outcome.status in UNCERTAIN_STATUSES
                or (outcome.status in ERROR_STATUSES and outcome.retryable)
            ):
                break
        # No usable session: the conversation runs without one and every session-bound tool is
        # refused client-side (`session_ended`); nothing is ever sent without a session.
        self._trusted.session.end()
        self._state = "ended"
        return False

    def _adopt(self, outcome: CallOutcome) -> bool:
        token = outcome.data.get("session_token")
        session_id = outcome.data.get("session_id")
        expires_at = _timestamp(outcome.data.get("expires_at"))
        if not isinstance(token, Secret) or not isinstance(session_id, str) or expires_at is None:
            return False
        name, dot, secret = token.reveal().partition(".")
        if name != session_id or not dot or not secret:
            return False
        self._trusted.session.set(token)  # anonymous: no verification
        self.session_id = session_id
        self.expires_at = expires_at
        self.started_at = self._clock()
        return True

    async def close(
        self, *, disconnected: bool = False, usage: Mapping[str, Any] | None = None
    ) -> SessionOutcome:
        """Write the call log, then end the session, with the evidence-derived outcome.
        Idempotent: the call log and ``end_session`` are attempted at most once per runtime.

        Every termination path ends here: a normal close, the caller's disconnect (the job's
        shutdown callback), an error or timeout (the outcome is then ``unknown`` or
        ``unresolved``) and a completed handoff (``escalated``). When the session is already
        ended (start failed, or the server ended or expired it), nothing is sent: the server
        would refuse both calls (401 ``session_expired``).

        ``usage`` (I4) is the SDK's measured operating metrics. It rides on ``end_session`` with the
        handoff evidence; a refusal of that object (``invalid_request``, also an older server that
        does not know the field) never costs the session its end: ``end_session`` is then sent again
        without it."""
        if self.final_outcome is not None:
            return self.final_outcome
        outcome = self.evidence.outcome(disconnected=disconnected)
        self.final_outcome = outcome
        session = self._trusted.session
        try:
            if self._state == "active" and not session.ended:
                try:
                    await self._log_call(outcome, disconnected=disconnected)
                except Exception as error:  # never blocks end_session
                    logger.warning(
                        "call log failed; ending the session anyway",
                        extra={"error_type": type(error).__name__},
                    )
                if not session.ended:
                    await self._end(outcome, usage)
        finally:
            session.end()  # whatever the server answered, the credential is never used again
            self._state = "ended"
        return outcome

    async def _end(self, outcome: SessionOutcome, usage: Mapping[str, Any] | None) -> None:
        """``session.end_session``: the outcome, plus the measured usage (I4) when there is any."""
        if usage is None:
            await self._trusted.call(END_METHOD, {"outcome": outcome})
            return
        payload = {**usage, **self.evidence.handoff_report()}
        result = await self._trusted.call(END_METHOD, {"outcome": outcome, "usage": payload})
        if (
            not result.succeeded
            and result.code == "invalid_request"
            and not self._trusted.session.ended
        ):
            # The usage object was refused (or this server predates it): end the call anyway.
            await self._trusted.call(END_METHOD, {"outcome": outcome})

    async def _log_call(self, outcome: SessionOutcome, *, disconnected: bool) -> None:
        """``calls.log_call`` once per runtime (one key; the client retries a lost response with
        the same key, so the server replays instead of writing twice). ``ticket_id`` is the most
        recent ticket the server returned for this session's ticket writes; if the server
        refuses it as out of scope (an escalated ticket created in an earlier session), the log
        is written without a ticket under a new key (the refusal wrote nothing)."""
        if self.started_at is None:
            return
        started = self.started_at
        ended = max(self._clock(), started)
        params: dict[str, str] = {
            "direction": CALL_DIRECTION,
            "started_at": started.isoformat(),
            "ended_at": ended.isoformat(),
            "summary": self.evidence.summary(
                outcome,
                disconnected=disconnected,
                verified=self._trusted.session.ever_verified,
                voice=self._voice,
            ),
            "outcome": outcome,
        }
        ticket_id = self.evidence.tickets[-1] if self.evidence.tickets else None
        if ticket_id is not None:
            params["ticket_id"] = ticket_id
        result = await self._trusted.call(LOG_METHOD, params, idempotency_key=self._log_key)
        if ticket_id is not None and result.code == "policy_refused":
            del params["ticket_id"]
            result = await self._trusted.call(
                LOG_METHOD, params, idempotency_key=new_idempotency_key()
            )
        self.call_log = result

    def __repr__(self) -> str:
        return f"SessionRuntime(state={self.state!r}, outcome={self.final_outcome!r})"
