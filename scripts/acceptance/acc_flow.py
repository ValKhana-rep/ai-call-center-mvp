"""Shared steps for the live checks: the booking chain, state snapshots and outcome bookkeeping.

Every call here is a real published method on the host site (no mocks). The functions take the
client and settings, record each assertion on an ``Outcome`` and return what the next step needs,
or ``None`` after recording a failed check. Nothing here prints or stores a credential: session
tokens, confirmation tokens, verification codes and Idempotency-Keys stay in local variables, and
each one is also registered with ``Outcome.hold`` so the evidence writer's leak scan looks for it.

Keyed methods (``start_session``, ``complete_verification``, ``propose_booking``, ``book``) are sent
with a fresh ``uuid4`` Idempotency-Key through ``acc_client.new_key``; the client refuses a keyed
call without one.
"""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass, field
from typing import Any

from acc_client import AcceptanceClient, new_key
from acc_config import Credential, Settings
from acc_envelope import Envelope, mask_appointment_name
from acc_evidence import digest

API = "ai_call_center.api."
SESSION_START = API + "session.start_session"
VERIFY_CUSTOMER = API + "verification.verify_customer"
READ_CODE = API + "verification.list_test_messages"  # the simulated test inbox (BL-01)
COMPLETE_VERIFICATION = API + "verification.complete_verification"
FIND_SLOTS = API + "booking.find_slots"
PROPOSE = API + "booking.propose_booking"
CONFIRM = API + "booking.confirm_booking_choice"
BOOK = API + "booking.book"
PING = API + "ping"
CREATE_TICKET = API + "ticket.create_ticket"

SERVICE_CODE = "sunrise-sound-bath"  # S3-1 catalogue (service_catalogue.py)
RESOURCE_ID = "agent-pool"
DEFAULT_CONTACT = "jordan.lee@example.test"  # synthetic seed contact (docs/08 seed scenario)
EVENT_SUBJECT_LIKE = "Appointment with %"  # Event subject ERPNext writes (main test_book03_3_tools)

MIN_HELD_LENGTH = 16
EVENT_NAME_RE = re.compile(r"EV\d{5,}")  # frappe Event autoname "EV.#####"

APPOINTMENT_FIELDS = (
    "modified",
    "status",
    "scheduled_time",
    "ai_operation",
    "ai_last_operation",
    "calendar_event",
)
EVENT_FIELDS = ("modified", "starts_on", "status", "event_type")
# ``consumed_by_operation`` is what ``confirmations.consume`` sets with ``status = "consumed"``.
CONFIRMATION_FIELDS = (
    "status",
    "confirmed_at",
    "consumed_at",
    "consumed_by_operation",
    "revoked_at",
    "modified",
)
CHALLENGE_FIELDS = ("failed_attempts", "consumed_at", "outcome", "modified")
# ``AI Session`` fields an ``end_session`` (or any other write) would move.
SESSION_FIELDS = ("state", "ended_at", "outcome", "modified")


@dataclass
class Check:
    name: str
    passed: bool
    detail: str


@dataclass
class Outcome:
    """Assertions made so far. ``completed`` is set only when the whole flow ran to its end."""

    checks: list[Check] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    held: list[str] = field(default_factory=list)
    completed: bool = False
    # Exception type name when the run crashed, and the synthetic records it had created.
    crash: str = ""
    created: list[str] = field(default_factory=list)
    # The ``AI Session`` name returned by the most recent ``start_session`` (not a credential).
    last_session_id: str | None = None

    @property
    def passed(self) -> bool:
        return self.completed and bool(self.checks) and all(c.passed for c in self.checks)

    def check(self, name: str, passed: bool, detail: str) -> bool:
        self.checks.append(Check(name=name, passed=bool(passed), detail=detail))
        return bool(passed)

    def hold(self, value: str | None) -> None:
        """Register an in-memory secret so the evidence leak scan looks for it.

        Only values long enough to be unguessable are registered: a short numeric code would
        match innocent digits (a hash, a timestamp) and block a clean bundle. The code's field
        name is forbidden in evidence by the writer's token-shape rules instead.
        """
        if value and len(value) >= MIN_HELD_LENGTH:
            self.held.append(value)

    def note_created(self, appointment_id: object, event_id: object, slot_id: str) -> None:
        """Remember a committed booking (Appointment name masked, as docs/08 requires)."""
        if isinstance(appointment_id, str) and appointment_id:
            event = "unknown"
            if isinstance(event_id, str) and event_id:
                # Anything but a native Event name could carry a customer name.
                known = EVENT_NAME_RE.fullmatch(event_id)
                event = event_id if known else "<redacted-event>"
            self.created.append(
                f"{mask_appointment_name(appointment_id)} event={event} booked_at={slot_id}"
            )

    def failed(self) -> list[str]:
        return [c.name for c in self.checks if not c.passed]


def need(
    outcome: Outcome, name: str, envelope: Envelope, key: str, *, secret: bool = False
) -> str | None:
    """Return a non-empty string from the envelope data, or record a failed check."""
    value = envelope.data.get(key)
    ok = envelope.succeeded and isinstance(value, str) and bool(value)
    outcome.check(name, ok, envelope.summary())
    if not (ok and isinstance(value, str)):
        return None
    if secret:
        outcome.hold(value)
    return value


def start_session(
    client: AcceptanceClient, trusted: Credential, outcome: Outcome, ref: str
) -> str | None:
    """``start_session`` (trusted runtime, keyed). Returns the anonymous session credential."""
    started = client.call(
        SESSION_START,
        http_method="POST",
        principal=trusted,
        idempotency_key=new_key(),
        params={"channel": "simulated", "external_session_ref": ref},
    )
    session_id = started.data.get("session_id")
    outcome.last_session_id = session_id if isinstance(session_id, str) and session_id else None
    return need(
        outcome, "start_session returns a session credential", started, "session_token", secret=True
    )


def challenge_for(
    client: AcceptanceClient,
    receptionist: Credential,
    outcome: Outcome,
    session_token: str,
    contact_ref: str,
) -> str | None:
    """``verify_customer`` (receptionist, bound session). Returns the challenge id."""
    challenge = client.call(
        VERIFY_CUSTOMER,
        http_method="POST",
        principal=receptionist,
        session_token=session_token,
        params={"contact_ref": contact_ref},
    )
    return need(outcome, "verify_customer issues a challenge", challenge, "challenge_id")


def code_from_inbox(outcome: Outcome, inbox: Envelope, challenge_id: str) -> str | None:
    """The code of ``challenge_id`` among the pending simulated messages, or a failed check."""
    messages = inbox.data.get("messages")
    code = next(
        (
            m.get("code")
            for m in (messages if isinstance(messages, list) else [])
            if isinstance(m, dict) and m.get("challenge_id") == challenge_id
        ),
        None,
    )
    ok = inbox.succeeded and isinstance(code, str) and bool(code)
    outcome.check("the test inbox holds the code", ok, inbox.summary())
    return str(code) if ok else None


def verified_session(
    client: AcceptanceClient,
    settings: Settings,
    outcome: Outcome,
    *,
    contact_ref: str,
    ref: str,
) -> str | None:
    """Open a session and verify the synthetic contact. Returns the rotated session credential."""
    trusted = settings.credential("trusted_runtime")
    receptionist = settings.credential("receptionist")
    session_token = start_session(client, trusted, outcome, ref)
    if session_token is None:
        return None
    challenge_id = challenge_for(client, receptionist, outcome, session_token, contact_ref)
    if challenge_id is None:
        return None
    inbox = client.call(READ_CODE, http_method="POST", principal=settings.credential("test_inbox"))
    verification_token = code_from_inbox(outcome, inbox, challenge_id)
    if verification_token is None:
        return None
    verified = client.call(
        COMPLETE_VERIFICATION,
        http_method="POST",
        principal=trusted,
        idempotency_key=new_key(),
        params={"challenge_id": challenge_id, "verification_token": verification_token},
    )
    return need(
        outcome, "complete_verification rotates the session", verified, "session_token", secret=True
    )


def pick_slot(
    client: AcceptanceClient,
    receptionist: Credential,
    outcome: Outcome,
    session_token: str,
    *,
    local_date: str,
    slot_index: int,
) -> str | None:
    """``find_slots`` and choose one free slot. Returns its ``slot_id``."""
    slots = client.call(
        FIND_SLOTS,
        http_method="GET",
        principal=receptionist,
        session_token=session_token,
        params={"service_code": SERVICE_CODE, "local_date": local_date, "resource_id": RESOURCE_ID},
    )
    offers = slots.data.get("slots")
    free = [s for s in offers if isinstance(s, dict)] if isinstance(offers, list) else []
    chosen = free[slot_index].get("slot_id") if slot_index < len(free) else None
    ok = slots.succeeded and isinstance(chosen, str) and bool(chosen)
    outcome.check(
        "find_slots returns a free slot to book",
        ok,
        f"{len(free)} free slots" if slots.succeeded else slots.summary(),
    )
    return str(chosen) if ok else None


@dataclass(frozen=True)
class Proposal:
    confirmation_token: str
    operation_id: str


def propose(
    client: AcceptanceClient,
    receptionist: Credential,
    outcome: Outcome,
    session_token: str,
    slot_id: str,
) -> Proposal | None:
    """``propose_booking`` (receptionist, keyed). Returns the confirmation token and operation."""
    proposal = client.call(
        PROPOSE,
        http_method="POST",
        principal=receptionist,
        session_token=session_token,
        idempotency_key=new_key(),
        params={"action": "book", "slot_id": slot_id},
    )
    token = need(
        outcome,
        "propose_booking records a pending confirmation",
        proposal,
        "confirmation_token",
        secret=True,
    )
    if token is None:
        return None
    return Proposal(token, proposal.operation_id or "")


def confirm(
    client: AcceptanceClient,
    trusted: Credential,
    outcome: Outcome,
    session_token: str,
    confirmation_token: str,
) -> bool:
    """``confirm_booking_choice`` (trusted runtime): the customer's explicit assent."""
    assent = client.call(
        CONFIRM,
        http_method="POST",
        principal=trusted,
        session_token=session_token,
        params={"confirmation_token": confirmation_token, "approved": True},
    )
    return outcome.check(
        "confirm_booking_choice records the customer's assent", assent.succeeded, assent.summary()
    )


def confirmation_assented(confirmation: dict[str, Any] | None) -> tuple[bool, str]:
    """Whether the customer's assent PERSISTED, the way the product writes it.

    ``confirmations.record_confirmation`` (called from ``api/booking.py``
    ``confirm_booking_choice``) sets ``status = "confirmed"`` and ``confirmed_at``; nothing has
    consumed or revoked the row yet. A successful ``confirm_booking_choice`` envelope alone does not
    show that the row was written.
    """
    if confirmation is None:
        return False, "the confirmation could not be read back"
    status_ok = confirmation.get("status") == "confirmed"
    at_ok = bool(confirmation.get("confirmed_at"))
    open_ok = not (
        confirmation.get("consumed_at")
        or confirmation.get("consumed_by_operation")
        or confirmation.get("revoked_at")
    )
    return status_ok and at_ok and open_ok, (
        f"assent persisted (status confirmed, confirmed_at set): {status_ok and at_ok}; "
        f"not yet consumed or revoked: {open_ok}"
    )


def confirmation_consumed(
    confirmation: dict[str, Any] | None, operation_id: str | None
) -> tuple[bool, str]:
    """Whether a committed ``book`` consumed the confirmation the way the product does.

    ``confirmations.consume`` (``apps/ai_call_center/ai_call_center/confirmations.py``, called from
    ``api/booking.py`` ``_consume``) sets ``status = "consumed"``, ``consumed_at`` and
    ``consumed_by_operation`` (the booking operation) and leaves ``revoked_at`` empty.
    """
    if confirmation is None:
        return False, "the confirmation could not be read back"
    status_ok = confirmation.get("status") == "consumed"
    at_ok = bool(confirmation.get("consumed_at"))
    by_ok = bool(operation_id) and confirmation.get("consumed_by_operation") == operation_id
    revoked_ok = not confirmation.get("revoked_at")
    return status_ok and at_ok and by_ok and revoked_ok, (
        f"confirmation consumed by the booking operation: {status_ok and at_ok and by_ok}; "
        f"not revoked: {revoked_ok}"
    )


def slot_start(slot_id: str) -> str | None:
    """``slot-YYYYMMDD-HHMM[-<service>]`` -> the Event ``starts_on``, or ``None`` otherwise."""
    parts = slot_id.split("-", 3)  # a service code after the time may itself contain hyphens
    if len(parts) < 3 or parts[0] != "slot":
        return None
    try:
        start = datetime.datetime.strptime(parts[1] + parts[2], "%Y%m%d%H%M")
    except ValueError:
        return None
    return start.strftime("%Y-%m-%d %H:%M:%S")


# --- state reads (read-only identity) ---------------------------------------------------------


def row(
    client: AcceptanceClient,
    readback: Credential,
    doctype: str,
    filters: object,
    fields: tuple[str, ...],
) -> dict[str, Any] | None:
    """One record's chosen fields through ``frappe.client.get_value``; ``None`` if not found."""
    message = client.get_message(
        "frappe.client.get_value",
        {"doctype": doctype, "filters": filters, "fieldname": list(fields)},
        readback,
    )
    return dict(message) if isinstance(message, dict) and message else None


def event_scope(slot_id: str) -> dict[str, Any]:
    """Event filter for one slot: the subject ERPNext writes plus the slot's start time."""
    start = slot_start(slot_id)
    scope: dict[str, Any] = {"subject": ["like", EVENT_SUBJECT_LIKE]}
    if start is not None:
        scope["starts_on"] = start
    return scope


def contact_slot_scope(slot_id: str, contact_ref: str) -> dict[str, Any]:
    """Appointment filter for the synthetic contact and the slot, with NO status filter.

    ``booking.insert_appointment`` writes ``customer_email`` from the verified Contact's e-mail
    and ``scheduled_time`` from the slot, so this counts every Appointment of that contact in
    that slot whatever its status: an extra Closed or Cancelled one is counted too.
    """
    scope: dict[str, Any] = {"customer_email": contact_ref, "ai_resource": RESOURCE_ID}
    start = slot_start(slot_id)
    if start is not None:
        scope["scheduled_time"] = start
    return scope


@dataclass(frozen=True)
class Counts:
    """Counts that move when a booking is created, moved or duplicated."""

    appointments_for_operation: int
    appointments_for_contact_slot: int
    events_in_slot: int
    events_total: int
    open_for_resource: int

    def summary(self) -> str:
        return (
            f"appointments(op)={self.appointments_for_operation}"
            f" appointments(contact,slot,any status)={self.appointments_for_contact_slot}"
            f" events(slot)={self.events_in_slot}"
            f" events(total)={self.events_total} open={self.open_for_resource}"
        )


def read_counts(
    client: AcceptanceClient,
    readback: Credential,
    *,
    operation_id: str | None,
    slot_id: str,
    contact_ref: str,
) -> Counts:
    """Count with the same filters main uses: Appointment by ``ai_operation`` (as
    ``booking.insert_appointment`` sets it) and, across ALL statuses, by the synthetic contact and
    the slot; Event by subject and start time and in total (``test_book03_capacity`` compares
    ``frappe.db.count("Event")``); open per resource."""
    return Counts(
        appointments_for_operation=(
            client.get_count("Appointment", {"ai_operation": operation_id}, readback)
            if operation_id
            else -1
        ),
        appointments_for_contact_slot=client.get_count(
            "Appointment", contact_slot_scope(slot_id, contact_ref), readback
        ),
        events_in_slot=client.get_count("Event", event_scope(slot_id), readback),
        events_total=client.get_count("Event", {}, readback),
        open_for_resource=client.get_count(
            "Appointment", {"ai_resource": RESOURCE_ID, "status": "Open"}, readback
        ),
    )


@dataclass(frozen=True)
class RecordState:
    """Field values of the involved Appointment and Event, plus a hash for the evidence."""

    appointment: dict[str, Any]
    event: dict[str, Any]

    @property
    def fingerprint(self) -> str:
        return digest({"appointment": self.appointment, "event": self.event})


def read_record_state(
    client: AcceptanceClient, readback: Credential, *, appointment_id: str, event_id: str
) -> RecordState | None:
    """Snapshot ``modified`` and the booking fields of the Appointment and its Event."""
    appointment = row(client, readback, "Appointment", appointment_id, APPOINTMENT_FIELDS)
    event = row(client, readback, "Event", event_id, EVENT_FIELDS)
    if appointment is None or event is None:
        return None
    return RecordState(appointment=appointment, event=event)


def appointment_links(
    appointment: dict[str, Any], *, operation_id: str, event_id: str
) -> tuple[bool, str]:
    """Whether the persisted Appointment points at the returned Event and at the booking operation.

    Reads the fields ``booking.insert_appointment`` writes: ``ai_operation`` (the operation that
    created it, which is the ``operation_id`` of the envelope) and ``calendar_event`` (the Event the
    Appointment controller created). Reports which link is wrong without echoing any value.
    """
    to_operation = appointment.get("ai_operation") == operation_id
    to_event = appointment.get("calendar_event") == event_id
    return to_operation and to_event, (
        f"links to the booking operation: {to_operation}; links to the returned Event: {to_event}"
    )


def next_weekday(today: datetime.date | None = None) -> str:
    """A weekday after today for availability queries (any date inside the window works)."""
    day = (today or datetime.date.today()) + datetime.timedelta(days=1)
    while day.weekday() >= 5:
        day += datetime.timedelta(days=1)
    return day.isoformat()
