"""In-process contract fake of the ``ai_call_center`` tool API (docs/12 §1.2, §2, §2.1).

An ``httpx2.MockTransport`` handler that implements the FND-02 envelope, per-status HTTP mapping,
authentication, role check, field validation and the keyed journal (identity, fingerprint,
replay, conflict) as implemented on ``fnd-02-ai-boundary`` (``boundary.py``, ``journal.py``,
``api/__init__.py``, ``api/kb.py``, ``api/testonly.py``), plus the KB-TKT ticket rows and the
BOOK-03 booking rows of docs/12 §2 (slots with pooled capacity, `AI Confirmation` records bound
to session, contact and the exact choice, single use and expiry; OC-21), and the SEC-02b session
rows and SEC-02e verification rows as implemented on ``sec-02b-session-core`` /
``sec-02e-verification`` (``sessions.py``, ``api/session.py``, ``verification.py``,
``api/verification.py``; docs/12 §1.4, §1.5): real ``X-AI-Session`` binding (missing, unknown,
foreign or rotated credential → 401 ``unauthenticated``; ended or expired → 401
``session_expired``), the session name in the journal identity (OC-1), credential rotation and
lost-response reissue (OC-2, S3), the simulated trusted delivery channel (S2) and the failure
budget per contact reference across challenges and sessions (E2E-26). Table-driven: later slices
add a :class:`FakeMethod` row (and the literal :data:`ERRORS` already covers every §2.1 status).
It is a test double for the agent's client, not a substitute for the pinned-site Frappe tests.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx2

AI_RECEPTIONIST = "AI Receptionist"
AI_TRUSTED_RUNTIME = "AI Trusted Runtime"  # SEC-02a: role of the `ai-trusted-runtime` user
NO_SESSION = "none"  # journal identity of a request without a bound session (e.g. start_session)
RECEPTIONIST_USER = "ai-receptionist"  # site config `ai_call_center_receptionist_user`
# Session binding modes (SEC-02b `boundary.ai_method(session=...)`); "none": no binding at all.
REQUIRED, AI_REQUIRED, OPTIONAL, UNBOUND = "required", "ai_required", "optional", "none"
SESSION_CHANNELS = ("browser", "simulated")
SESSION_OUTCOMES = ("resolved_by_ai", "escalated", "unresolved", "abandoned", "unknown")
# Synthetic credential parts carry markers so leak tests can search for them.
SESSION_SECRET_PREFIX = "MARKER-session-secret-"
CHALLENGE_PREFIX = "MARKER-challenge-"
CORRELATION_RE_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-")

# Literal copy of docs/12 §2.1 (errors): code -> (HTTP status, envelope status, retryable).
ERRORS: dict[str, tuple[int, str, bool]] = {
    "invalid_request": (400, "rejected", False),
    "unauthenticated": (401, "rejected", False),
    "session_expired": (401, "rejected", False),
    "forbidden": (403, "rejected", False),
    "policy_refused": (403, "rejected", False),
    "not_found": (404, "rejected", False),
    "appointment_not_found": (404, "rejected", False),
    "appointment_in_past": (403, "rejected", False),
    "route_not_supported": (404, "rejected", False),
    "method_not_allowed": (405, "rejected", False),
    "idempotency_conflict": (409, "rejected", False),
    "operation_in_progress": (409, "rejected", True),
    "operation_failed": (422, "failed", False),
    "rate_limited": (429, "rejected", True),
    "internal_error": (500, "failed", True),
    "unavailable": (503, "failed", True),
    # BOOK-03 conflict rows (book-03-3 `booking.py` VersionConflict / SlotUnavailable).
    "slot_no_longer_available": (409, "rejected", True),
    "version_conflict": (409, "rejected", False),
    # HANDOFF-01 / S1-4c: `handoff.request_grant` for an escalation that is not join-eligible
    # (`call_not_live` in the server audit only; the response code is `conflict`).
    "conflict": (409, "rejected", False),
}


class Refusal(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# --- field parsers (boundary.text / integer / offset_cursor) ------------------------------------

Parser = Callable[[Any], Any]


@dataclass(frozen=True)
class FakeField:
    parse: Parser
    required: bool = False
    default: Any = None


def text(min_len: int, max_len: int, *, required: bool = True) -> FakeField:
    def parse(value: Any) -> str:
        if not isinstance(value, str) or not min_len <= len(value.strip()) <= max_len:
            raise Refusal("invalid_request")
        return value.strip()

    return FakeField(parse, required=required)


def slot_id_field(*, required: bool = True) -> FakeField:
    def parse(value: Any) -> str:
        # S3-1 grammar: slot-YYYYMMDD-HHMM-<service_code>; the old grammar (no code) is refused.
        if not isinstance(value, str) or not re.fullmatch(r"slot-\d{8}-\d{4}-[a-z0-9-]+", value):
            raise Refusal("invalid_request")
        try:
            datetime.strptime(value[:18], "slot-%Y%m%d-%H%M")  # "slot-" + 8 + "-" + 4 characters
        except ValueError:
            raise Refusal("invalid_request") from None
        if value[19:] not in SERVICE_CODES:
            raise Refusal("invalid_request")  # service_code_unknown
        return value

    return FakeField(parse, required=required)


def choice(*values: str, strip: bool = False, required: bool = True) -> FakeField:
    def parse(value: Any) -> str:
        # kb-tkt-2 `api/ticket.py` `choice` strips before matching (`strip=True`).
        if strip and isinstance(value, str):
            value = value.strip()
        if value not in values:
            raise Refusal("invalid_request")
        return str(value)

    return FakeField(parse, required=required)


def integer(low: int, high: int, default: int) -> FakeField:
    def parse(value: Any) -> int:
        try:
            number = int(value)
        except TypeError, ValueError:
            raise Refusal("invalid_request") from None
        if isinstance(value, bool) or not low <= number <= high:
            raise Refusal("invalid_request")
        return number

    return FakeField(parse, default=default)


DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def local_date(*, required: bool = True) -> FakeField:
    def parse(value: Any) -> date:
        if not isinstance(value, str) or not DATE_RE.fullmatch(value):
            raise Refusal("invalid_request")
        try:
            return date.fromisoformat(value)
        except ValueError:
            raise Refusal("invalid_request") from None

    return FakeField(parse, required=required)


def true_only() -> FakeField:
    def parse(value: Any) -> bool:
        if value is not True:
            raise Refusal("invalid_request")
        return True

    return FakeField(parse, required=True)


def boolean_field() -> FakeField:
    """A strict JSON boolean (the server's `_boolean`): a string or a number is refused."""

    def parse(value: Any) -> bool:
        if not isinstance(value, bool):
            raise Refusal("invalid_request")
        return value

    return FakeField(parse, required=True)


def whole_field(low: int, high: int, *, required: bool = True) -> FakeField:
    """A whole number in [low, high] (the server's `integer_field`): a bool is never a number."""

    def parse(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise Refusal("invalid_request")
        return value

    return FakeField(parse, required=required)


def encode_cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(json.dumps({"o": offset}).encode()).decode()


def offset_cursor() -> FakeField:
    def parse(value: Any) -> int:
        try:
            offset = json.loads(base64.urlsafe_b64decode(str(value).encode()).decode())["o"]
        except ValueError, KeyError, TypeError:
            raise Refusal("invalid_request") from None
        if not isinstance(offset, int) or not 0 <= offset <= 100_000:
            raise Refusal("invalid_request")
        return offset

    return FakeField(parse, default=0)


# --- site state ---------------------------------------------------------------------------------


@dataclass
class Principal:
    user: str
    api_secret: str = field(repr=False)
    roles: tuple[str, ...]


@dataclass
class Article:
    article_id: str
    title: str
    content: str
    status: str = "Published"
    # OC-14 (KB-1): the approved-content hash matches the current title and content.
    approved: bool = True
    published_on: str = "2026-11-01T09:00:00-05:00"
    modified: str = "2026-11-01T09:00:00-05:00"


@dataclass
class FakeSessionState:
    """Server-side ``AI Session`` state behind an ``X-AI-Session`` credential (SEC-02b).

    ``contact`` is the Contact bound while verified; ``verified`` is whether that verification
    is still current (an expired verification keeps the binding but is no longer sufficient).
    The session binds to its service user (the conversational principal) and its ``owner`` (the
    trusted runtime that started it); seeded sessions use the default principals.
    """

    contact: str | None = None
    verified: bool = False
    name: str = ""  # empty for seeded sessions: derived from the credential
    service_user: str = RECEPTIONIST_USER
    owner: str = "ai-trusted-runtime"
    state: str = "anonymous"  # anonymous | verified | ended
    expires_at: datetime | None = None
    verification_expires_at: datetime | None = None
    external_session_ref: str | None = None
    outcome: str | None = None
    ended_at: datetime | None = None
    # Sliding idle windows (SEC-02b `session_idle_minutes`, SEC-02e `verification_idle_minutes`):
    # touched by every successful binding. None (seeded sessions) skips the idle check, exactly as
    # the server's `row.get("last_activity_at")` guard does.
    last_activity_at: datetime | None = None
    verified_at: datetime | None = None
    # S1-4c: committed `warm_transfer` escalations of this call (the server's `escalation_number`).
    warm_escalations: int = 0


@dataclass
class FakeChallenge:
    """`AI Verification Challenge` (SEC-02e). The fake keeps the code in clear; the server keeps a
    peppered HMAC only."""

    challenge_id: str
    session: str  # session name
    ref_hash: str  # the normalized contact reference (the budget key)
    contact: str | None
    code: str
    expires_at: datetime
    modified: datetime
    failed_attempts: int = 0
    outcome: str = "pending"  # pending | failed | verified
    consumed_at: datetime | None = None


@dataclass
class FakeTicket:
    ticket_id: str
    category: str
    issue: str
    summary: str
    priority: str
    customer: str | None  # linked Contact, None for an unlinked (anonymous) ticket
    team: str = "Front Desk"
    status: str = "Open"
    session: str | None = None  # `HD Ticket.ai_session`: the session that created it
    escalations: list[str] = field(default_factory=list)
    # HANDOFF-01: `HD Ticket.ai_handoff_status` and the session of the latest `ticket.escalate`
    # (the call a staff member joins, docs/12 §1.10 "Pending handoff and the call it belongs to").
    handoff_status: str | None = None
    escalation_session: str | None = None
    # S1-4c: `HD Ticket.acc_handoff_key` (the escalation that owns the ticket, `<call_key>:<n>`) and
    # the activation fields `calls.set_call_live` writes (`acc_call_live`, `acc_call_live_key`).
    acc_handoff_key: str | None = None
    acc_call_live: bool = False
    acc_call_live_key: str | None = None
    callback_details: tuple[str, str] | None = field(default=None, repr=False)  # S1-4c G1
    # Naive site-local `modified` (Frappe); the API's `version` is `str(modified)`.
    modified: datetime = field(default_factory=lambda: datetime(2026, 12, 1, 10, 0))

    @property
    def version(self) -> str:
        return str(self.modified)  # `api/ticket.py` `_ticket_data`: "version": str(row.modified)


@dataclass
class Operation:
    operation_id: str
    fingerprint: str
    status: str  # committed | pending | unknown | failed
    data: dict[str, Any]


@dataclass
class Recorded:
    method: str
    path: str
    headers: dict[str, str]
    params: dict[str, Any]
    status_code: int


@dataclass
class Call:
    """What a handler sees: the authenticated principal and the validated fields."""

    site: FakeSite
    principal: Principal
    fields: dict[str, Any]
    idempotency_key: str | None
    session_header: str | None
    session: FakeSessionState | None = None  # the bound session (binding done before dispatch)
    session_name: str | None = None


@dataclass
class Result:
    status: str
    data: dict[str, Any]
    operation_id: str | None = None
    http_status: int = 200


Handler = Callable[[Call], Result]


@dataclass(frozen=True)
class FakeMethod:
    """One published method: verb, roles, fields, keyed-ness and the handler (docs/12 §2.1)."""

    http_method: str
    roles: tuple[str, ...]
    fields: dict[str, FakeField]
    handler: Handler
    keyed: bool = False
    kind: str | None = None
    # Re-checked before any same-key replay (FND-02 per-method `recheck`, e.g. session validity):
    # raises a Refusal so an unauthorized replay never sees an operation ID or stored result.
    recheck: Callable[[Call], None] | None = None
    session: str = REQUIRED  # X-AI-Session binding mode (SEC-02b)
    # Journal identity's session for methods without a bound session (complete_verification:
    # the challenge's session, resolved and ownership-checked before the replay check).
    journal_session: Callable[[Call], str] | None = None
    fingerprint_fields: tuple[str, ...] | None = None  # None: every field
    response_only: tuple[str, ...] = ()  # never stored in the journal (credentials)
    # Credential-issuing replay of a committed operation (OC-2, S3): extra response fields.
    reissue: Callable[[Call, dict[str, Any]], dict[str, Any]] | None = None


def _ping(call: Call) -> Result:
    return Result("ok", {"service": "ai_call_center"})


def _search_kb(call: Call) -> Result:
    query = call.fields["query"].lower()
    limit = call.fields["limit"]
    offset = call.fields["cursor"]
    hits = [
        a
        for a in call.site.articles
        if a.status == "Published"
        and a.approved
        and (query in a.title.lower() or query in a.content.lower())
    ]
    page = hits[offset : offset + limit + 1]
    items = [
        {
            "article_id": a.article_id,
            "title": a.title,
            "excerpt": " ".join(a.content.split())[:280],
            "modified": a.modified,
            "published_on": a.published_on,
        }
        for a in page[:limit]
    ]
    return Result(
        "ok",
        {
            "items": items,
            "next_cursor": encode_cursor(offset + limit) if len(page) > limit else None,
            "as_of": "2026-12-01T10:00:00-05:00",
        },
    )


def _journal_probe(call: Call) -> Result:
    call.site.writes += 1
    note = f"NOTE-{call.site.writes:04d}"
    return Result("committed", {"note": note, "title": call.fields["title"]})


# --- tickets (docs/12 §2 `ticket.create_ticket` / `ticket.escalate`, OC-23) ----------------------

# kb-tkt-2 `ticket_rules.py` CATEGORIES and CATEGORY_DEFAULTS (tier 3: category -> team, priority).
# Every decision routes to Front Desk (expected-records.md section 1, C1).
# The keyword tiers (critical / sensitive / repeat terms) are not modelled.
# The caller never chooses priority or team.
TICKET_CATEGORIES = ("faq", "booking", "billing_complaint", "ambiguous", "sensitive")
ESCALATION = "escalation"  # internal category of a new `ticket.escalate` ticket
CATEGORY_DEFAULTS = {
    "faq": ("Front Desk", "Low"),
    "booking": ("Front Desk", "Medium"),
    "billing_complaint": ("Front Desk", "Medium"),
    "ambiguous": ("Front Desk", "Medium"),
    "sensitive": ("Front Desk", "High"),
    ESCALATION: ("Front Desk", "High"),
}
PRIORITIES = ("Low", "Medium", "High", "Urgent")
# `api/ticket.py` HANDOFF_STATUS (kb-tkt-2): requested for callback and warm_transfer, queued for
# message and transfer_simulated; never `transferred` (OC-8).
HANDOFF_BY_REQUEST_TYPE = {
    "callback": "requested",
    "message": "queued",
    "transfer_simulated": "queued",
    "warm_transfer": "requested",
}


def _session(call: Call) -> FakeSessionState:
    if call.session is None:
        raise Refusal("unauthenticated")  # SEC-02b `ai_session_required` (bound by dispatch)
    return call.session


def _new_ticket(
    call: Call, state: FakeSessionState, category: str, issue: str, summary: str
) -> FakeTicket:
    site = call.site
    team, priority = CATEGORY_DEFAULTS[category]
    ticket = FakeTicket(
        session=call.session_name,
        ticket_id=f"HD-{len(site.tickets) + 1:05d}",
        category=category,
        issue=issue,
        summary=summary,
        priority=priority,
        team=team,
        modified=site.next_ticket_modified(),
        # Verified caller: linked; anonymous or no longer verified: unlinked (OC-23).
        customer=state.contact if state.verified else None,
    )
    site.tickets.append(ticket)
    site.writes += 1
    return ticket


# --- request block (S3-1, `api/ticket.py` `request`; expected-records.md §2):
# `ticket.create_ticket` with a `request` object, category `booking` only. The server's outlet hours
# and today-or-later checks are not modelled here; the shape, catalogue codes and ranges are.
OUTLET_CODES = ("sorrel-and-sea-moss", "the-cascade", "firefly-beach-kitchen")
ROOM_CAPACITY = {
    "driftwood-studio": 1,
    "sea-grape-suite": 2,
    "mango-walk-villa": 5,
    "blue-mahoe-house": 8,
}
ROOM_CODES = tuple(ROOM_CAPACITY)
DINING_MAX_PARTY_SIZE = 12
ROOM_MAX_NIGHTS = 30
OFFSET_TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})")
DINING_KEYS = frozenset({"kind", "outlet", "time", "party_size"})
ROOM_STAY_KEYS = frozenset({"kind", "room_type", "check_in", "nights", "guests"})


def _whole(value: Any, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:  # bool is refused too
        raise Refusal("invalid_request")
    return value


def _request_block(value: Any) -> tuple[str, tuple[str, ...]]:
    """The fixed subject and the ``Label: value`` lines the server writes for a request."""
    if not isinstance(value, dict):
        raise Refusal("invalid_request")
    if value.get("kind") == "dining" and set(value) == DINING_KEYS:
        stamp = value["time"]
        if value["outlet"] not in OUTLET_CODES or not isinstance(stamp, str):
            raise Refusal("invalid_request")
        if not OFFSET_TIME_RE.fullmatch(stamp):
            raise Refusal("invalid_request")  # RFC3339 with an offset is required
        party = _whole(value["party_size"], 1, DINING_MAX_PARTY_SIZE)
        lines = (f"Outlet: {value['outlet']}", f"Time: {stamp}", f"Party size: {party}")
        return "Dining request", lines
    if value.get("kind") == "room_stay" and set(value) == ROOM_STAY_KEYS:
        room = value["room_type"]
        if room not in ROOM_CODES:
            raise Refusal("invalid_request")
        check_in = local_date().parse(value["check_in"])
        nights = _whole(value["nights"], 1, ROOM_MAX_NIGHTS)
        guests = _whole(value["guests"], 1, ROOM_CAPACITY[room])
        return "Room stay request", (
            f"Room type: {room}",
            f"Check-in: {check_in:%Y-%m-%d}",
            f"Nights: {nights}",
            f"Guests: {guests}",
        )
    raise Refusal("invalid_request")


def _request_field() -> FakeField:
    return FakeField(_request_block, required=False)


def _create_ticket(call: Call) -> Result:
    state = _session(call)
    request = call.fields.get("request")
    category, issue, summary = call.fields["category"], call.fields["issue"], call.fields["summary"]
    if request is not None:
        if category != "booking":
            raise Refusal("invalid_request")  # a request block is booking-category only
        summary, block = request
        issue = "\n".join((*block, issue))  # the block leads the description
    ticket = _new_ticket(call, state, category, issue, summary)
    data: dict[str, Any] = {
        "ticket_id": ticket.ticket_id,
        "status": ticket.status,
        "priority": ticket.priority,
        "team": ticket.team,
        "version": ticket.version,
    }
    return Result(call.site.write_status, data)


TICKET_CLOSED_STATUSES = ("Resolved", "Closed")  # HD Ticket status category `Resolved`


def _scoped_ticket(site: FakeSite, state: FakeSessionState | None, ticket_id: str) -> FakeTicket:
    """`api/ticket.py` `_scoped_ticket` (OC-23): no verified contact -> 403 `policy_refused`
    (`verification_required`), verification not current -> 403 `policy_refused`
    (`verification_expired`), both before any lookup; a missing ticket and another contact's
    ticket are the identical 404 `not_found`."""
    if state is None or not state.contact or not state.verified:
        raise Refusal("policy_refused")
    ticket = next((t for t in site.tickets if t.ticket_id == ticket_id), None)
    if ticket is None or ticket.customer != state.contact:
        raise Refusal("not_found")
    return ticket


def _escalate_recheck(call: Call) -> None:
    """`recheck_existing`: the same OC-23 check before a same-key replay is answered."""
    if call.fields["existing_ticket_id"] is not None:
        _scoped_ticket(call.site, call.session, call.fields["existing_ticket_id"])


def _escalate(call: Call) -> Result:
    site = call.site
    state = _session(call)
    request_type = call.fields["request_type"]
    existing_id = call.fields["existing_ticket_id"]
    if existing_id is not None:
        try:
            ticket = _scoped_ticket(site, state, existing_id)
            if ticket.status in TICKET_CLOSED_STATUSES:
                raise Refusal("policy_refused")  # ticket_not_open
        except Refusal:
            site.denials.append(("ticket.escalate", existing_id))  # durable denial row (P4)
            raise
        # Raised to at least the escalation decision, never lowered (`api/ticket.py`).
        ticket.priority = max(
            ticket.priority, CATEGORY_DEFAULTS[ESCALATION][1], key=PRIORITIES.index
        )
        ticket.modified = site.next_ticket_modified()
        site.writes += 1
    else:
        summary = call.fields["summary"]
        ticket = _new_ticket(call, state, ESCALATION, summary, summary)
    ticket.escalations.append(request_type)
    ticket.handoff_status = site.handoff_status or HANDOFF_BY_REQUEST_TYPE[request_type]
    ticket.escalation_session = call.session_name
    data: dict[str, Any] = {
        "ticket_id": ticket.ticket_id,
        "handoff_status": ticket.handoff_status,
    }
    if request_type == "warm_transfer":
        # `api/ticket.py` `_own_warm_transfer` and `staff_handoff.take_ownership`: this escalation
        # is
        # n, the call's committed live transfers plus one. The ticket is taken for `<call_key>:<n>`,
        # and a live activation of any other escalation is retired in the same write.
        state.warm_escalations += 1
        n = state.warm_escalations
        ticket.acc_handoff_key = f"{state.external_session_ref or ''}:{n}"
        if ticket.acc_call_live_key != ticket.acc_handoff_key:
            ticket.acc_call_live, ticket.acc_call_live_key = False, None
        data["n"] = n
        data["live_recipients"] = site.live_recipients
        # The operation's creation time (`api/ticket.py`): with the operation ID, the server's order
        # of escalations. Strictly increasing here, in the order the site commits them.
        data["operation_creation"] = site.next_operation_creation()
    if request_type == "callback":
        # `CB-<AI Operation name>` (`api/ticket.py`): the operation this call is journaled under.
        data["callback_ref"] = f"CB-{site.next_operation_id()}"
    return Result(site.write_status, data)


# --- booking (docs/12 §2 `booking.*`, §3 OC-4/OC-6/OC-21; owner decisions B1-B5) ---------------

TIMEZONE = "America/Jamaica"
LOCAL_TZ = timezone(timedelta(hours=-5), TIMEZONE)  # Jamaica keeps UTC-05:00 all year
CONFIRMATION_TTL = timedelta(minutes=5)  # docs/12 §2: confirmation tokens expire after 5 minutes
# S3-1 treatment codes (the server's `service_catalogue.SPA_SERVICES`, mirrored in receptionist)
SERVICE_CODES = frozenset(
    {
        "sunrise-sound-bath",
        "blue-mountain-coffee-scrub",
        "sea-moss-body-wrap",
        "bamboo-deep-tissue",
        "salt-and-cedar-ritual",
        "twilight-couples-massage",
    }
)
SERVICE_CODE = "sunrise-sound-bath"  # the treatment the synthetic fixtures book by default
RESOURCE_ID = "agent-pool"  # `booking.RESOURCE_ID`: the pooled resource (B1)
# Synthetic confirmation tokens carry a marker so leak tests can search for them.
CONFIRMATION_PREFIX = "MARKER-confirmation-"
BOOKING_ACTION_FIELDS = {
    "book": {"slot_id"},
    "reschedule": {"slot_id", "appointment_id", "expected_version"},
    "cancel": {"appointment_id", "expected_version", "reason"},
}


@dataclass
class FakeSlot:
    """A bookable slot with pooled capacity (B1: native pooled capacity, N agents per slot)."""

    slot_id: str
    service_code: str
    resource_id: str
    starts_at: datetime
    ends_at: datetime


@dataclass
class FakeAppointment:
    appointment_id: str
    slot_id: str
    customer: str  # the verified Contact; only ever from the server-side session
    version: str  # opaque `modified` value (docs/12 §2 `expected_version`)
    status: str = "Open"  # ERPNext Open/Unverified/Closed
    ai_cancelled_at: datetime | None = None  # OC-6
    cancel_reason: str | None = None
    calendar_event_id: str | None = None
    assigned_to: str | None = None  # agent/staff assignment: never set from request input
    desk_made: bool = False  # made in Desk without a treatment code: service_code is null


@dataclass
class FakeConfirmation:
    """`AI Confirmation`: bound to principal, session, contact, action and canonical hash."""

    confirmation_token: str
    principal: str
    session_ref: str
    contact: str
    action: str
    canonical_hash: str
    expires_at: datetime
    confirmed_at: datetime | None = None
    consumed_at: datetime | None = None
    confirmed_by: str | None = None
    revoked_at: datetime | None = None  # reissued, or the session lost its verification


def rfc3339(moment: datetime) -> str:
    return moment.astimezone(LOCAL_TZ).isoformat()


VERSION_FORMAT = "%Y-%m-%d %H:%M:%S.%f"  # `confirmations.VERSION_FORMAT` (Frappe `modified`)


def normalise_version(value: Any) -> str:
    """`confirmations.normalise_version`: a naive site-local timestamp, re-formatted with
    microseconds; offset-aware or unparsable values are 400 `invalid_request`."""
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        parsed = None
    if parsed is None or parsed.tzinfo is not None:
        raise Refusal("invalid_request")  # expected_version_invalid
    return parsed.strftime(VERSION_FORMAT)


def version_field(*, required: bool = True) -> FakeField:
    """`api/booking.py` `version_field`: at most 64 characters, then normalised."""

    def parse(value: Any) -> str:
        if not isinstance(value, str) or len(value) > 64:
            raise Refusal("invalid_request")
        return normalise_version(value)

    return FakeField(parse, required=required)


def booking_hash(
    action: str,
    *,
    slot_id: str | None = None,
    appointment_id: str | None = None,
    expected_version: str | None = None,
) -> str:
    """Canonical hash of one exact booking choice (FND-02 fingerprint definition, OC-22(vi)).

    As `booking.proposed_*`: book binds the slot, reschedule the slot, appointment and version,
    cancel the appointment and version only (the cancel `reason` is never bound). The server also
    hashes the service code and the slot's UTC times; with one service and slot IDs derived from
    the start time this is the same equivalence class."""
    return fingerprint(
        f"booking.{action}",
        {
            "slot_id": slot_id,
            "appointment_id": appointment_id,
            "expected_version": expected_version,
        },
    )


def _session_ref(call: Call) -> str:
    # The session's name: stable across credential rotation (docs/12 §1.4 OC-1).
    return call.session_name or ""


def _open(confirmation: FakeConfirmation) -> bool:
    return confirmation.consumed_at is None and confirmation.revoked_at is None


def _verified(call: Call, method: str) -> FakeSessionState:
    """`api/booking.py` `_verified_session`: every booking method except `find_slots`, on every
    call (a same-key replay included), needs current verification; otherwise 403
    `policy_refused`. A session that lost its verification has its outstanding confirmations
    revoked."""
    state = _session(call)
    if not state.verified or state.contact is None:
        if state.state == "verified":
            for confirmation in call.site.confirmations.values():
                if confirmation.session_ref == _session_ref(call) and _open(confirmation):
                    confirmation.revoked_at = call.site.now  # verification_lost
        call.site.denials.append((method, "unverified"))
        raise Refusal("policy_refused")
    return state


def _recheck_verified(call: Call) -> None:
    # The server runs `_verified_session` before the journal, so a replay without current
    # verification is the same 403 `policy_refused` (`api/booking.py:288-289`, `:402-403`).
    state = call.session
    if state is None or not state.verified or state.contact is None:
        raise Refusal("policy_refused")


def _require_capacity(site: FakeSite) -> None:
    # B3 (`booking.lock_capacity` / `require_available`): an empty pool is refused.
    if site.booking_capacity < 1:
        raise Refusal("policy_refused")  # booking_capacity_empty


def _offered_slot(site: FakeSite, slot_id: str) -> FakeSlot:
    # `booking.resolve_slot`: not on the configured grid, or past -> `slot_not_offered`.
    slot = site.slots.get(slot_id)
    if slot is None or slot.starts_at <= site.now:
        raise Refusal("slot_no_longer_available")
    return slot


def _free(site: FakeSite, slot: FakeSlot, *, exclude: str | None = None) -> int:
    taken = sum(
        1
        for a in site.appointments.values()
        if a.slot_id == slot.slot_id and a.status == "Open" and a.appointment_id != exclude
    )
    return site.booking_capacity - taken


def _require_free(site: FakeSite, slot: FakeSlot, *, exclude: str | None = None) -> None:
    if _free(site, slot, exclude=exclude) < 1:
        raise Refusal("slot_no_longer_available")  # slot_capacity_full


def _own_appointment(site: FakeSite, contact: str, appointment_id: str) -> FakeAppointment:
    appointment = site.appointments.get(appointment_id)
    # `booking.owned_appointment`: another customer's appointment is indistinguishable from a
    # missing one (404 `appointment_not_found`, no existence leak).
    if appointment is None or appointment.customer != contact:
        raise Refusal("appointment_not_found")
    if appointment.status != "Open":
        raise Refusal("policy_refused")  # `booking.require_open`: appointment_not_open
    # `booking.require_future`: at or before now (including one that has just started) is past.
    if site.slots[appointment.slot_id].starts_at <= site.now:
        raise Refusal("appointment_in_past")
    return appointment


def _check_version(appointment: FakeAppointment, expected_version: str) -> None:
    if normalise_version(appointment.version) != expected_version:
        raise Refusal("version_conflict")


def _slot_of(site: FakeSite, appointment: FakeAppointment) -> FakeSlot:
    return site.slots[appointment.slot_id]


def _summary(action: str, slot: FakeSlot) -> str:
    """`booking.summary`: action, service and local time only (no customer data)."""
    verb = {
        "book": "Book",
        "reschedule": "Move the appointment to",
        "cancel": "Cancel the appointment on",
    }
    start, end = slot.starts_at.astimezone(LOCAL_TZ), slot.ends_at.astimezone(LOCAL_TZ)
    return f"{verb[action]} {slot.service_code} {start:%Y-%m-%d %H:%M}-{end:%H:%M} ({TIMEZONE})"


def _find_slots(call: Call) -> Result:
    site = call.site
    _session(call)  # any active session, anonymous included (OC-21)
    fields = call.fields
    if fields["service_code"] not in SERVICE_CODES:
        raise Refusal("invalid_request")  # service_code_unknown
    if fields["resource_id"] not in (None, RESOURCE_ID):
        raise Refusal("invalid_request")  # resource_id_unknown
    slots = [
        slot
        for slot in site.slots.values()
        if slot.starts_at.astimezone(LOCAL_TZ).date() == fields["local_date"]
        and slot.service_code == fields["service_code"]
        and site.booking_capacity >= 1
        and slot.starts_at > site.now
        and _free(site, slot) >= 1
    ]
    # `find_slots`: the offer expires with the confirmation TTL.
    expires_at = rfc3339(site.now + CONFIRMATION_TTL)
    # Availability only: no customer, appointment or booking details of anyone.
    items = [
        {
            "slot_id": slot.slot_id,
            "service_code": slot.service_code,
            "resource_id": RESOURCE_ID,
            "starts_at": rfc3339(slot.starts_at),
            "ends_at": rfc3339(slot.ends_at),
            "expires_at": expires_at,
        }
        for slot in sorted(slots, key=lambda s: (s.starts_at, s.slot_id))
    ]
    return Result("ok", {"slots": items, "timezone": TIMEZONE})


def _get_my_appointments(call: Call) -> Result:
    site = call.site
    state = _verified(call, "booking.get_my_appointments")
    assert state.contact is not None
    day = call.fields.get("date")
    rows: list[tuple[datetime, FakeAppointment, FakeSlot]] = []
    for appointment in site.appointments.values():
        if appointment.customer != state.contact or appointment.status != "Open":
            continue
        slot = _slot_of(site, appointment)
        if slot.starts_at <= site.now:
            continue
        if day is not None and slot.starts_at.astimezone(LOCAL_TZ).date() != day:
            continue
        rows.append((slot.starts_at, appointment, slot))
    rows.sort(key=lambda item: (item[0], item[1].appointment_id))
    truncated = len(rows) > 20
    items = [
        {
            "appointment_id": appointment.appointment_id,
            "starts_at": rfc3339(slot.starts_at),
            "service_code": None if appointment.desk_made else slot.service_code,
            "version": appointment.version,
        }
        for _starts, appointment, slot in rows[:20]
    ]
    return Result("ok", {"appointments": items, "truncated": truncated})


def _propose_booking(call: Call) -> Result:
    site = call.site
    fields = call.fields
    action = fields["action"]
    present = {
        name
        for name in ("slot_id", "appointment_id", "expected_version", "reason")
        if fields[name] is not None
    }
    if present != BOOKING_ACTION_FIELDS[action]:
        raise Refusal("invalid_request")  # missing_field / unexpected_field (before verification)
    state = _verified(call, "booking.propose_booking")
    assert state.contact is not None
    if action == "book":
        slot = _offered_slot(site, fields["slot_id"])
        _require_capacity(site)
        _require_free(site, slot)
    else:
        appointment = _own_appointment(site, state.contact, fields["appointment_id"])
        _check_version(appointment, fields["expected_version"])
        if action == "cancel":
            slot = _slot_of(site, appointment)
        else:
            slot = _offered_slot(site, fields["slot_id"])
            if slot.slot_id == appointment.slot_id:
                raise Refusal("policy_refused")  # slot_unchanged
            _require_capacity(site)
            _require_free(site, slot, exclude=appointment.appointment_id)
    confirmation = FakeConfirmation(
        confirmation_token=f"{CONFIRMATION_PREFIX}{len(site.confirmations) + 1:04d}",
        principal=call.principal.user,
        session_ref=_session_ref(call),
        contact=state.contact,
        action=action,
        canonical_hash=booking_hash(
            action,
            slot_id=fields["slot_id"],
            appointment_id=fields["appointment_id"],
            expected_version=fields["expected_version"],
        ),
        expires_at=site.now + CONFIRMATION_TTL,
    )
    site.confirmations[confirmation.confirmation_token] = confirmation
    site.writes += 1
    return Result(
        "committed",
        {
            "confirmation_token": confirmation.confirmation_token,
            "action": action,
            "display_summary": _summary(action, slot),
            "expires_at": rfc3339(confirmation.expires_at),
        },
    )


def _reissue_booking(call: Call, data: dict[str, Any]) -> dict[str, Any]:
    # Simulate server reissue: revoke the prior matching token and issue a fresh one.
    for confirmation in call.site.confirmations.values():
        if (
            confirmation.session_ref == _session_ref(call)
            and confirmation.action == call.fields["action"]
            and _open(confirmation)
        ):
            confirmation.revoked_at = call.site.now  # confirmation_reissued
    return _propose_booking(call).data


def _confirm_booking_choice(call: Call) -> Result:
    """Trusted-runtime principal only (role check in METHODS): records the customer's choice
    (`confirmations.record_confirmation`)."""
    site = call.site
    state = _verified(call, "booking.confirm_booking_choice")
    confirmation = site.confirmations.get(call.fields["confirmation_token"])
    if (
        confirmation is None
        or confirmation.session_ref != _session_ref(call)
        or confirmation.contact != state.contact
    ):
        # `_bound`: unknown token, other session or contact -> one reason, 403 `policy_refused`.
        site.denials.append(("booking.confirm_booking_choice", "confirmation_not_found"))
        raise Refusal("policy_refused")
    if confirmation.principal == call.principal.user:
        raise Refusal("forbidden")  # confirmation_self_confirmation
    if not _open(confirmation) or site.now >= confirmation.expires_at:
        site.denials.append(("booking.confirm_booking_choice", "expired_or_consumed"))
        raise Refusal("policy_refused")
    if confirmation.confirmed_at is None:
        confirmation.confirmed_at = site.now
        confirmation.confirmed_by = call.principal.user
        site.writes += 1
    return Result(
        "ok",
        {
            "action": confirmation.action,
            "confirmed_at": rfc3339(confirmation.confirmed_at),
            "expires_at": rfc3339(confirmation.expires_at),
        },
    )


def _redeem(
    call: Call, method: str, state: FakeSessionState, action: str, **target: str | None
) -> FakeConfirmation:
    """`confirmations.consume`: confirmed, unexpired, open and bound to this principal, session,
    contact and exact action hash; every refusal is 403 `policy_refused`."""
    site = call.site
    confirmation = site.confirmations.get(call.fields["confirmation_token"])
    if (
        confirmation is None
        or confirmation.principal != call.principal.user
        or confirmation.session_ref != _session_ref(call)
        or confirmation.contact != state.contact
        or not _open(confirmation)
        or site.now >= confirmation.expires_at
        or confirmation.confirmed_at is None
        or confirmation.canonical_hash != booking_hash(action, **target)
    ):
        site.denials.append((method, "confirmation"))
        raise Refusal("policy_refused")
    return confirmation


def _appointment_result(site: FakeSite, appointment: FakeAppointment) -> dict[str, Any]:
    """`api/booking.py` `_appointment_result`."""
    slot = _slot_of(site, appointment)
    return {
        "appointment_id": appointment.appointment_id,
        "status": appointment.status,
        "starts_at": rfc3339(slot.starts_at),
        "ends_at": rfc3339(slot.ends_at),
        "version": appointment.version,
    }


def _book(call: Call) -> Result:
    site = call.site
    fields = call.fields
    state = _verified(call, "booking.book")
    assert state.contact is not None
    _require_capacity(site)  # the native capacity lock first; empty pool refused (B3)
    slot = _offered_slot(site, fields["slot_id"])
    confirmation = _redeem(call, "booking.book", state, "book", slot_id=fields["slot_id"])
    _require_free(site, slot)  # under the (serial) site lock
    number = len(site.appointments) + 1
    appointment = FakeAppointment(
        appointment_id=f"APP-{number:05d}",
        slot_id=slot.slot_id,
        customer=state.contact,
        version=site.next_version(),
        calendar_event_id=f"EV-{number:05d}",
    )
    site.appointments[appointment.appointment_id] = appointment
    confirmation.consumed_at = site.now  # single use, consumed with the accepted operation
    site.writes += 1
    return Result(
        site.write_status,
        {
            **_appointment_result(site, appointment),
            "customer_id": appointment.customer,
            "calendar_event_id": appointment.calendar_event_id,
        },
    )


def _reschedule(call: Call) -> Result:
    site = call.site
    fields = call.fields
    state = _verified(call, "booking.reschedule")
    assert state.contact is not None
    _require_capacity(site)
    appointment = _own_appointment(site, state.contact, fields["appointment_id"])
    _check_version(appointment, fields["expected_version"])
    slot = _offered_slot(site, fields["new_slot_id"])
    if slot.slot_id == appointment.slot_id:
        raise Refusal("policy_refused")  # slot_unchanged
    confirmation = _redeem(
        call,
        "booking.reschedule",
        state,
        "reschedule",
        slot_id=fields["new_slot_id"],
        appointment_id=fields["appointment_id"],
        expected_version=fields["expected_version"],
    )
    _require_free(site, slot, exclude=appointment.appointment_id)  # the original stays intact
    appointment.slot_id = slot.slot_id
    appointment.version = site.next_version()
    confirmation.consumed_at = site.now
    site.writes += 1
    return Result(site.write_status, _appointment_result(site, appointment))


def _cancel(call: Call) -> Result:
    site = call.site
    fields = call.fields
    state = _verified(call, "booking.cancel")
    assert state.contact is not None
    appointment = _own_appointment(site, state.contact, fields["appointment_id"])
    _check_version(appointment, fields["expected_version"])
    confirmation = _redeem(
        call,
        "booking.cancel",
        state,
        "cancel",
        appointment_id=fields["appointment_id"],
        expected_version=fields["expected_version"],
    )
    # OC-6 / B4: closed with `ai_cancelled_at`, never deleted.
    appointment.status = "Closed"
    appointment.ai_cancelled_at = site.now
    appointment.cancel_reason = fields["reason"]
    appointment.version = site.next_version()
    confirmation.consumed_at = site.now
    site.writes += 1
    return Result(
        site.write_status,
        {
            **_appointment_result(site, appointment),
            "cancelled_at": rfc3339(appointment.ai_cancelled_at),
        },
    )


# --- sessions (SEC-02b; docs/12 §1.4) ----------------------------------------------------------


def _session_expired(site: FakeSite, state: FakeSessionState) -> bool:
    """`sessions._expiry_reason`: ended, absolute expiry, or idle for `session_idle_minutes`
    since the last activity (a sliding window; `>=` as on the server)."""
    return (
        state.state == "ended"
        or (state.expires_at is not None and site.now >= state.expires_at)
        or (
            state.last_activity_at is not None
            and site.now - state.last_activity_at >= site.session_idle
        )
    )


def verification_is_current(site: FakeSite, state: FakeSessionState) -> bool:
    """`verification.verification_is_current`: verified, the session not ended or expired, within
    the verification's absolute expiry and `verification_idle_minutes` since the session's last
    activity (or the verification itself)."""
    if not state.verified or _session_expired(site, state):
        return False
    if state.verification_expires_at is not None and site.now >= state.verification_expires_at:
        return False
    last = state.last_activity_at or state.verified_at
    return last is None or site.now - last < site.verification_idle


def _start_session(call: Call) -> Result:
    """`AI Trusted Runtime` only (role check in METHODS): an anonymous session for the
    configured receptionist service user, owned by the starting principal."""
    site = call.site
    receptionist = site.principal_by_user(RECEPTIONIST_USER)
    if receptionist is None or AI_RECEPTIONIST not in receptionist.roles:
        raise Refusal("policy_refused")  # receptionist_not_configured
    ref = call.fields["external_session_ref"]
    for state in site.sessions.values():
        if (
            state.service_user == RECEPTIONIST_USER
            and state.external_session_ref == ref
            and not _session_expired(site, state)
        ):
            raise Refusal("idempotency_conflict")  # external_session_ref_active
    site.session_seq += 1
    state = FakeSessionState(
        name=f"AIS-{site.session_seq:04d}",
        owner=call.principal.user,
        expires_at=site.now + site.session_absolute,
        external_session_ref=ref,
        last_activity_at=site.now,
    )
    token = site.issue_token(state)
    site.writes += 1
    return Result(
        "committed",
        {
            "session_id": state.name,
            "expires_at": rfc3339(state.expires_at or site.now),
            "session_token": token,
        },
    )


def _reissue_start(call: Call, data: dict[str, Any]) -> dict[str, Any]:
    """Same-key replay: a fresh credential while the session is still anonymous and active."""
    site = call.site
    state = site.session_by_name(data["session_id"])
    if (
        state is None
        or state.owner != call.principal.user
        or state.state != "anonymous"
        or state.verified
        or _session_expired(site, state)
    ):
        raise Refusal("policy_refused")  # session_not_recoverable
    return {"session_token": site.rotate(state)}


def _end_session(call: Call) -> Result:
    """`AI Trusted Runtime` only (role check in METHODS; sec-02b `bd6b47a`, owner decision
    2026-12-01). Bound as anything but the session's owner -> 401 `unauthenticated`
    (`ai_session_invalid`), the same refusal as a foreign credential; nothing changes."""
    state = _session(call)
    if state.owner != call.principal.user:
        raise Refusal("unauthenticated")
    state.state = "ended"
    state.verified = False
    state.outcome = call.fields["outcome"]
    state.ended_at = call.site.now
    for grant in call.site.grants.values():
        if grant.session == call.session_name and grant.status == "pending":
            grant.status = "revoked"  # `handoff.revoke_for_session` (reason session_ended)
    call.site.writes += 1
    return Result("ok", {"session_id": call.session_name, "ended_at": rfc3339(state.ended_at)})


def _verification_state(call: Call) -> Result:
    """`session.verification_state` (S1-5): the bound session's verification as the server holds it
    now. Read only; no contact, no customer, no secret."""
    state = _session(call)
    verified = verification_is_current(call.site, state)
    expires = state.verification_expires_at if verified else None
    return Result(
        "ok",
        {
            "session_id": call.session_name,
            "verified": verified,
            "was_verified": state.verified_at is not None,
            "verification_expires_at": rfc3339(expires) if expires is not None else None,
            "as_of": rfc3339(call.site.now),
        },
    )


# --- browser human handoff (HANDOFF-01; `handoff-01-server` api/handoff.py, docs/12 §1.10) -------

# Every grant secret the fake issues. Padded to the server's token shape (32 to 256 characters
# of letters, digits, "_" and "-"; handoff_endpoint.TOKEN_SHAPE), so it reaches the router.
HANDOFF_TOKEN_PREFIX = "MARKER-handoff-" + "0" * 24 + "-"
HANDOFF_TOKEN_MAX = 256
GRANT_TTL = timedelta(minutes=5)  # `handoff.GRANT_TTL_MINUTES`
STAFF_ROLES = ("Agent", "Agent Manager")
PENDING_HANDOFF = ("requested", "queued")


@dataclass
class FakeGrant:
    """`AI Handoff Grant`. The fake keeps the token in clear; the server keeps only its hash."""

    grant_id: str
    session: str
    ticket: str
    staff_user: str
    token: str
    expires_at: datetime
    status: str = "pending"  # pending | consumed | revoked
    participant: str | None = None
    # The escalation the staff member asked to join (`request_grant` `call_key` and `n`).
    call_key: str | None = None
    escalation: int | None = None


def _staff_ok(site: FakeSite, user: str) -> bool:
    """`handoff.staff_refusal`: an enabled Helpdesk agent who may write the ticket, never an AI
    principal or the trusted runtime (the fake lists them in ``site.staff_authorized``)."""
    return user in site.staff_authorized


def _pending_ticket(site: FakeSite, ticket_id: str) -> FakeTicket | None:
    ticket = next((t for t in site.tickets if t.ticket_id == ticket_id), None)
    if (
        ticket is None
        or ticket.handoff_status not in PENDING_HANDOFF
        or ticket.status in TICKET_CLOSED_STATUSES
    ):
        return None
    return ticket


LIVE_TRANSFER_TYPES = ("warm_transfer",)  # server handoff.LIVE_TRANSFER_TYPES (96a8dbb)


def _live_transfer(ticket: FakeTicket) -> bool:
    """The ticket's LATEST escalation type may be joined by a human: only `warm_transfer`
    (`handoff.LIVE_TRANSFER_TYPES`, branch `handoff-01-server-grant-scope` @ 96a8dbb). A
    `transfer_simulated`, callback or message request, or no recorded type, never authorizes
    a join: `request_grant` refuses (403 `policy_refused`, reason `handoff_not_live_transfer`,
    audited server-side only) and `validate`/`complete` repeat the check."""
    return bool(ticket.escalations) and ticket.escalations[-1] in LIVE_TRANSFER_TYPES


def _request_grant(call: Call) -> Result:
    """Staff under their own credential. A ticket the user cannot write, a missing ticket, no
    pending handoff and an ended session are one identical 404; a non-agent is 403."""
    site, user = call.site, call.principal.user
    if not _staff_ok(site, user):
        raise Refusal("forbidden")  # staff_not_authorized
    ticket = _pending_ticket(site, call.fields["ticket_id"])
    state = site.session_by_name(ticket.escalation_session or "") if ticket else None
    if ticket is None or state is None or _session_expired(site, state):
        raise Refusal("not_found")
    if not _live_transfer(ticket):
        raise Refusal("policy_refused")  # handoff_not_live_transfer
    # `api/handoff.py` `request_grant` under the ticket lock: the named escalation must be
    # join-eligible, else 409 (the server's `call_not_live`, audited only).
    call_key, n = call.fields["call_key"], call.fields["n"]
    if not _join_eligible(site, ticket, call_key, n):
        raise Refusal("conflict")
    for older in site.grants.values():
        if (
            older.ticket == ticket.ticket_id
            and older.staff_user == user
            and older.status == "pending"
        ):
            older.status = "revoked"  # superseded
    # `handoff._live_grant_of_other_user`: one live grant per escalation of a call.
    if any(
        other.session == ticket.escalation_session
        and other.call_key == call_key
        and other.escalation == n
        and other.status == "pending"
        and other.staff_user != user
        and site.now < other.expires_at
        for other in site.grants.values()
    ):
        raise Refusal("conflict")  # handoff_claimed
    site.grant_seq += 1
    grant = FakeGrant(
        grant_id=f"AIHG-{site.grant_seq:04d}",
        session=ticket.escalation_session or "",
        ticket=ticket.ticket_id,
        staff_user=user,
        token=f"{HANDOFF_TOKEN_PREFIX}{site.grant_seq:04d}",
        expires_at=site.now + GRANT_TTL,
        call_key=call_key,
        escalation=n,
    )
    site.grants[grant.grant_id] = grant
    site.writes += 1
    return Result(
        "ok",
        {
            "grant_id": grant.grant_id,
            "ticket_id": grant.ticket,
            "handoff_token": grant.token,
            "expires_at": rfc3339(grant.expires_at),
        },
    )


def _grant_for(call: Call, token: str) -> FakeGrant:
    """`handoff.check`: every refusal is the same 403 `policy_refused` (the reason is audited
    server-side, never in the response): unknown token or another session's grant, consumed,
    revoked, expired, handoff no longer pending, staff no longer authorized."""
    site = call.site
    grant = next((g for g in site.grants.values() if g.token == token), None)
    if grant is None or grant.session != call.session_name:
        raise Refusal("policy_refused")
    if grant.status != "pending" or site.now >= grant.expires_at:
        raise Refusal("policy_refused")
    ticket = _pending_ticket(site, grant.ticket)
    if ticket is None or ticket.escalation_session != grant.session:
        raise Refusal("policy_refused")
    if not _live_transfer(ticket):
        raise Refusal("policy_refused")  # handoff_not_live_transfer
    # `handoff.check`: the grant's escalation was replaced, retired or closed (GRANT_SUPERSEDED).
    if not _join_eligible(site, ticket, grant.call_key or "", grant.escalation or 0):
        raise Refusal("policy_refused")
    if not _staff_ok(site, grant.staff_user):
        raise Refusal("policy_refused")
    return grant


# --- S1-4c: the escalation's activation (`calls.set_call_live`, api/calls.py; handoff.py) --------


def _closed(site: FakeSite, call_key: str, n: int) -> bool:
    """`handoff.escalation_closed`: a committed `live-<ck>-<n>-off`, `reset-<ck>-<n>` or
    `unanswered-<ck>-<n>` operation closed escalation n (matched on the key only, any identity)."""
    keys = {f"live-{call_key}-{n}-off", f"reset-{call_key}-{n}", f"unanswered-{call_key}-{n}"}
    return any(
        identity[3] in keys and operation.status == "committed"
        for identity, operation in site.journal.items()
    )


def _join_eligible(site: FakeSite, ticket: FakeTicket, call_key: str, n: int) -> bool:
    """`handoff.join_eligible`: the ticket is owned by `<ck>:<n>`, activated for it, its call is
    active, its pending handoff is that call's live transfer and n is the call's latest."""
    if not call_key or n < 1:
        return False
    key = f"{call_key}:{n}"
    if ticket.acc_handoff_key != key or not ticket.acc_call_live or ticket.acc_call_live_key != key:
        return False
    state = site.session_by_name(ticket.escalation_session or "")
    if state is None or state.external_session_ref != call_key or _session_expired(site, state):
        return False
    if ticket.handoff_status not in PENDING_HANDOFF or not _live_transfer(ticket):
        return False
    return state.warm_escalations == n


def _activation_refusal(
    site: FakeSite, state: FakeSessionState, ticket: FakeTicket, n: int
) -> str | None:
    """`api/calls.py` `_activation_refusal`: why escalation n may not be activated (guards a-d)."""
    call_key = state.external_session_ref or ""
    count = state.warm_escalations
    if count < n or _closed(site, call_key, n):
        return "escalation_closed"
    if ticket.acc_handoff_key != f"{call_key}:{n}" or count != n:
        return "superseded"
    return None


def _set_call_live(call: Call) -> Result:
    """`calls.set_call_live` (S1-4c): activate or clear escalation n of this call on one of its
    tickets. A committed refusal or no-op carries `changed: false` and a reason, and sends no
    ping."""
    site = call.site
    state = _session(call)
    ticket_id, live, n = call.fields["ticket_id"], call.fields["live"], call.fields["n"]
    own = [
        operation
        for identity, operation in site.journal.items()
        if identity[1] == call.session_name
        and operation.status == "committed"
        and operation.data.get("ticket_id") == ticket_id
    ]
    ticket = next((t for t in site.tickets if t.ticket_id == ticket_id), None)
    if ticket is None or not own:
        raise Refusal("policy_refused")  # ticket_out_of_scope
    if live and call.fields["epoch"] is None:
        raise Refusal("invalid_request")  # epoch_required
    call_key = state.external_session_ref or ""
    key = f"{call_key}:{n}"
    if live:
        reason = _activation_refusal(site, state, ticket, n)
        if reason is not None:
            refused = {"ticket_id": ticket_id, "live": ticket.acc_call_live}
            return Result("committed", {**refused, "changed": False, "reason": reason})
        ticket.acc_call_live, ticket.acc_call_live_key = True, key
        site.writes += 1
        if _join_eligible(site, ticket, call_key, n):
            site.pings.append({"ticket_id": ticket_id, "n": n, "epoch": call.fields["epoch"]})
        return Result("committed", {"ticket_id": ticket_id, "live": True, "changed": True, "n": n})
    changed = ticket.acc_call_live_key == key
    if changed:
        ticket.acc_call_live, ticket.acc_call_live_key = False, None
        site.writes += 1
    return Result(
        "committed", {"ticket_id": ticket_id, "live": bool(live), "changed": changed, "n": n}
    )


def _own_ticket(call: Call, ticket_id: str) -> FakeTicket:
    """A ticket of this call's session (the bound AI session's own ticket), else out of scope."""
    own = [
        operation
        for identity, operation in call.site.journal.items()
        if identity[1] == call.session_name
        and operation.status == "committed"
        and operation.data.get("ticket_id") == ticket_id
    ]
    ticket = next((t for t in call.site.tickets if t.ticket_id == ticket_id), None)
    if ticket is None or not own:
        raise Refusal("policy_refused")  # ticket_out_of_scope
    return ticket


CALLBACK_RESET_REASONS = ("no_recipients", "unanswered")


def _reset_after_recovery(call: Call) -> Result:
    """`handoff.reset_after_recovery` (api/handoff.py): escalation n only. The grants of
    (call_key, n) are revoked whatever the ticket says; the ticket changes only while its
    acc_handoff_key is <ck>:<n> and its live key is empty or the same (else `superseded`). A
    callback reason sets the callback status and type; any other reason clears the status."""
    site, state = call.site, _session(call)
    ticket = _own_ticket(call, call.fields["ticket_id"])
    n, reason = call.fields["n"], call.fields["reason"]
    call_key = state.external_session_ref or ""
    key = f"{call_key}:{n}"
    for grant in site.grants.values():
        if (
            grant.session == call.session_name
            and grant.call_key == call_key
            and grant.escalation == n
            and grant.status == "pending"
        ):
            grant.status = "revoked"  # reason `recovery`
            site.writes += 1
    if ticket.acc_handoff_key != key or ticket.acc_call_live_key not in (None, "", key):
        return Result(
            "committed",
            {
                "ticket_id": ticket.ticket_id,
                "changed": False,
                "reason": "superseded",
                "handoff_status": ticket.handoff_status or "",
            },
        )
    if reason in CALLBACK_RESET_REASONS:
        ticket.handoff_status = "requested"
        ticket.escalations.append("callback")  # ai_handoff_type = callback: not a live transfer
        site.todos += 1  # the one native ToDo of the callback (a replay answers from the journal)
    else:
        ticket.handoff_status = ""
    ticket.acc_call_live, ticket.acc_call_live_key = False, None  # acc_handoff_key stays
    site.writes += 1
    return Result(
        "committed",
        {
            "ticket_id": ticket.ticket_id,
            "changed": True,
            "handoff_status": ticket.handoff_status or "",
        },
    )


def _renotify(call: Call) -> Result:
    """`call_notify.renotify`: acts only while join_eligible holds, else a committed `not_live`."""
    site, state = call.site, _session(call)
    ticket = _own_ticket(call, call.fields["ticket_id"])
    n = call.fields["n"]
    call_key = state.external_session_ref or ""
    if not _join_eligible(site, ticket, call_key, n):
        return Result(
            "committed", {"ticket_id": ticket.ticket_id, "changed": False, "reason": "not_live"}
        )
    site.pings.append({"ticket_id": ticket.ticket_id, "n": n, "epoch": call.fields["epoch"]})
    return Result("committed", {"ticket_id": ticket.ticket_id, "changed": True})


def _mark_unanswered(call: Call) -> Result:
    """`call_notify.mark_unanswered` (api/call_notify.py): the ticket must be this call's, and an
    `n` must be one of the call's committed escalations (1..latest), else `ticket_out_of_scope`.
    The rows of that escalation are not modelled."""
    ticket = _own_ticket(call, call.fields["ticket_id"])
    n = call.fields.get("n")
    if n is not None and not 1 <= n <= _session(call).warm_escalations:
        raise Refusal("policy_refused")  # ticket_out_of_scope
    return Result("committed", {"ticket_id": ticket.ticket_id, "changed": True})


def _set_callback_details(call: Call) -> Result:
    """`ticket.set_callback_details` (S1-4c G1): one save per ticket of this call, never for a
    verified session. The value shapes and the other refusals are in ``callback_server_fake``."""
    ticket = _own_ticket(call, call.fields["ticket_id"])
    if ticket.callback_details is not None or _session(call).contact is not None:
        raise Refusal("policy_refused")
    ticket.callback_details = (call.fields["name"], call.fields["number"])
    return Result("committed", {"ticket_id": ticket.ticket_id, "saved": True})


# --- S1-4c PR C: `calls.start_call_log` and `calls.end_call_log` (call-logs.md sections 3-4) -----


def _call_key_check(call: Call, verb: str, state: FakeSessionState) -> None:
    """`api/call_logs.py` `_require_idempotency`: the key is the call's own form, `<verb>-<ck>`."""
    if call.idempotency_key != f"{verb}-{state.external_session_ref or ''}":
        site = call.site
        site.denials.append((f"calls.{verb}_call_log", "idempotency_key_mismatch"))
        raise Refusal("invalid_request")  # InvalidRequest: the reason is in the body only


def _start_call_log(call: Call) -> Result:
    """`calls.start_call_log`: both rows at connect (`In Progress`); `call_already_logged` once
    either row exists (`write_start`)."""
    site, fields = call.site, call.fields
    state = _session(call)
    assert call.session_name is not None
    _call_key_check(call, "start", state)
    if call.session_name in site.call_logs:
        site.denials.append(("calls.start_call_log", "call_already_logged"))
        raise Refusal("policy_refused")
    started = fields["started_at"]
    log = FakeCallLog(
        call_log_id=f"{CALL_ID_PREFIX}{call.session_name}",
        session=call.session_name,
        principal=call.principal.user,
        direction=fields["direction"],
        started_at=started,
        ended_at=started,
        summary="",
        ticket_id=None,
        outcome="",
        contact=state.contact if state.verified else None,
        status="In Progress",
    )
    site.call_logs[call.session_name] = log
    site.writes += 1
    return Result(
        "committed",
        {"call_log_id": log.call_log_id, "crm_call_log_id": f"AI-CRM-CALL-{call.session_name}"},
    )


def _end_call_log(call: Call) -> Result:
    """`calls.end_call_log`: finalises the rows once (`write_end`). Refusals are checked before any
    write, and the fake rolls a refused call back, so the same key may carry another body."""
    site, fields = call.site, call.fields
    state = _session(call)
    assert call.session_name is not None
    _call_key_check(call, "end", state)
    log = site.call_logs.get(call.session_name)
    if log is not None and log.status != "In Progress":
        site.denials.append(("calls.end_call_log", "call_already_ended"))
        raise Refusal("policy_refused")
    ended = fields["ended_at"]
    connect = log.started_at if log is not None else fields["started_at"]
    if ended < connect or ended - connect > MAX_CALL:
        raise Refusal("invalid_request")  # invalid_interval
    if ended > site.now + FUTURE_SKEW:
        raise Refusal("invalid_request")  # ended_at_in_future
    staff = fields["staff_user"]
    if staff is not None and not any(
        g.session == call.session_name and g.staff_user == staff and g.status == "consumed"
        for g in site.grants.values()
    ):
        site.denials.append(("calls.end_call_log", "receiver_not_admitted"))
        raise Refusal("policy_refused")
    ticket_id = fields["ticket_id"]
    if ticket_id is not None and not any(
        t.ticket_id == ticket_id and t.session == call.session_name for t in site.tickets
    ):
        site.denials.append(("calls.end_call_log", "ticket_out_of_scope"))
        raise Refusal("policy_refused")
    if log is None:  # a lost start is repaired by the end (started_at)
        log = FakeCallLog(
            call_log_id=f"{CALL_ID_PREFIX}{call.session_name}",
            session=call.session_name,
            principal=call.principal.user,
            direction="inbound",
            started_at=connect,
            ended_at=ended,
            summary="",
            ticket_id=None,
            outcome="",
            contact=state.contact if state.verified else None,
            status="In Progress",
        )
        site.call_logs[call.session_name] = log
    log.ended_at = ended
    log.status = fields["status"]
    log.summary = fields["summary"]
    log.outcome = fields["outcome"]
    log.ticket_id = ticket_id
    log.receiver = staff
    site.writes += 1
    return Result(
        "committed",
        {
            "call_log_id": log.call_log_id,
            "crm_call_log_id": f"AI-CRM-CALL-{call.session_name}",
            "status": log.status,
        },
    )


def _not_yet_implemented(call: Call) -> Result:
    """The S1-9 / S1-7 rows that a later slice (PR B, PR C) lands; no worker code calls them yet."""
    raise AssertionError("not implemented before its slice")


def _display_name(user: str) -> str:
    return user.split("@", 1)[0].replace(".", " ").title()


def _grant_data(grant: FakeGrant) -> dict[str, Any]:
    return {
        "grant_id": grant.grant_id,
        "ticket_id": grant.ticket,
        "staff_user": grant.staff_user,
        "display_name": _display_name(grant.staff_user),
        "expires_at": rfc3339(grant.expires_at),
    }


def _list_pending(call: Call) -> Result:
    site = call.site
    items = [
        _grant_data(g)
        for g in site.grants.values()
        if g.session == call.session_name and g.status == "pending" and site.now < g.expires_at
    ]
    return Result("ok", {"items": items, "as_of": rfc3339(site.now)})


def _validate_grant(call: Call) -> Result:
    return Result("ok", _grant_data(_grant_for(call, call.fields["handoff_token"])))


def _complete_handoff(call: Call) -> Result:
    """The ONLY writer of `handoff_status` `transferred` (docs/12 §1.10)."""
    site = call.site
    grant = _grant_for(call, call.fields["handoff_token"])
    if call.fields["participant_identity"] != grant.staff_user:
        raise Refusal("policy_refused")  # participant_mismatch
    ticket = _pending_ticket(site, grant.ticket)
    assert ticket is not None
    grant.status = "consumed"
    grant.participant = call.fields["participant_identity"]
    ticket.handoff_status = "transferred"
    for other in site.grants.values():
        if other.session == grant.session and other.status == "pending":
            other.status = "revoked"  # handoff_completed
    site.transfers += 1
    site.writes += 1
    return Result(
        "committed",
        {
            "ticket_id": grant.ticket,
            "handoff_status": "transferred",
            "staff_user": grant.staff_user,
            "completed_at": rfc3339(site.now),
        },
    )


# --- call log (CALL-01; `call-01-log-call` api/calls.py, docs/12 "CALL-01") ---------------------

CALL_DIRECTIONS = ("inbound", "outbound")
CALL_ID_PREFIX = "AI-CALL-"
MAX_CALL = timedelta(hours=24)
FUTURE_SKEW = timedelta(seconds=300)


@dataclass
class FakeCallLog:
    """`TP Call Log` written by `calls.log_call` (id `AI-CALL-<session>`: one per session). The
    server stores only the redacted summary on `Info` comments; the fake keeps what it got."""

    call_log_id: str
    session: str
    principal: str
    direction: str
    started_at: datetime
    ended_at: datetime
    summary: str
    ticket_id: str | None
    outcome: str
    contact: str | None  # the session's verified Contact (never from the request)
    status: str = "Completed"  # `In Progress` from calls.start_call_log until calls.end_call_log
    receiver: str | None = None  # the staff user of a consumed grant (calls.end_call_log only)


def timestamp_field() -> FakeField:
    """`api/calls.py` `_timestamp`: RFC3339 with offset, at most 64 characters."""

    def parse(value: Any) -> datetime:
        if not isinstance(value, str) or len(value) > 64:
            raise Refusal("invalid_request")
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            raise Refusal("invalid_request") from None
        if moment.tzinfo is None:
            raise Refusal("invalid_request")  # timestamp_offset_required
        return moment

    return FakeField(parse, required=True)


def _log_call_checks(call: Call) -> None:
    """Checked before the journal on every call, a same-key replay included (`log_call` runs
    `_check_interval` and the ticket scope before `journal.run_keyed`)."""
    site, fields = call.site, call.fields
    started, ended = fields["started_at"], fields["ended_at"]
    if ended < started or ended - started > MAX_CALL:
        raise Refusal("invalid_request")  # invalid_interval
    if ended > site.now + FUTURE_SKEW:
        raise Refusal("invalid_request")  # ended_at_in_future
    ticket_id = fields["ticket_id"]
    if ticket_id is not None and not any(
        t.ticket_id == ticket_id and t.session == call.session_name for t in site.tickets
    ):
        # A missing ticket and another session's ticket: one refusal (no existence leak).
        site.denials.append(("calls.log_call", "ticket_out_of_scope"))
        raise Refusal("policy_refused")


def object_field() -> FakeField:
    """A JSON object (the event data is a closed table, checked by the server rules)."""

    def parse(value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise Refusal("invalid_request")
        return value

    return FakeField(parse, required=True)


def _record_call_event(call: Call) -> Result:
    """`calls.record_call_event` (events.md section 3): runtime only, session-bound, unkeyed. The
    first write of a seq is recorded; any replay of it answers `recorded: false`."""
    site, fields = call.site, call.fields
    state = _session(call)
    assert call.session_name is not None
    del state
    key = (call.session_name, fields["seq"])
    if key in site.call_events:
        return Result("ok", {"recorded": False})
    site.call_events[key] = fields["event"]
    return Result("ok", {"recorded": True})


def _log_call(call: Call) -> Result:
    """`AI Trusted Runtime` only (role check in METHODS; owner decision C-09)."""
    site, fields = call.site, call.fields
    state = _session(call)
    assert call.session_name is not None
    _log_call_checks(call)
    if call.session_name in site.call_logs:
        site.denials.append(("calls.log_call", "call_already_logged"))
        raise Refusal("policy_refused")
    log = FakeCallLog(
        call_log_id=f"{CALL_ID_PREFIX}{call.session_name}",
        session=call.session_name,
        principal=call.principal.user,
        direction=fields["direction"],
        started_at=fields["started_at"],
        ended_at=fields["ended_at"],
        summary=fields["summary"],
        ticket_id=fields["ticket_id"],
        outcome=fields["outcome"],
        contact=state.contact if state.verified else None,
    )
    site.call_logs[call.session_name] = log
    site.writes += 1
    return Result("committed", {"call_log_id": log.call_log_id})


# --- call transcript (S1-8; transcripts.md sections 3-4; PR #95 `api/transcripts.py`) ------------

TRANSCRIPT_CALL_PREFIX = "acc-call-"
TRANSCRIPT_MAX_SEGMENTS = 2000
TRANSCRIPT_CHAT_BYTES = 20480
TRANSCRIPT_MAX_T_MS = 86_400_000
TRANSCRIPT_MAX_COUNT = 1_000_000
TRANSCRIPT_MARKER = re.compile(
    r"\[(?:call on hold|returned to AI|AI recovery: [a-z_]{1,40}|call ended: [a-z_]{1,40})\]"
)
TRANSCRIPT_STAFF_TEXTS = ("", "[staff segment not transcribed]")
TRANSCRIPT_REDACTION_KINDS = frozenset(
    {"code", "email", "secret", "token", "booking", "card", "number"}
)
TRANSCRIPT_SEGMENT_KEYS: dict[str, frozenset[str]] = {
    "guest": frozenset({"kind", "t_ms", "text"}),
    "ai": frozenset({"kind", "t_ms", "text", "interrupted"}),
    "staff_segment": frozenset({"kind", "t_start_ms", "t_end_ms", "text"}),
    "marker": frozenset({"kind", "t_ms", "text"}),
}


def _offset_ok(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, int):
        return False
    return 0 <= value <= TRANSCRIPT_MAX_T_MS


def _check_segment(value: Any) -> dict[str, Any]:
    """One segment with the exact key set of its kind (transcripts.md section 3)."""
    if not isinstance(value, dict):
        raise Refusal("invalid_request")
    kind = value.get("kind")
    if not isinstance(kind, str) or set(value) != TRANSCRIPT_SEGMENT_KEYS.get(kind, frozenset()):
        raise Refusal("invalid_request")
    text = value["text"]
    if not isinstance(text, str):
        raise Refusal("invalid_request")
    if kind == "marker":
        if TRANSCRIPT_MARKER.fullmatch(text) is None or not _offset_ok(value["t_ms"]):
            raise Refusal("invalid_request")
    elif kind == "staff_segment":
        if text not in TRANSCRIPT_STAFF_TEXTS or not (
            _offset_ok(value["t_start_ms"]) and _offset_ok(value["t_end_ms"])
        ):
            raise Refusal("invalid_request")
    elif not _offset_ok(value["t_ms"]) or (
        kind == "ai" and not isinstance(value["interrupted"], bool)
    ):
        raise Refusal("invalid_request")
    return value


def _call_key_field() -> FakeField:
    def parse(value: Any) -> str:
        if not isinstance(value, str) or not 1 <= len(value) <= 140:
            raise Refusal("invalid_request")
        if not value.startswith(TRANSCRIPT_CALL_PREFIX):
            raise Refusal("invalid_request")  # invalid_call_key
        return value

    return FakeField(parse, required=True)


def _chat_context_field() -> FakeField:
    def parse(value: Any) -> str:
        if not isinstance(value, str) or len(value.encode("utf-8")) > TRANSCRIPT_CHAT_BYTES:
            raise Refusal("invalid_request")
        return value

    return FakeField(parse, required=False, default="")


def _segments_field() -> FakeField:
    def parse(value: Any) -> list[dict[str, Any]]:
        if not isinstance(value, list) or len(value) > TRANSCRIPT_MAX_SEGMENTS:
            raise Refusal("invalid_request")
        return [_check_segment(item) for item in value]

    return FakeField(parse, required=True)


def _counts_field() -> FakeField:
    def parse(value: Any) -> dict[str, int]:
        if not isinstance(value, dict):
            raise Refusal("invalid_request")
        for kind, count in value.items():
            if kind not in TRANSCRIPT_REDACTION_KINDS or not isinstance(count, int):
                raise Refusal("invalid_request")
            if isinstance(count, bool) or not 0 <= count <= TRANSCRIPT_MAX_COUNT:
                raise Refusal("invalid_request")
        return value

    return FakeField(parse, required=False, default={})


def _store_transcript(call: Call) -> Result:
    """`transcripts.store_transcript` (contract name `calls.store_transcript`): trusted runtime
    only, bound to the session, keyed `transcript-<call_key>`. One transcript per session: a
    second store (another key) is refused."""
    site, fields = call.site, call.fields
    _session(call)
    assert call.session_name is not None
    if call.session_name in site.transcripts:
        site.denials.append(("transcripts.store_transcript", "transcript_already_stored"))
        raise Refusal("policy_refused")
    site.transcripts[call.session_name] = {
        "call_key": fields["call_key"],
        "segments": fields["segments"],
        "chat_context": fields["chat_context"],
        "redaction_counts": fields["redaction_counts"],
    }
    site.writes += 1
    return Result("committed", {"transcript_id": f"AICT-{call.session_name}"})


# --- verification (SEC-02e; docs/12 §1.5) -------------------------------------------------------

PHONE_SEPARATORS = re.compile(r"[\s\-().]")
PHONE_RE = re.compile(r"\+?\d{4,20}")


def normalize_contact_ref(reference: str) -> str:
    """``kind:value`` as ``verification.normalize_contact_ref`` (the budget key)."""
    value = reference.strip()
    if "@" in value:
        return f"email:{value.lower()}"
    phone = PHONE_SEPARATORS.sub("", value)
    if PHONE_RE.fullmatch(phone):
        return f"phone:{phone}"
    return f"other:{value.lower()}"


def _is_locked(site: FakeSite, rows: list[FakeChallenge]) -> bool:
    """``verification.is_locked``: ``limit`` failures within one window ending < lock ago."""
    events = sorted((c.modified, c.failed_attempts) for c in rows if c.failed_attempts > 0)
    for end, _count in events:
        if site.now >= end + site.challenge_lock:
            continue
        window = [n for at, n in events if end - site.challenge_window <= at <= end]
        if sum(window) >= site.challenge_failure_limit:
            return True
    return False


def _budget_locked(site: FakeSite, ref_hash: str, session: str) -> bool:
    challenges = list(site.challenges.values())
    return _is_locked(site, [c for c in challenges if c.ref_hash == ref_hash]) or _is_locked(
        site, [c for c in challenges if c.session == session]
    )


def _verify_customer(call: Call) -> Result:
    """Receptionist or trusted runtime, bound session. Identical response and work for an
    existing and an unknown contact; refused while the budget is locked."""
    site = call.site
    _session(call)
    assert call.session_name is not None
    ref_hash = normalize_contact_ref(call.fields["contact_ref"])
    if _budget_locked(site, ref_hash, call.session_name):
        site.denials.append(("verification.verify_customer", "verification_locked"))
        raise Refusal("policy_refused")
    contact = site.contacts.get(ref_hash)
    code = site.next_code() if contact else f"undeliverable-{uuid.uuid4().hex}"
    challenge = FakeChallenge(
        challenge_id=f"{CHALLENGE_PREFIX}{len(site.challenges) + 1:04d}",
        session=call.session_name,
        ref_hash=ref_hash,
        contact=contact,
        code=code,
        expires_at=site.now + site.challenge_ttl,
        modified=site.now,
    )
    site.challenges[challenge.challenge_id] = challenge
    site.outbox[challenge.challenge_id] = code if contact else ""
    site.writes += 1
    return Result(
        "ok", {"challenge_id": challenge.challenge_id, "expires_at": rfc3339(challenge.expires_at)}
    )


def _owned(call: Call, challenge: FakeChallenge | None) -> FakeSessionState | None:
    if challenge is None:
        return None
    state = call.site.session_by_name(challenge.session)
    return state if state is not None and state.owner == call.principal.user else None


def _completion_session(call: Call) -> str:
    """``lock_for_completion``: unknown challenge and another principal's session are identical."""
    challenge = call.site.challenges.get(call.fields["challenge_id"])
    if challenge is None or _owned(call, challenge) is None:
        call.site.denials.append(("verification.complete_verification", "challenge_invalid"))
        raise Refusal("policy_refused")
    return challenge.session


def _completion_recheck(call: Call) -> None:
    challenge = call.site.challenges[call.fields["challenge_id"]]
    state = _owned(call, challenge)
    if state is None:
        raise Refusal("unauthenticated")
    if _session_expired(call.site, state):
        raise Refusal("session_expired")


def _complete_verification(call: Call) -> Result:
    site = call.site
    challenge = site.challenges[call.fields["challenge_id"]]
    state = _owned(call, challenge)
    assert state is not None
    if _session_expired(site, state):
        raise Refusal("session_expired")
    reason = None
    if challenge.outcome == "verified" or challenge.consumed_at is not None:
        reason = "challenge_consumed"
    elif challenge.outcome != "pending":
        reason = "challenge_failed"
    elif site.now >= challenge.expires_at:
        reason = "challenge_expired"
    elif _budget_locked(site, challenge.ref_hash, challenge.session):
        reason = "verification_locked"
    if reason is not None:
        site.denials.append(("verification.complete_verification", reason))
        raise Refusal("policy_refused")  # the code is not evaluated
    matches = hmac.compare_digest(call.fields["verification_token"], challenge.code)
    if not matches or challenge.contact is None:
        # Committed before the refusal: the request's rollback cannot undo the budget.
        challenge.failed_attempts += 1
        challenge.modified = site.now
        if challenge.failed_attempts >= site.challenge_failure_limit:
            challenge.outcome = "failed"
        site.denials.append(("verification.complete_verification", "verification_failed"))
        raise Refusal("policy_refused")
    state.state = "verified"
    state.verified = True
    state.contact = challenge.contact
    state.verification_expires_at = site.now + site.verification_absolute
    state.verified_at = state.last_activity_at = site.now  # `complete_challenge`
    token = site.rotate(state)
    challenge.consumed_at = site.now
    challenge.outcome = "verified"
    site.verifications += 1
    site.writes += 1
    return Result(
        "committed",
        {
            "session_id": state.name,
            "verified": True,
            "expires_at": rfc3339(state.verification_expires_at),
            "session_token": token,
        },
    )


def _reissue_verified(call: Call, data: dict[str, Any]) -> dict[str, Any]:
    site = call.site
    state = site.session_by_name(data["session_id"])
    if (
        state is None
        or state.owner != call.principal.user
        or state.state != "verified"
        or state.verification_expires_at is None
        or not verification_is_current(site, state)  # unbound: activity is not touched first
    ):
        raise Refusal("policy_refused")  # verification_not_recoverable
    return {"session_token": site.rotate(state)}


# --- profile (SEC-02f; docs/12 §1.7) ------------------------------------------------------------

PROFILE_FIELDS = ("display_name", "contact_preference")
CONTACT_PREFERENCES = ("Phone", "Email")
PROFILE_HISTORY_LIMIT = 20


@dataclass
class FakeProfile:
    """Synthetic Contact behind SEC-02f; identifying fields never appear in profile responses."""

    contact_id: str
    customer_id: str | None = None
    display_name: str = ""
    contact_preference: str = ""
    modified: datetime = field(default_factory=lambda: datetime(2026, 12, 1, 10, 0, 0, 1))
    email_id: str = ""
    phone: str = ""
    last_name: str = ""


def profile_version_of(modified: datetime) -> str:
    """ISO 8601 with microseconds (``profile.py:version_of``)."""
    return modified.replace(tzinfo=None).isoformat(timespec="microseconds")


def _lock_verified_profile(call: Call, method: str) -> tuple[FakeSessionState, FakeProfile]:
    """Current verification and existing Contact required; all missing/unverified/expired cases
    produce the identical 403 ``policy_refused`` (no existence leak)."""
    state = _session(call)
    prof = call.site.profiles.get(state.contact) if state.contact is not None else None
    if (
        not state.verified
        or prof is None
        or (
            state.verification_expires_at is not None
            and call.site.now >= state.verification_expires_at
        )
    ):
        call.site.denials.append((method, "verification_required"))
        raise Refusal("policy_refused")
    return state, prof


def _profile_recheck(call: Call) -> None:
    """Journal replay re-check (``profile.py:verification_recheck``)."""
    state = call.session
    if (
        state is None
        or not state.verified
        or state.contact is None
        or state.contact not in call.site.profiles
    ):
        raise Refusal("policy_refused")


def _profile_history(site: FakeSite, prof: FakeProfile) -> dict[str, list[str]]:
    tickets = [t.ticket_id for t in reversed(site.tickets) if t.customer == prof.contact_id][
        :PROFILE_HISTORY_LIMIT
    ]
    appointments: list[str] = []
    if prof.customer_id:
        appointments = [
            a.appointment_id
            for a in reversed(list(site.appointments.values()))
            if a.customer == prof.contact_id
        ][:PROFILE_HISTORY_LIMIT]
    return {"tickets": tickets, "appointments": appointments}


def _get_my_profile(call: Call) -> Result:
    _state, prof = _lock_verified_profile(call, "customer.get_my_profile")
    return Result(
        "ok",
        {
            "contact_id": prof.contact_id,
            "customer_id": prof.customer_id,
            "display_name": prof.display_name,
            "contact_preference": prof.contact_preference,
            "history": _profile_history(call.site, prof),
            "version": profile_version_of(prof.modified),
        },
    )


def _update_profile_field(call: Call) -> Result:
    field = call.fields["field"]
    value = call.fields["value"]
    if field == "contact_preference":
        if value not in CONTACT_PREFERENCES:
            raise Refusal("invalid_request")
    elif not value.isprintable():
        raise Refusal("invalid_request")
    _state, prof = _lock_verified_profile(call, "customer.update_profile_field")
    if call.fields["expected_version"] != profile_version_of(prof.modified):
        call.site.denials.append(("customer.update_profile_field", "version_mismatch"))
        raise Refusal("version_conflict")
    if field == "display_name":
        prof.display_name = value
    else:
        prof.contact_preference = value
    prof.modified = call.site.next_profile_modified()
    call.site.writes += 1
    return Result(
        call.site.write_status,
        {
            "contact_id": prof.contact_id,
            "field": field,
            "updated_value": value,
            "version": profile_version_of(prof.modified),
        },
    )


# The published methods on `fnd-02-ai-boundary` (docs/12 §2.1, §1.2 per-method roles) plus the
# KB-TKT ticket rows as implemented on `kb-tkt-2-ticket-tools` (`api/ticket.py`, `ticket_rules.py`).
METHODS: dict[str, FakeMethod] = {
    "ai_call_center.api.ping": FakeMethod("GET", (AI_RECEPTIONIST,), {}, _ping, session=UNBOUND),
    "ai_call_center.api.kb.search_kb": FakeMethod(
        "GET",
        (AI_RECEPTIONIST, "Agent", "System Manager"),
        {"query": text(1, 500), "limit": integer(1, 100, 20), "cursor": offset_cursor()},
        _search_kb,
        session=AI_REQUIRED,  # S6: the AI principal needs a session; staff present none
    ),
    "ai_call_center.api.testonly.journal_probe": FakeMethod(
        "POST",
        (AI_RECEPTIONIST,),
        {"title": text(1, 140)},
        _journal_probe,
        keyed=True,
        kind="test.journal_probe",
        session=OPTIONAL,
    ),
    "ai_call_center.api.ticket.create_ticket": FakeMethod(
        "POST",
        (AI_RECEPTIONIST,),
        {
            "category": choice(*TICKET_CATEGORIES, strip=True),
            "issue": text(1, 2000),
            "summary": text(1, 140),
            "request": _request_field(),
        },
        _create_ticket,
        keyed=True,
        kind="ticket.create_ticket",
    ),
    "ai_call_center.api.ticket.escalate": FakeMethod(
        "POST",
        (AI_RECEPTIONIST,),
        {
            "request_type": choice(*HANDOFF_BY_REQUEST_TYPE, strip=True),
            "summary": text(1, 140),
            "existing_ticket_id": text(1, 140, required=False),
            "category": choice(*TICKET_CATEGORIES, strip=True, required=False),
        },
        _escalate,
        keyed=True,
        kind="ticket.escalate",
        recheck=_escalate_recheck,
    ),
    # BOOK-03 rows (docs/12 §2). Kinds, roles and keyed-ness of `propose_booking` and
    # `confirm_booking_choice` are assumptions until BOOK-03 publishes them (OC-13).
    "ai_call_center.api.booking.find_slots": FakeMethod(
        "GET",
        (AI_RECEPTIONIST,),
        {
            "service_code": text(1, 140),
            "local_date": local_date(),
            "resource_id": text(1, 140, required=False),
        },
        _find_slots,
    ),
    "ai_call_center.api.booking.get_my_appointments": FakeMethod(
        "GET",
        (AI_RECEPTIONIST,),
        {"date": local_date(required=False)},
        _get_my_appointments,
    ),
    "ai_call_center.api.booking.propose_booking": FakeMethod(
        "POST",
        (AI_RECEPTIONIST,),
        {
            "action": choice(*BOOKING_ACTION_FIELDS),
            "slot_id": slot_id_field(required=False),
            "appointment_id": text(1, 140, required=False),
            "expected_version": version_field(required=False),
            "reason": text(1, 500, required=False),
        },
        _propose_booking,
        keyed=True,
        kind="booking.propose",
        recheck=_recheck_verified,
        response_only=("confirmation_token",),
        reissue=_reissue_booking,
    ),
    "ai_call_center.api.booking.confirm_booking_choice": FakeMethod(
        "POST",
        (AI_TRUSTED_RUNTIME,),  # never the conversational principal
        {"confirmation_token": text(1, 256), "approved": true_only()},
        _confirm_booking_choice,
        keyed=False,
        recheck=_recheck_verified,
    ),
    "ai_call_center.api.booking.book": FakeMethod(
        "POST",
        (AI_RECEPTIONIST,),
        {"slot_id": slot_id_field(), "confirmation_token": text(1, 256)},
        _book,
        keyed=True,
        kind="booking.book",
        recheck=_recheck_verified,
    ),
    "ai_call_center.api.booking.reschedule": FakeMethod(
        "POST",
        (AI_RECEPTIONIST,),
        {
            "appointment_id": text(1, 140),
            "new_slot_id": slot_id_field(),
            "expected_version": version_field(),
            "confirmation_token": text(1, 256),
        },
        _reschedule,
        keyed=True,
        kind="booking.reschedule",
        recheck=_recheck_verified,
    ),
    "ai_call_center.api.booking.cancel": FakeMethod(
        "POST",
        (AI_RECEPTIONIST,),
        {
            "appointment_id": text(1, 140),
            "expected_version": version_field(),
            "confirmation_token": text(1, 256),
            "reason": text(1, 500),
        },
        _cancel,
        keyed=True,
        kind="booking.cancel",
        recheck=_recheck_verified,
    ),
    # SEC-02b session rows (`api/session.py`).
    "ai_call_center.api.session.start_session": FakeMethod(
        "POST",
        (AI_TRUSTED_RUNTIME,),  # never the conversational principal (S1/S2)
        {"channel": choice(*SESSION_CHANNELS), "external_session_ref": text(1, 140)},
        _start_session,
        keyed=True,
        kind="session.start",
        session=UNBOUND,
        response_only=("session_token",),
        reissue=_reissue_start,
    ),
    "ai_call_center.api.session.end_session": FakeMethod(
        "POST",
        (AI_TRUSTED_RUNTIME,),  # never the conversational principal (sec-02b `bd6b47a`)
        {"outcome": choice(*SESSION_OUTCOMES)},
        _end_session,
    ),
    # SEC-02e verification rows (`api/verification.py`).
    "ai_call_center.api.verification.verify_customer": FakeMethod(
        "POST",
        (AI_RECEPTIONIST, AI_TRUSTED_RUNTIME),
        {"contact_ref": text(1, 140)},
        _verify_customer,
    ),
    "ai_call_center.api.verification.complete_verification": FakeMethod(
        "POST",
        (AI_TRUSTED_RUNTIME,),
        {"challenge_id": text(1, 140), "verification_token": text(1, 64)},
        _complete_verification,
        keyed=True,
        kind="verification.complete",
        recheck=_completion_recheck,
        session=UNBOUND,  # no X-AI-Session: the challenge's session, owned by the caller
        journal_session=_completion_session,
        fingerprint_fields=("challenge_id",),  # the code is excluded (docs/12 §1.5)
        response_only=("session_token",),
        reissue=_reissue_verified,
    ),
    # CALL-01 row (`call-01-log-call` api/calls.py): trusted runtime only, keyed, session-bound.
    "ai_call_center.api.calls.log_call": FakeMethod(
        "POST",
        (AI_TRUSTED_RUNTIME,),  # never the conversational principal (owner decision C-09)
        {
            "direction": choice(*CALL_DIRECTIONS),
            "started_at": timestamp_field(),
            "ended_at": timestamp_field(),
            "summary": text(1, 2000),
            "ticket_id": text(1, 140, required=False),
            "outcome": choice(*SESSION_OUTCOMES),
        },
        _log_call,
        keyed=True,
        kind="calls.log_call",
        recheck=_log_call_checks,
    ),
    # S1-10 row (`calls.record_call_event`): trusted runtime only, unkeyed, session-bound.
    "ai_call_center.api.calls.record_call_event": FakeMethod(
        "POST",
        (AI_TRUSTED_RUNTIME,),
        {
            "event": text(1, 40),
            "seq": integer(1, 10_000, 1),
            "at": timestamp_field(),
            "data": object_field(),
        },
        _record_call_event,
    ),
    # S1-8 row (`transcripts.store_transcript`; contract name calls.store_transcript): trusted
    # runtime only, keyed (`transcript-<call_key>`), session-bound.
    "ai_call_center.api.transcripts.store_transcript": FakeMethod(
        "POST",
        (AI_TRUSTED_RUNTIME,),
        {
            "call_key": _call_key_field(),
            "started_at": timestamp_field(),
            "ended_at": timestamp_field(),
            "chat_context": _chat_context_field(),
            "segments": _segments_field(),
            "redaction_counts": _counts_field(),
        },
        _store_transcript,
        keyed=True,
        kind="transcripts.store",
    ),
    # HANDOFF-01 rows (`api/handoff.py`): the staff method has no AI session; the three runtime
    # methods are `AI Trusted Runtime` only (never the receptionist) and session-bound.
    "ai_call_center.api.handoff.request_grant": FakeMethod(
        "POST",
        STAFF_ROLES,
        {
            "ticket_id": text(1, 140),
            "call_key": text(1, 140),
            "n": whole_field(1, 1_000_000),
        },
        _request_grant,
        session=UNBOUND,
    ),
    # S1-4c rows (docs/12 §2.1; desk-methods.md §1-§4). The call log pair lands here (PR C).
    "ai_call_center.api.calls.set_call_live": FakeMethod(
        "POST",
        (AI_TRUSTED_RUNTIME,),
        {
            "ticket_id": text(1, 140),
            "live": boolean_field(),
            "n": whole_field(1, 1_000_000),
            "epoch": whole_field(1, 1_000_000, required=False),
        },
        _set_call_live,
        keyed=True,
        kind="calls.set_call_live",
    ),
    "ai_call_center.api.calls.start_call_log": FakeMethod(
        "POST",
        (AI_TRUSTED_RUNTIME,),
        {"direction": choice("inbound"), "started_at": timestamp_field()},
        _start_call_log,
        keyed=True,
        kind="calls.start_call_log",
    ),
    "ai_call_center.api.calls.end_call_log": FakeMethod(
        "POST",
        (AI_TRUSTED_RUNTIME,),
        {
            "ended_at": timestamp_field(),
            "status": choice("Completed", "Failed"),
            "outcome": choice(*SESSION_OUTCOMES),
            "summary": text(1, 2000),
            "started_at": timestamp_field(),
            "ticket_id": text(1, 140, required=False),
            "staff_user": text(1, 140, required=False),
        },
        _end_call_log,
        keyed=True,
        kind="calls.end_call_log",
    ),
    "ai_call_center.api.call_notify.renotify": FakeMethod(
        "POST",
        (AI_TRUSTED_RUNTIME,),
        {
            "ticket_id": text(1, 140),
            "n": whole_field(1, 1_000_000),
            "epoch": whole_field(1, 1_000_000),
        },
        _renotify,
        keyed=True,
        kind="call_notify.renotify",
    ),
    "ai_call_center.api.call_notify.mark_unanswered": FakeMethod(
        "POST",
        (AI_TRUSTED_RUNTIME,),
        {
            "ticket_id": text(1, 140),
            "reason": choice("unanswered", "guest_left"),
            "n": whole_field(1, 1_000_000, required=False),
        },
        _mark_unanswered,
        keyed=True,
        kind="call_notify.unanswered",
    ),
    "ai_call_center.api.handoff.reset_after_recovery": FakeMethod(
        "POST",
        (AI_TRUSTED_RUNTIME,),
        {
            "ticket_id": text(1, 140),
            "n": whole_field(1, 1_000_000),
            "reason": choice(
                "no_recipients", "unanswered", "staff_left", "hold_limit", "returned_to_ai"
            ),
        },
        _reset_after_recovery,
        keyed=True,
        kind="handoff.reset",
    ),
    "ai_call_center.api.ticket.set_callback_details": FakeMethod(
        "POST",
        (AI_TRUSTED_RUNTIME,),
        {"ticket_id": text(1, 140), "name": text(1, 80), "number": text(1, 40)},
        _set_callback_details,
        keyed=True,
        kind="ticket.set_callback_details",
    ),
    "ai_call_center.api.session.verification_state": FakeMethod(
        "GET", (AI_TRUSTED_RUNTIME,), {}, _verification_state
    ),
    "ai_call_center.api.handoff.list_pending": FakeMethod(
        "GET", (AI_TRUSTED_RUNTIME,), {}, _list_pending
    ),
    "ai_call_center.api.handoff.validate": FakeMethod(
        "POST",
        (AI_TRUSTED_RUNTIME,),
        {"handoff_token": text(1, HANDOFF_TOKEN_MAX)},
        _validate_grant,
    ),
    "ai_call_center.api.handoff.complete": FakeMethod(
        "POST",
        (AI_TRUSTED_RUNTIME,),
        {"handoff_token": text(1, HANDOFF_TOKEN_MAX), "participant_identity": text(1, 140)},
        _complete_handoff,
        keyed=True,
        kind="handoff.complete",
    ),
    # SEC-02f customer profile rows (`api/customer.py`).
    "ai_call_center.api.customer.get_my_profile": FakeMethod(
        "GET",
        (AI_RECEPTIONIST,),
        {},
        _get_my_profile,
    ),
    "ai_call_center.api.customer.update_profile_field": FakeMethod(
        "POST",
        (AI_RECEPTIONIST,),
        {
            "field": choice(*PROFILE_FIELDS),
            "value": text(1, 140),
            "expected_version": text(1, 64),
        },
        _update_profile_field,
        keyed=True,
        kind="customer.update_profile",
        recheck=_profile_recheck,
    ),
}


def fingerprint(kind: str, payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        {"kind": kind, "target": None, "request": payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return "v1:" + hashlib.sha256(canonical.encode()).hexdigest()


TransportFault = Callable[[httpx2.Request], None]


@dataclass
class FakeSite:
    """State of the fake site plus fault injection for client tests."""

    principals: dict[str, Principal] = field(default_factory=dict)
    articles: list[Article] = field(default_factory=list)
    methods: dict[str, FakeMethod] = field(default_factory=lambda: dict(METHODS))
    journal: dict[tuple[str, str, str, str], Operation] = field(default_factory=dict)
    requests: list[Recorded] = field(default_factory=list)
    writes: int = 0
    sessions: dict[str, FakeSessionState] = field(default_factory=dict)
    tickets: list[FakeTicket] = field(default_factory=list)
    denials: list[tuple[str, str]] = field(default_factory=list)  # durable denial rows
    # calls.record_call_event (S1-10): one row per (session, seq); a replay is recorded: false.
    call_events: dict[tuple[str, int], str] = field(default_factory=dict)
    # S1-8 (transcripts.store_transcript): one stored transcript per session.
    transcripts: dict[str, dict[str, Any]] = field(default_factory=dict)
    ticket_versions: int = 0
    operations_created: int = 0
    # Booking state (BOOK-03) and the site clock (confirmation and slot expiry).
    now: datetime = field(default_factory=lambda: datetime(2026, 12, 1, 10, 0, tzinfo=LOCAL_TZ))
    booking_capacity: int = 1
    slots: dict[str, FakeSlot] = field(default_factory=dict)
    appointments: dict[str, FakeAppointment] = field(default_factory=dict)
    confirmations: dict[str, FakeConfirmation] = field(default_factory=dict)
    versions: int = 0
    write_status: str = "committed"  # "pending"/"unknown": the write happened, unfinalized
    handoff_status: str | None = None  # override the handoff outcome (e.g. evidenced transfer)
    # S1-4c: the `waiting` pings a committed activation sent (ticket, escalation, epoch), and the
    # `live_recipients` a warm transfer reports (the staff members the server would notify).
    pings: list[dict[str, Any]] = field(default_factory=list)
    live_recipients: int = 1
    # Fault injection: raise a transport error before (``fail_before``) or after
    # (``fail_after``: the request was processed, the response is lost) handling.
    fail_before: list[Exception] = field(default_factory=list)
    fail_after: list[Exception] = field(default_factory=list)
    forced_error: str | None = None  # answer every authenticated request with this §2.1 code
    method_errors: dict[str, str] = field(default_factory=dict)  # method name -> §2.1 code
    raw_response: httpx2.Response | None = None  # answer with this exact response
    todos: int = 0  # native ToDos the server created for callbacks (S1-9)
    # Sessions (SEC-02b) and verification (SEC-02e); AI Settings defaults of docs/12 §1.4/§1.5.
    session_seq: int = 0
    issued_tokens: list[str] = field(default_factory=list)  # every credential ever issued
    session_absolute: timedelta = timedelta(minutes=60)
    session_idle: timedelta = timedelta(minutes=15)  # AI Settings `session_idle_minutes`
    challenges: dict[str, FakeChallenge] = field(default_factory=dict)
    outbox: dict[str, str] = field(default_factory=dict)  # simulated delivery (Redis, S2)
    contacts: dict[str, str] = field(default_factory=dict)  # normalized reference -> Contact
    codes_issued: int = 0
    verifications: int = 0  # successful verifications (not replays)
    challenge_ttl: timedelta = timedelta(minutes=5)
    challenge_failure_limit: int = 5
    challenge_window: timedelta = timedelta(minutes=15)
    challenge_lock: timedelta = timedelta(minutes=15)
    verification_absolute: timedelta = timedelta(minutes=30)
    verification_idle: timedelta = timedelta(minutes=15)  # `verification_idle_minutes`
    call_logs: dict[str, FakeCallLog] = field(default_factory=dict)  # session name -> log
    # Profile state (SEC-02f).
    profiles: dict[str, FakeProfile] = field(default_factory=dict)
    profile_versions: int = 0
    # Handoff state (HANDOFF-01): grants, the staff users the server would accept as call
    # handlers, and how many times a ticket really became `transferred`.
    grants: dict[str, FakeGrant] = field(default_factory=dict)
    grant_seq: int = 0
    staff_authorized: set[str] = field(default_factory=set)
    transfers: int = 0

    def add_principal(self, api_key: str, api_secret: str, user: str, *roles: str) -> None:
        self.principals[api_key] = Principal(user, api_secret, roles)

    def principal_by_user(self, user: str) -> Principal | None:
        return next((p for p in self.principals.values() if p.user == user), None)

    def add_contact(self, reference: str, contact: str) -> None:
        self.contacts[normalize_contact_ref(reference)] = contact

    def take_inbox_code(self) -> str:
        """What a person reads in the test inbox (BL-01): the newest challenge's code, once
        (empty for an unknown contact or a code already read). The runtime has no way to read it."""
        return self.outbox.pop(next(reversed(self.challenges)), "")

    def next_code(self) -> str:
        """Synthetic 6-digit codes (the server uses `secrets`); distinct, so leak tests can look
        for each one."""
        self.codes_issued += 1
        return f"{(735_911 + 104_729 * self.codes_issued) % 1_000_000:06d}"

    def issue_token(self, state: FakeSessionState) -> str:
        """A new `<session name>.<secret>` credential bound to ``state``."""
        token = f"{state.name}.{SESSION_SECRET_PREFIX}{len(self.issued_tokens) + 1:04d}"
        self.issued_tokens.append(token)
        self.sessions[token] = state
        return token

    def rotate(self, state: FakeSessionState) -> str:
        """Replace the session's credential: the previous one stops working at once."""
        for token, current in list(self.sessions.items()):
            if current is state:
                del self.sessions[token]
        return self.issue_token(state)

    def session_by_name(self, name: str) -> FakeSessionState | None:
        return next((s for s in self.sessions.values() if s.name == name), None)

    def token_of(self, name: str) -> str | None:
        return next((t for t, s in self.sessions.items() if s.name == name), None)

    def seeded_session_id(self, token: str) -> str:
        """The journal session of a seeded (test-inserted) session credential."""
        return "SEED-" + hashlib.sha256(token.encode()).hexdigest()[:12]

    def _bind(
        self, principal: Principal, mode: str, header: str | None
    ) -> tuple[FakeSessionState | None, str | None]:
        """SEC-02b `sessions.bind_request`."""
        if mode == UNBOUND:
            return None, None
        if mode == AI_REQUIRED and AI_RECEPTIONIST not in principal.roles:
            return None, None  # staff present no session; a header is ignored
        if not header:
            if mode == OPTIONAL:
                return None, None
            raise Refusal("unauthenticated")  # ai_session_required
        state = self.sessions.get(header)
        if state is None or principal.user not in (state.service_user, state.owner):
            # Unknown, foreign and rotated credentials are indistinguishable (OC-1).
            raise Refusal("unauthenticated")  # ai_session_invalid
        if _session_expired(self, state):
            raise Refusal("session_expired")  # ai_session_ended / _expired / _idle
        if not state.name:
            state.name = self.seeded_session_id(header)
        # `sessions.end_idle_verification` judges the verification idle gap BEFORE the activity
        # touch (main, SEC-02e): a gap of `verification_idle` or more since the last activity ends
        # the verification, the session stays usable anonymously; then the activity is touched.
        if state.verified and not verification_is_current(self, state):
            state.verified = False  # the binding stays; the verification is no longer current
        if state.last_activity_at is not None:
            state.last_activity_at = self.now
        return state, state.name

    def next_ticket_modified(self) -> datetime:
        self.ticket_versions += 1
        return datetime(2026, 12, 1, 10, 0) + timedelta(microseconds=self.ticket_versions)

    def next_operation_creation(self) -> str:
        self.operations_created += 1
        return f"2026-12-01 10:00:00.{self.operations_created:06d}"

    def next_operation_id(self) -> str:
        return f"AIOP-{len(self.journal) + 1:05d}"

    def next_version(self) -> str:
        self.versions += 1
        return f"2026-12-01 10:{self.versions // 60:02d}:{self.versions % 60:02d}.000000"

    def staff_edit(self, appointment_id: str) -> None:
        """A native staff edit (Desk/REST) of an appointment: its version changes."""
        self.appointments[appointment_id].version = self.next_version()

    def add_profile(
        self,
        contact_id: str,
        *,
        customer_id: str | None = None,
        display_name: str = "",
        contact_preference: str = "",
        email_id: str = "",
        phone: str = "",
        last_name: str = "",
    ) -> FakeProfile:
        prof = FakeProfile(
            contact_id=contact_id,
            customer_id=customer_id,
            display_name=display_name,
            contact_preference=contact_preference,
            modified=self.next_profile_modified(),
            email_id=email_id,
            phone=phone,
            last_name=last_name,
        )
        self.profiles[contact_id] = prof
        return prof

    def next_profile_modified(self) -> datetime:
        self.profile_versions += 1
        return datetime(2026, 12, 1, 10, 0, 0, 0) + timedelta(microseconds=self.profile_versions)

    def staff_edit_profile(
        self, contact_id: str, *, display_name: str | None = None, identifying: bool = False
    ) -> None:
        """A native staff edit of a Contact: bumps version and, if identifying, invalidates
        every current verification bound to that Contact (``profile.py:on_contact_update``)."""
        prof = self.profiles[contact_id]
        if display_name is not None:
            prof.display_name = display_name
        prof.modified = self.next_profile_modified()
        if identifying:
            self.invalidate_verification(contact_id)

    def invalidate_verification(self, contact_id: str) -> None:
        for state in self.sessions.values():
            if state.contact == contact_id and state.verified:
                state.verified = False
                state.verification_expires_at = self.now - timedelta(seconds=1)

    def remove_profile(self, contact_id: str) -> None:
        self.profiles.pop(contact_id, None)

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.handle)

    # --- request handling ----------------------------------------------------------------

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        if self.fail_before:
            raise self.fail_before.pop(0)
        response = self._respond(request)
        params = self._params(request)
        self.requests.append(
            Recorded(
                method=request.method,
                path=request.url.path,
                headers=dict(request.headers),
                params=params if isinstance(params, dict) else {},
                status_code=response.status_code,
            )
        )
        if self.fail_after:
            raise self.fail_after.pop(0)
        return response

    @staticmethod
    def _params(request: httpx2.Request) -> dict[str, Any] | None:
        if request.method == "GET":
            return dict(request.url.params)
        try:
            body = json.loads(request.content or b"{}")
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    def _correlation(self, request: httpx2.Request) -> str:
        value = request.headers.get("X-Correlation-ID", "")
        if 8 <= len(value) <= 128 and value[0].isalnum() and set(value) <= CORRELATION_RE_CHARS:
            return value
        return uuid.uuid4().hex

    def _respond(self, request: httpx2.Request) -> httpx2.Response:
        if self.raw_response is not None:
            return self.raw_response
        correlation_id = self._correlation(request)
        try:
            return self._dispatch(request, correlation_id)
        except Refusal as refusal:
            return self.error(refusal.code, correlation_id)

    def _authenticate(self, request: httpx2.Request) -> Principal:
        header = request.headers.get("Authorization", "")
        scheme, _, credential = header.partition(" ")
        api_key, _, api_secret = credential.partition(":")
        principal = self.principals.get(api_key)
        if scheme != "token" or principal is None or principal.api_secret != api_secret:
            raise Refusal("unauthenticated")  # never says which part was wrong
        return principal

    def _dispatch(self, request: httpx2.Request, correlation_id: str) -> httpx2.Response:
        principal = self._authenticate(request)
        if self.forced_error is not None:
            raise Refusal(self.forced_error)
        path = request.url.path.rstrip("/")
        if path.startswith("/api/v1/method/"):
            name = path.removeprefix("/api/v1/method/")
        elif path.startswith("/api/method/"):
            name = path.removeprefix("/api/method/")
        else:
            raise Refusal("route_not_supported")
        if "/" in name:
            raise Refusal("route_not_supported")
        method = self.methods.get(name)
        if method is None:
            raise Refusal("not_found")
        if name in self.method_errors:
            raise Refusal(self.method_errors[name])
        if request.method != method.http_method:
            raise Refusal("method_not_allowed")
        if principal.user == "Administrator" or not set(principal.roles) & set(method.roles):
            raise Refusal("forbidden")
        params = self._params(request)
        if params is None:
            raise Refusal("invalid_request")
        fields = self._validate(params, method.fields)
        session_header = request.headers.get("X-AI-Session")
        state, session_name = self._bind(principal, method.session, session_header)
        if not method.keyed:
            call = Call(self, principal, fields, None, session_header, state, session_name)
            return self.envelope(method.handler(call), correlation_id)
        key = request.headers.get("Idempotency-Key")
        if not key or not 1 <= len(key) <= 128 or not key.isascii() or not key.isprintable():
            raise Refusal("invalid_request")
        assert method.kind is not None
        call = Call(self, principal, fields, key, session_header, state, session_name)
        if method.journal_session is not None:
            session_name = method.journal_session(call)
        # OC-1: the identity includes the bound session (two sessions never share an operation).
        identity = (principal.user, session_name or NO_SESSION, method.kind, key)
        covered = (
            fields
            if method.fingerprint_fields is None
            else {name: fields[name] for name in method.fingerprint_fields}
        )
        print_ = fingerprint(method.kind, covered)
        existing = self.journal.get(identity)
        if existing is not None:
            if method.recheck is not None:
                # Authorization first: an unauthorized replay sees no operation or result.
                method.recheck(call)
            if existing.fingerprint != print_:
                raise Refusal("idempotency_conflict")
            if existing.status == "failed":
                raise Refusal("operation_failed")
            if existing.status in ("pending", "unknown"):
                return self.envelope(
                    Result(existing.status, {}, existing.operation_id, 202), correlation_id
                )
            data = dict(existing.data)
            if method.reissue is not None:
                data.update(method.reissue(call, data))  # fresh credential (OC-2, S3)
            return self.envelope(Result("committed", data, existing.operation_id), correlation_id)
        result = method.handler(call)
        operation_id = self.next_operation_id()
        stored = {k: v for k, v in result.data.items() if k not in method.response_only}
        self.journal[identity] = Operation(operation_id, print_, result.status, stored)
        result.operation_id = operation_id
        if result.status in ("pending", "unknown"):
            # Data is stored for later finalization but never returned while unconfirmed.
            result = Result(result.status, {}, operation_id, 202)
        return self.envelope(result, correlation_id)

    def finalize_operations(self) -> None:
        """Finalize every unconfirmed operation as committed (its stored result)."""
        for operation in self.journal.values():
            if operation.status in ("pending", "unknown"):
                operation.status = "committed"

    @staticmethod
    def _validate(params: dict[str, Any], fields: dict[str, FakeField]) -> dict[str, Any]:
        if set(params) - set(fields):
            raise Refusal("invalid_request")  # unknown field
        cleaned: dict[str, Any] = {}
        for name, spec in fields.items():
            value = params.get(name)
            if value is None or value == "":
                if spec.required:
                    raise Refusal("invalid_request")
                cleaned[name] = spec.default
            else:
                cleaned[name] = spec.parse(value)
        return cleaned

    # --- envelopes -----------------------------------------------------------------------

    @staticmethod
    def envelope(result: Result, correlation_id: str) -> httpx2.Response:
        body: dict[str, Any] = {"status": result.status, "correlation_id": correlation_id}
        if result.operation_id:
            body["operation_id"] = result.operation_id
        body["data"] = result.data
        return httpx2.Response(result.http_status, json={"message": body})

    @staticmethod
    def error(code: str, correlation_id: str) -> httpx2.Response:
        http_status, status, retryable = ERRORS[code]
        headers = {"Retry-After": "60"} if http_status == 429 else None
        return httpx2.Response(
            http_status,
            json={
                "message": {
                    "status": status,
                    "code": code,
                    "correlation_id": correlation_id,
                    "retryable": retryable,
                }
            },
            headers=headers,
        )
