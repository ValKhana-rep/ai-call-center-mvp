"""Booking tools and the runtime confirmation component (docs/12 §2, §3 OC-21; docs/04).

Two separate paths share one per-session :class:`ProposalStore`:

- :class:`BookingTools` — the model-facing logic behind the ``find_slots``, ``propose_booking``,
  ``book``, ``reschedule`` and ``cancel`` function tools. The model supplies business arguments
  only; the credential, ``X-AI-Session`` and the idempotency key come from the runtime, and the
  confirmation token issued by ``propose_booking`` is held here and never shown to the model.
- :class:`RuntimeConfirmation` — **not a tool.** The trusted UI/harness calls it to record the
  customer's explicit choice; it calls ``booking.confirm_booking_choice`` with the separate
  trusted-runtime credential (``ai-trusted-runtime``). Model text never counts as confirmation.

``book``/``reschedule``/``cancel`` are sent only when the runtime holds a confirmation recorded
through that path for exactly the same action and business fields; the server re-checks the
binding (session, contact, action, slot/target/version, expiry, single use) and stays
authoritative.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import Any, Final, Literal

from receptionist.contract import (
    BOOKING_ACTIONS,
    ERROR_STATUSES,
    UNCERTAIN_STATUSES,
    BookingAction,
    CallOutcome,
    dump_tool_result,
    settles,
    tool_result,
)
from receptionist.frappe_client import FrappeClient
from receptionist.secrets import Secret
from receptionist.service_catalogue import TREATMENT_CODES
from receptionist.tools import KeyLedger

TRUSTED_RUNTIME_PRINCIPAL: Final = "ai-trusted-runtime"
ID_MAX: Final = 140  # docs/12 §2: IDs are opaque strings of 1-140 chars
REASON_MAX: Final = 500  # docs/12 §2: reason 500 chars
VERSION_MAX: Final = 64  # book-03-3 api/booking.py `version_field`: at most 64 characters
# Request fields NOT bound into the confirmation (book-03-3 `booking.proposed_cancel` hashes the
# appointment and version only): the cancel reason is taken from the cancel call itself.
UNBOUND_FIELDS: Final = frozenset({"reason"})
SUMMARY_MAX: Final = 500  # assumption: bounded display summary
SLOT_LIMIT: Final = 10  # at most this many slots are read out to the model
APPOINTMENT_LIST_LIMIT: Final = 20  # server page limit for get_my_appointments
logger = logging.getLogger("receptionist.booking")

ZONE_LOG_MAX: Final = 64  # a server-supplied zone name is capped before it is logged


def _loggable_zone(zone: str) -> str:
    """At most ``ZONE_LOG_MAX`` printable characters of a name the server sent."""
    return "".join(ch for ch in zone[:ZONE_LOG_MAX] if ch.isprintable())


LOCAL_DATE_RE: Final = re.compile(r"\d{4}-\d{2}-\d{2}")

EXECUTE_METHODS: Final[dict[str, str]] = {
    "book": "booking.book",
    "reschedule": "booking.reschedule",
    "cancel": "booking.cancel",
}

PROPOSAL_MESSAGE: Final = (
    "Nothing is booked or changed yet. Read the summary to the caller and ask them to confirm it "
    "on their screen. Only after that confirmation, call the matching action with exactly these "
    "details. If the caller wants something else, propose again."
)
UNVERIFIED_SLOTS_MESSAGE: Final = (
    "Availability only. The caller is not verified: you may share these times, but booking one "
    "needs verification first."
)

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(UTC)


def _text(value: object, max_len: int) -> str | None:
    """Stripped text of 1..max_len chars, else ``None``."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if 1 <= len(value) <= max_len else None


def _given(value: object) -> bool:
    return value is not None and not (isinstance(value, str) and not value.strip())


def _timestamp(value: object) -> datetime | None:
    """An RFC3339 timestamp with offset, else ``None``."""
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _bound(request: dict[str, str]) -> dict[str, str]:
    """The request fields the server binds into the confirmation (never the cancel reason)."""
    return {name: value for name, value in request.items() if name not in UNBOUND_FIELDS}


def _refusal(code: str) -> str:
    return dump_tool_result(tool_result(CallOutcome(method="", status="rejected", code=code)))


def _unconfirmed(outcome: CallOutcome) -> CallOutcome:
    # A success envelope with unusable data: the write may have happened, so the outcome stays
    # open (never success, never "nothing written").
    return replace(outcome, status="unknown", data={})


# --- runtime-held proposal state ------------------------------------------------------------


@dataclass(eq=False, repr=False)
class _Proposal:
    ref: str  # runtime-local handle for the UI; not the server's confirmation token
    action: BookingAction
    request: dict[str, str]  # the execute request's business fields, exactly
    confirmation_token: Secret
    display_summary: str
    expires_at: datetime
    confirmed: bool = False
    # Reserved BEFORE the first execute call is sent. Once any attempt may have reached the server
    # (pending/unknown, transport failure, malformed answer, cancellation) it is kept - proposal,
    # request and key - until a response settles that operation (`contract.settles`); a later
    # refusal that does not settle it never releases it. Cleared by a retryable refusal only of
    # the first send (nothing can have executed then).
    in_flight: bool = False
    executing: bool = False  # an execute call is awaiting its response right now
    # Serializes the customer's answers: a decline and an approval cannot both take effect.
    answering: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    def __repr__(self) -> str:
        return f"_Proposal(action={self.action!r}, confirmed={self.confirmed})"


@dataclass(frozen=True)
class ChoiceView:
    """What the confirmation UI shows the customer. Carries no confirmation token."""

    ref: str
    action: BookingAction
    display_summary: str
    expires_at: datetime


ChoiceResult = Literal[
    "confirmed",  # recorded by the server for exactly this proposal
    "declined",  # the customer said no; the proposal is dropped
    "superseded",  # the UI's proposal is no longer the current one
    "expired",
    "not_verified",
    "rejected",  # the server refused; a new proposal is needed
    "failed",  # retryable failure; the same choice may be recorded again
    "unknown",  # outcome not confirmed; the unkeyed confirmation may be recorded again
]


# What the recovery seed may say about this call's bookings (S1-4c F2): "made" when an action
# committed, "unsettled" when one was sent and is not proven unexecuted (committed or not), else
# "none".
BookingRecord = Literal["none", "made", "unsettled"]


class ProposalStore:
    """At most one outstanding proposal per session; a new proposal supersedes the previous one
    (a changed choice always needs a new proposal and a new confirmation)."""

    def __init__(self) -> None:
        self._current: _Proposal | None = None
        self.generation = 0
        # An action committed in this session. Kept after its proposal is discarded (S1-4c F2).
        self._made = False

    def current(self) -> _Proposal | None:
        return self._current

    def begin(self) -> int:
        """A new proposal request starts: a reply to an older one is stale from now on."""
        self.generation += 1
        return self.generation

    def replace(self, proposal: _Proposal) -> None:
        self._current = proposal

    def discard(self, proposal: _Proposal) -> None:
        if self._current is proposal:
            self._current = None

    def mark_made(self) -> None:
        """An action committed on the server (its answer carried the booking)."""
        self._made = True

    def record(self) -> BookingRecord:
        """What this session's bookings may be (S1-4c F2). Raises if the store cannot be read: the
        caller treats that as unsettled."""
        current = self.current()
        if current is not None and current.in_flight:
            return "unsettled"
        return "made" if self._made else "none"

    def __repr__(self) -> str:
        return f"ProposalStore(current={self._current!r})"


# --- model-facing tools ---------------------------------------------------------------------


def _slots_data(data: dict[str, Any]) -> dict[str, Any] | None:
    """Availability only: an explicit allow-list, so nothing else the server sends (customer or
    booking details) can reach the model."""
    items = data.get("slots")
    if not isinstance(items, list):
        return None
    slots: list[dict[str, str]] = []
    for item in items[:SLOT_LIMIT]:
        if not isinstance(item, dict):
            return None
        slot_id = _text(item.get("slot_id"), ID_MAX)
        starts, ends = _timestamp(item.get("starts_at")), _timestamp(item.get("ends_at"))
        if slot_id is None or starts is None or ends is None:
            return None
        slot = {"slot_id": slot_id, "starts_at": starts.isoformat(), "ends_at": ends.isoformat()}
        resource_id = _text(item.get("resource_id"), ID_MAX)
        if resource_id is not None:
            slot["resource_id"] = resource_id
        slots.append(slot)
    projected: dict[str, Any] = {"slots": slots}
    timezone = _text(data.get("timezone"), 64)
    if timezone is not None:
        projected["timezone"] = timezone
    return projected


def _appointment_data(data: dict[str, Any]) -> dict[str, Any] | None:
    """``book``/``reschedule``/``cancel`` result: appointment ID, times, state and version only.
    ``customer_id``, calendar IDs and other server fields are not passed to the model."""
    appointment_id = _text(data.get("appointment_id"), ID_MAX)
    version = _text(data.get("version"), ID_MAX)
    if appointment_id is None or version is None:
        return None
    projected: dict[str, Any] = {"appointment_id": appointment_id, "version": version}
    for name in ("starts_at", "ends_at"):
        stamp = _timestamp(data.get(name))
        if stamp is not None:
            projected[name] = stamp.isoformat()
    state = _text(data.get("status"), ID_MAX)
    if state is not None:
        projected["appointment_status"] = state
    if "cancelled_at" in data:
        projected["cancelled"] = _timestamp(data.get("cancelled_at")) is not None
    return projected


def _appointments_data(data: dict[str, Any]) -> dict[str, Any] | None:
    """Caller's own upcoming open appointments: allow-listed fields only."""
    items = data.get("appointments")
    truncated = data.get("truncated")
    if not isinstance(items, list) or not isinstance(truncated, bool):
        return None
    appointments: list[dict[str, str | None]] = []
    for item in items[:APPOINTMENT_LIST_LIMIT]:
        if not isinstance(item, dict):
            return None
        appointment_id = _text(item.get("appointment_id"), ID_MAX)
        starts = _timestamp(item.get("starts_at"))
        # A Desk-made appointment has no treatment code: null is valid, a malformed code is not.
        raw_code = item.get("service_code")
        service_code = None if raw_code is None else _text(raw_code, ID_MAX)
        version = _text(item.get("version"), VERSION_MAX)
        if (
            appointment_id is None
            or starts is None
            or version is None
            or (raw_code is not None and service_code is None)
        ):
            return None
        appointments.append(
            {
                "appointment_id": appointment_id,
                "starts_at": starts.isoformat(),
                "service_code": service_code,
                "version": version,
            }
        )
    return {
        "appointments": appointments,
        "truncated": truncated or len(items) > APPOINTMENT_LIST_LIMIT,
    }


class BookingTools:
    """Logic behind the booking function tools, one instance per session."""

    def __init__(
        self,
        client: FrappeClient,
        ledger: KeyLedger,
        store: ProposalStore,
        *,
        clock: Clock = utc_now,
        business_timezone: str | None = None,
    ) -> None:
        self._client = client
        self._ledger = ledger
        self._store = store
        self._clock = clock
        self._business_timezone = business_timezone

    def _verified(self) -> bool:
        return self._client.session.is_verified(self._clock())

    def _unverified(self) -> str:
        # Verification ends with the session; an ended session is reported as such.
        ended = self._client.session.ended
        return _refusal("session_ended" if ended else "booking_verification_required")

    async def find_slots(
        self, service_code: str, local_date: str, resource_id: str | None = None
    ) -> str:
        """Free slots (availability only). Anonymous sessions included (OC-21)."""
        code = _text(service_code, ID_MAX)
        day = local_date.strip() if isinstance(local_date, str) else ""
        # S3-1: only a catalogue treatment code is looked up; others never reach the server.
        if code not in TREATMENT_CODES or not LOCAL_DATE_RE.fullmatch(day):
            return _refusal("invalid_arguments")
        try:
            date.fromisoformat(day)
        except ValueError:
            return _refusal("invalid_arguments")
        params: dict[str, Any] = {"service_code": code, "local_date": day}
        if _given(resource_id):
            resource = _text(resource_id, ID_MAX)
            if resource is None:
                return _refusal("invalid_arguments")
            params["resource_id"] = resource
        outcome = await self._client.call("booking.find_slots", params)
        data = _slots_data(outcome.data) if outcome.succeeded else None
        if outcome.succeeded and data is None:
            outcome = replace(outcome, status="failed", code="invalid_response", data={})
        if data is not None:
            self._check_timezone(data.get("timezone"))
        result = tool_result(outcome, data)
        if data is not None and not self._verified():
            result["message"] = UNVERIFIED_SLOTS_MESSAGE
        return dump_tool_result(result)

    async def get_my_appointments(self, date_str: str | None = None) -> str:
        """List the verified caller's own upcoming open appointments."""
        params: dict[str, Any] = {}
        if _given(date_str):
            day = date_str.strip() if isinstance(date_str, str) else ""
            if not LOCAL_DATE_RE.fullmatch(day):
                return _refusal("invalid_arguments")
            try:
                date.fromisoformat(day)
            except ValueError:
                return _refusal("invalid_arguments")
            params["date"] = day
        if not self._verified():
            return self._unverified()
        outcome = await self._client.call("booking.get_my_appointments", params)
        data = _appointments_data(outcome.data) if outcome.succeeded else None
        if outcome.succeeded and data is None:
            outcome = replace(outcome, status="failed", code="invalid_response", data={})
        return dump_tool_result(tool_result(outcome, data))

    def _check_timezone(self, reported: object) -> None:
        """Slot times from the server stay authoritative; a zone name that differs from the
        configured business zone only earns a warning (zone names only, nothing else)."""
        if (
            isinstance(reported, str)
            and self._business_timezone is not None
            and reported != self._business_timezone
        ):
            logger.warning(
                "slot reply time zone %s differs from the configured business time zone %s",
                _loggable_zone(reported),
                self._business_timezone,
            )

    @staticmethod
    def _proposal_fields(
        action: str,
        slot_id: str | None,
        appointment_id: str | None,
        expected_version: str | None,
        reason: str | None,
    ) -> tuple[dict[str, str], dict[str, str]] | None:
        """(propose request fields, execute request fields) for a well-formed proposal."""
        given = {
            "slot_id": _given(slot_id),
            "appointment_id": _given(appointment_id),
            "expected_version": _given(expected_version),
            "reason": _given(reason),
        }
        needed = {
            "book": {"slot_id"},
            "reschedule": {"slot_id", "appointment_id", "expected_version"},
            "cancel": {"appointment_id", "expected_version", "reason"},
        }.get(action)
        if needed is None or {name for name, present in given.items() if present} != needed:
            return None
        values = {
            "slot_id": _text(slot_id, ID_MAX),
            "appointment_id": _text(appointment_id, ID_MAX),
            "expected_version": _text(expected_version, VERSION_MAX),
            "reason": _text(reason, REASON_MAX),
        }
        fields: dict[str, str] = {}
        for name in needed:
            value = values[name]
            if value is None:
                return None
            fields[name] = value
        if action == "book":
            execute = {"slot_id": fields["slot_id"]}
        elif action == "reschedule":
            execute = {
                "appointment_id": fields["appointment_id"],
                "new_slot_id": fields["slot_id"],
                "expected_version": fields["expected_version"],
            }
        else:
            execute = dict(fields)
        return {"action": action, **fields}, execute

    async def propose_booking(
        self,
        action: str,
        slot_id: str | None = None,
        appointment_id: str | None = None,
        expected_version: str | None = None,
        reason: str | None = None,
    ) -> str:
        """Ask the server for a confirmation of one exact choice. Needs current verification;
        an anonymous proposal is never sent (OC-21)."""
        if action not in BOOKING_ACTIONS:
            return _refusal("invalid_arguments")
        shaped = self._proposal_fields(action, slot_id, appointment_id, expected_version, reason)
        if shaped is None:
            return _refusal("invalid_arguments")
        if not self._verified():
            return self._unverified()
        params, execute = shaped
        current = self._store.current()
        if current is not None and current.in_flight:
            # An execute call's outcome is still open: keep its request, key and confirmation so
            # it can be replayed; a new proposal would replace them (mirrors verification).
            return dump_tool_result(
                tool_result(CallOutcome(method="booking.propose_booking", status="unknown"))
            )
        if current is not None:
            # A new proposal means the caller changed their mind: the earlier choice, confirmed
            # or not, no longer counts even if this proposal fails. An in-flight execute call
            # keeps its proposal so its retry can reuse the same key and confirmation.
            self._store.discard(current)
        method = "booking.propose_booking"
        ticket = self._store.begin()
        outcome = await self._client.call(
            method, params, idempotency_key=self._ledger.key_for(method, params)
        )
        confirmation_token = summary = expires_at = None
        if outcome.succeeded:
            token = outcome.data.get("confirmation_token")
            confirmation_token = token if isinstance(token, Secret) else None
            summary = _text(outcome.data.get("display_summary"), SUMMARY_MAX)
            expires_at = _timestamp(outcome.data.get("expires_at"))
            if (
                confirmation_token is None
                or outcome.data.get("action") != action
                or summary is None
                or expires_at is None
                or confirmation_token.reveal() in summary
            ):
                confirmation_token = None
                outcome = _unconfirmed(outcome)
        current = self._store.current()
        if self._store.generation != ticket or (current is not None and current.in_flight):
            # A newer proposal was started, or a booking was reserved, while this reply was on
            # the wire: a stale reply is never published over the newer state (this proposal's
            # confirmation is never used). It still settled ITS OWN key, so a well-formed
            # settling reply closes that key in the ledger (a late reply for an older key never
            # touches the current one).
            if settles(outcome):
                self._ledger.settle(method, params, outcome)
            return dump_tool_result(
                tool_result(CallOutcome(method="booking.propose_booking", status="unknown"))
            )
        self._ledger.settle(method, params, outcome)
        if confirmation_token is None or summary is None or expires_at is None:
            return dump_tool_result(tool_result(outcome))
        typed_action: BookingAction = params["action"]  # type: ignore[assignment]
        self._store.replace(
            _Proposal(
                ref=uuid.uuid4().hex,
                action=typed_action,
                request=execute,
                confirmation_token=confirmation_token,
                display_summary=summary,
                expires_at=expires_at,
            )
        )
        result = tool_result(
            outcome,
            {"action": action, "summary": summary, "expires_at": expires_at.isoformat()},
        )
        result["message"] = PROPOSAL_MESSAGE
        return dump_tool_result(result)

    async def _execute(self, action: BookingAction, request: dict[str, str]) -> str:
        if not self._verified():
            return self._unverified()
        proposal = self._store.current()
        if (
            proposal is None
            or proposal.action != action
            or _bound(proposal.request) != _bound(request)
            or not proposal.confirmed
            or (not proposal.in_flight and self._clock() >= proposal.expires_at)
        ):
            # Model text ("yes, book it") never substitutes for the runtime-recorded choice.
            return _refusal("confirmation_required")
        method = EXECUTE_METHODS[action]
        if proposal.executing:
            # The first call's response is still pending: never send a second one beside it.
            return dump_tool_result(tool_result(CallOutcome(method=method, status="unknown")))
        if proposal.in_flight:
            # A retry of an unconfirmed write repeats the original request exactly (same key).
            request = proposal.request
        else:
            proposal.request = request
        params = {**request, "confirmation_token": proposal.confirmation_token.reveal()}
        # Reserve before the first await: from here the proposal, request and key are kept
        # whatever happens to the call (an exception or cancellation leaves it uncertain).
        was_in_flight = proposal.in_flight  # an earlier attempt may have landed
        proposal.in_flight = proposal.executing = True
        try:
            outcome = await self._client.call(
                method, params, idempotency_key=self._ledger.key_for(method, params)
            )
        finally:
            proposal.executing = False
        data = _appointment_data(outcome.data) if outcome.succeeded else None
        if outcome.succeeded and data is None:
            outcome = _unconfirmed(outcome)
        if data is not None:
            self._store.mark_made()  # committed: its proposal is discarded below, the fact stays
        self._ledger.settle(method, params, outcome)
        if outcome.status in UNCERTAIN_STATUSES:
            # The write may have happened: keep the proposal so the retry reuses the same key
            # and confirmation and the server replays instead of booking twice.
            pass
        elif settles(outcome):
            # Committed (the confirmation is consumed) or proven not executed (a conflict): a new
            # proposal and a new confirmation are needed.
            self._store.discard(proposal)
        elif was_in_flight:
            # An earlier attempt may have landed and this refusal does not say what became of
            # it: the reservation (proposal, request, key) stays.
            pass
        elif outcome.status in ERROR_STATUSES and outcome.retryable:
            proposal.in_flight = False  # first send, retryable refusal: nothing executed
        else:
            self._store.discard(proposal)  # first send, finally refused (e.g. a rejected token)
        return dump_tool_result(tool_result(outcome, data))

    async def book(self, slot_id: str) -> str:
        slot = _text(slot_id, ID_MAX)
        if slot is None:
            return _refusal("invalid_arguments")
        return await self._execute("book", {"slot_id": slot})

    async def reschedule(self, appointment_id: str, new_slot_id: str, expected_version: str) -> str:
        appointment = _text(appointment_id, ID_MAX)
        slot = _text(new_slot_id, ID_MAX)
        version = _text(expected_version, VERSION_MAX)
        if appointment is None or slot is None or version is None:
            return _refusal("invalid_arguments")
        return await self._execute(
            "reschedule",
            {"appointment_id": appointment, "new_slot_id": slot, "expected_version": version},
        )

    async def cancel(self, appointment_id: str, expected_version: str, reason: str) -> str:
        appointment = _text(appointment_id, ID_MAX)
        version = _text(expected_version, VERSION_MAX)
        why = _text(reason, REASON_MAX)
        if appointment is None or version is None or why is None:
            return _refusal("invalid_arguments")
        return await self._execute(
            "cancel", {"appointment_id": appointment, "expected_version": version, "reason": why}
        )


# --- runtime confirmation component (never a model tool) -------------------------------------


class RuntimeConfirmation:
    """The trusted path that records the customer's explicit choice (docs/12 §2, docs/04).

    The confirmation UI (R6) or the test harness shows :meth:`pending` and calls :meth:`record`
    with the customer's answer. It uses the trusted-runtime principal's client, which shares the
    session with the conversational client; the conversational model has no handle on it.
    """

    def __init__(
        self,
        trusted: FrappeClient,
        store: ProposalStore,
        *,
        clock: Clock = utc_now,
    ) -> None:
        if trusted.principal != TRUSTED_RUNTIME_PRINCIPAL:
            raise ValueError("customer confirmation needs the trusted-runtime principal")
        self._trusted = trusted
        self._store = store
        self._clock = clock

    def pending(self) -> ChoiceView | None:
        """The proposal awaiting the customer's answer, if any (no confirmation token)."""
        proposal = self._store.current()
        if proposal is None or proposal.confirmed or self._clock() >= proposal.expires_at:
            return None
        return ChoiceView(
            proposal.ref, proposal.action, proposal.display_summary, proposal.expires_at
        )

    async def record(self, ref: str, *, approved: bool) -> ChoiceResult:
        """Record the customer's answer to the proposal the UI showed (``ref``)."""
        proposal = self._store.current()
        if proposal is None or proposal.ref != ref:
            return "superseded"
        async with proposal.answering:
            # A concurrent answer may have settled this proposal while this one waited.
            if self._store.current() is not proposal:
                return "superseded"
            return await self._record_locked(proposal, approved=approved)

    async def _record_locked(self, proposal: _Proposal, *, approved: bool) -> ChoiceResult:
        if proposal.confirmed:
            return "confirmed"
        if not approved:
            self._store.discard(proposal)
            return "declined"
        now = self._clock()
        if now >= proposal.expires_at:
            self._store.discard(proposal)
            return "expired"
        if not self._trusted.session.is_verified(now):
            return "not_verified"
        method = "booking.confirm_booking_choice"
        params: dict[str, Any] = {
            "confirmation_token": proposal.confirmation_token.reveal(),
            "approved": True,
        }
        outcome = await self._trusted.call(method, params)
        if self._store.current() is not proposal:
            # Replaced or dropped while this answer was in flight: the choice no longer applies.
            return "superseded"
        if outcome.succeeded:
            same = outcome.data.get("action") == proposal.action
            confirmed_at = _timestamp(outcome.data.get("confirmed_at"))
            expires_at = _timestamp(outcome.data.get("expires_at"))
            if not same or confirmed_at is None or expires_at is None:
                outcome = _unconfirmed(outcome)
            else:
                if expires_at is not None:
                    proposal.expires_at = min(proposal.expires_at, expires_at)
                proposal.confirmed = True
        if proposal.confirmed:
            return "confirmed"
        if outcome.status in UNCERTAIN_STATUSES:
            return "unknown"
        if outcome.retryable:
            return "failed"
        self._store.discard(proposal)
        return "rejected"

    def __repr__(self) -> str:
        return f"RuntimeConfirmation(principal={self._trusted.principal!r})"


class BookingRuntime:
    """Per-session wiring: the model-facing tools and (when a trusted-runtime client is given)
    the confirmation component, over one shared :class:`ProposalStore`."""

    def __init__(
        self,
        client: FrappeClient,
        ledger: KeyLedger,
        trusted: FrappeClient | None = None,
        *,
        clock: Clock = utc_now,
        business_timezone: str | None = None,
    ) -> None:
        if trusted is not None and trusted.session is not client.session:
            raise ValueError("the trusted-runtime client must share the conversation's session")
        self.store = ProposalStore()
        self.tools = BookingTools(
            client, ledger, self.store, clock=clock, business_timezone=business_timezone
        )
        self.confirmation = (
            RuntimeConfirmation(trusted, self.store, clock=clock) if trusted is not None else None
        )
