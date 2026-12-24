"""The ``ai_call_center`` tool API contract as seen by the agent (docs/12 §2, §2.1).

Literal copies of the contract tables: the published methods the agent may call and the
per-status error mapping. Later slices add rows here (and to the contract fake's handlers).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Final, Literal, get_args

HttpMethod = Literal["GET", "POST"]
EnvelopeStatus = Literal["ok", "committed", "pending", "unknown", "rejected", "failed"]
SUCCESS_STATUSES: Final = frozenset({"ok", "committed"})
UNCERTAIN_STATUSES: Final = frozenset({"pending", "unknown"})
ERROR_STATUSES: Final = frozenset({"rejected", "failed"})
ENVELOPE_STATUSES: Final = SUCCESS_STATUSES | UNCERTAIN_STATUSES | ERROR_STATUSES

IDEMPOTENCY_HEADER: Final = "Idempotency-Key"
SESSION_HEADER: Final = "X-AI-Session"
CORRELATION_HEADER: Final = "X-Correlation-ID"
# Headers only the trusted runtime sets; never derived from model-supplied tool arguments.
RUNTIME_HEADERS: Final = frozenset({"authorization", "x-ai-session", "idempotency-key"})


@dataclass(frozen=True)
class MethodSpec:
    """One published ``ai_call_center`` method (docs/12 §2.1 "Published method list")."""

    name: str  # dotted path below ``ai_call_center.api.``
    http_method: HttpMethod
    keyed: bool
    # Whether the runtime's ``X-AI-Session`` credential is sent. ``False`` for ``start_session``
    # (no session yet) and the two trusted-runtime verification methods, which take no session
    # header: the server resolves the challenge's session (docs/12 §1.5).
    session_header: bool = True

    @property
    def path(self) -> str:
        return f"/api/method/ai_call_center.api.{self.name}"


# docs/12 §2.1 published methods (the tool API on the AI boundary; table in docs/12 §2.1).
PUBLISHED_METHODS: Final[dict[str, MethodSpec]] = {
    spec.name: spec
    for spec in (
        MethodSpec("ping", "GET", keyed=False),
        MethodSpec("kb.search_kb", "GET", keyed=False),
        # Test-only keyed mutation (404 `not_found` on the product site); used to prove the
        # client's idempotency handling against the contract fake.
        MethodSpec("testonly.journal_probe", "POST", keyed=True),
        # docs/12 §2 ticket rows (KB-TKT). Keyed mutations; the server-side methods are written
        # on `kb-tkt-2-ticket-tools` (`api/ticket.py`; fields and enums reconciled in REC-02 R9).
        MethodSpec("ticket.create_ticket", "POST", keyed=True),
        MethodSpec("ticket.escalate", "POST", keyed=True),
        # S1-4c G2 (desk-methods.md 4a): trusted runtime only (the receptionist is refused by the
        # server); keyed, one save per ticket. Called only by callback_tools through the trusted
        # client.
        MethodSpec("ticket.set_callback_details", "POST", keyed=True),
        # docs/12 §2 booking rows (BOOK-03). `propose_booking` is keyed (journal kind
        # `booking.propose`); `confirm_booking_choice` is unkeyed (the agent sends no
        # `Idempotency-Key`; changed in R7; OC-13 confirmation pending).
        MethodSpec("booking.find_slots", "GET", keyed=False),
        MethodSpec("booking.get_my_appointments", "GET", keyed=False),
        MethodSpec("booking.propose_booking", "POST", keyed=True),
        # Trusted-runtime principal only; never a model tool (docs/12 §2, docs/04).
        MethodSpec("booking.confirm_booking_choice", "POST", keyed=False),
        MethodSpec("booking.book", "POST", keyed=True),
        MethodSpec("booking.reschedule", "POST", keyed=True),
        MethodSpec("booking.cancel", "POST", keyed=True),
        # SEC-02b session rows (docs/12 §1.4, §2.1): `start_session` is trusted-runtime only and
        # credential-issuing (kind `session.start`); `end_session` is trusted-runtime only too
        # (sec-02b `bd6b47a`, owner decision 2026-12-01) and needs the bound session.
        MethodSpec("session.start_session", "POST", keyed=True, session_header=False),
        MethodSpec("session.end_session", "POST", keyed=False),
        # S1-5: the bound session's verification as the server holds it (read only).
        MethodSpec("session.verification_state", "GET", keyed=False),
        # SEC-02e verification rows (docs/12 §1.5, §2.1). `verify_customer` is the only model
        # tool; `complete_verification` is trusted-runtime only, headerless and never a model tool.
        MethodSpec("verification.verify_customer", "POST", keyed=False),
        MethodSpec("verification.complete_verification", "POST", keyed=True, session_header=False),
        # SEC-02f customer profile rows (docs/12 §1.7, §2.1).
        MethodSpec("customer.get_my_profile", "GET", keyed=False),
        MethodSpec("customer.update_profile_field", "POST", keyed=True),
        # S1-10 (events.md §3): lifecycle events; runtime only, bound session, unkeyed.
        MethodSpec("calls.record_call_event", "POST", keyed=False),
        # S1-8 (transcripts.md section 4; contract name calls.store_transcript): runtime only,
        # bound session, keyed transcript-<call_key>; one per call.
        MethodSpec("transcripts.store_transcript", "POST", keyed=True),
        # HANDOFF-01 (`handoff-01-server` api/handoff.py; docs/12 §1.10): trusted runtime only,
        # bound to the session. `validate` and `list_pending` write nothing; `complete` is keyed
        # (kind `handoff.complete`) and the only path that sets a ticket's handoff status to
        # `transferred`. `handoff.request_grant` is a STAFF method under the staff member's own
        # Frappe credential: the agent never calls it, so it is deliberately not published here.
        MethodSpec("handoff.list_pending", "GET", keyed=False),
        MethodSpec("handoff.validate", "POST", keyed=False),
        MethodSpec("handoff.complete", "POST", keyed=True),
        # S1-4c (docs/12 §2.1; desk-methods.md §1-§4): trusted runtime only, bound session, keyed.
        # `calls.set_call_live` activates or clears one escalation (T10 and finalization). The
        # other five are published for the later S1-4c slices (notifications, call logs).
        MethodSpec("calls.set_call_live", "POST", keyed=True),
        MethodSpec("calls.start_call_log", "POST", keyed=True),
        MethodSpec("calls.end_call_log", "POST", keyed=True),
        MethodSpec("call_notify.renotify", "POST", keyed=True),
        MethodSpec("call_notify.mark_unanswered", "POST", keyed=True),
        MethodSpec("handoff.reset_after_recovery", "POST", keyed=True),
    )
}

# Methods the conversational model can never reach: not registered as tools, and refused by
# role for the conversational principal (`AI Receptionist`) on the server.
RUNTIME_ONLY_METHODS: Final = frozenset(
    {
        "session.start_session",
        "session.end_session",
        "session.verification_state",
        "verification.complete_verification",
        "booking.confirm_booking_choice",
        "calls.record_call_event",
        "transcripts.store_transcript",
        "handoff.list_pending",
        "handoff.validate",
        "handoff.complete",
        "calls.set_call_live",
        "calls.start_call_log",
        "calls.end_call_log",
        "call_notify.renotify",
        "call_notify.mark_unanswered",
        "handoff.reset_after_recovery",
        "ticket.set_callback_details",
    }
)
# Response fields that carry a credential or a one-time code; the client wraps them in
# `Secret` as soon as the response is parsed, so no repr, log or tool result can show them.
CREDENTIAL_FIELDS: Final = frozenset(
    {"session_token", "verification_token", "confirmation_token", "handoff_token"}
)

# docs/12 §2 `session.*` enums (SEC-02b `sessions.CHANNELS` / `sessions.OUTCOMES`).
SessionChannel = Literal["browser", "simulated"]
SessionOutcome = Literal["resolved_by_ai", "escalated", "unresolved", "abandoned", "unknown"]
SESSION_OUTCOMES: Final[tuple[str, ...]] = get_args(SessionOutcome)

# docs/12 §2 `booking.propose_booking` actions.
BookingAction = Literal["book", "reschedule", "cancel"]
BOOKING_ACTIONS: Final[tuple[str, ...]] = get_args(BookingAction)

# kb-tkt-2 `ticket.create_ticket` category (`ticket_rules.CATEGORIES`): a closed enum; anything
# else is refused by the server with `invalid_request`.
TicketCategory = Literal["faq", "booking", "billing_complaint", "ambiguous", "sensitive"]
TICKET_CATEGORIES: Final[tuple[str, ...]] = get_args(TicketCategory)

# docs/12 §2 `ticket.escalate` enums.
EscalationRequestType = Literal["callback", "message", "transfer_simulated", "warm_transfer"]
ESCALATION_REQUEST_TYPES: Final[tuple[str, ...]] = get_args(EscalationRequestType)
HANDOFF_STATUSES: Final = frozenset({"requested", "queued", "transferred", "failed"})

# SEC-02f `customer.update_profile_field` enums (profile.py `FIELDS` and `PREFERENCES`).
ProfileField = Literal["display_name", "contact_preference"]
PROFILE_FIELDS: Final[tuple[str, ...]] = get_args(ProfileField)
ContactPreference = Literal["Phone", "Email"]
CONTACT_PREFERENCES: Final[tuple[str, ...]] = get_args(ContactPreference)


@dataclass(frozen=True)
class ErrorCode:
    http_status: int
    status: Literal["rejected", "failed"]
    retryable: bool
    model_message: str  # fixed, model-safe text: no secrets, identifiers or internals


# docs/12 §2.1 per-status mapping (errors). `retryable` is true only for 409
# `operation_in_progress`, 429 and 5xx.
ERROR_CODES: Final[dict[str, ErrorCode]] = {
    "invalid_request": ErrorCode(
        400, "rejected", False, "The request was not valid. Check the details and try again."
    ),
    "unauthenticated": ErrorCode(401, "rejected", False, "The service is not available right now."),
    "session_expired": ErrorCode(
        401, "rejected", False, "The session has expired. The caller needs to start again."
    ),
    "forbidden": ErrorCode(403, "rejected", False, "This action is not permitted."),
    "policy_refused": ErrorCode(403, "rejected", False, "This action is not permitted."),
    "not_found": ErrorCode(404, "rejected", False, "That is not available."),
    "appointment_not_found": ErrorCode(
        404, "rejected", False, "That appointment is not available."
    ),
    # `booking.require_future` (reschedule/cancel, at propose and at execution): the
    # appointment has started or is over. A definitive refusal, not retryable.
    "appointment_in_past": ErrorCode(
        403, "rejected", False, "That appointment has already passed."
    ),
    "route_not_supported": ErrorCode(
        404, "rejected", False, "The service is not available right now."
    ),
    "method_not_allowed": ErrorCode(
        405, "rejected", False, "The service is not available right now."
    ),
    "idempotency_conflict": ErrorCode(
        409,
        "rejected",
        False,
        "This request conflicts with an earlier request. Nothing new was done.",
    ),
    "operation_in_progress": ErrorCode(
        409, "rejected", True, "The earlier request is still being processed."
    ),
    "operation_failed": ErrorCode(422, "failed", False, "The earlier request did not succeed."),
    "rate_limited": ErrorCode(
        429, "rejected", True, "The service is busy. Please try again shortly."
    ),
    "internal_error": ErrorCode(
        500, "failed", True, "The service had a problem. Nothing was changed."
    ),
    "unavailable": ErrorCode(503, "failed", True, "The service is not available right now."),
    # Booking conflicts (BOOK-03). Not in the FND-02 §2.1 table yet: `slot_no_longer_available`
    # is the docs/03 conflict example; `version_conflict` (stale `expected_version`) and the
    # 409 status of both are assumptions until BOOK-03 publishes its rows.
    "slot_no_longer_available": ErrorCode(
        409,
        "rejected",
        True,
        "That time is no longer available. Nothing was booked or changed. "
        "Use find_slots to offer alternative times.",
    ),
    "version_conflict": ErrorCode(
        409,
        "rejected",
        False,
        "The appointment changed since it was last checked. Nothing was changed. "
        "Tell the caller the booking changed and offer to start again with staff. "
        "A fresh proposal and confirmation are required.",
    ),
    # S1-4c: `handoff.request_grant` for an escalation that is not join-eligible (the server's
    # `call_not_live` is audited only). Not a settling code: a grant is never issued by it.
    "conflict": ErrorCode(
        409,
        "rejected",
        False,
        "That escalation is not live for joining. Nothing was changed.",
    ),
}

# The ONE definition of "this response settles the operation" (client, evidence, booking,
# verification and the key ledger all use it). An operation attempt that may have reached the
# server (`unknown`/`pending`, a transport failure, a malformed answer, an exception or a
# cancellation) stays open - same request, same idempotency key - from BEFORE its first send
# until a response establishes ITS final outcome: a success (executed or replayed), or one of
# these errors, each of which proves that no committed execution was visible to it:
#   - `operation_failed` (422): the journal's own "the earlier request did not succeed";
#   - `slot_no_longer_available`, `version_conflict` (409, BOOK-03): business conflicts decided by
#     the method after the journal gate, so a stored execution would have been replayed.
# (A definite non-settling refusal of the FIRST send, with no earlier attempt that may have
# landed, may close its operation too: nothing executed. Callers apply that rule themselves.)
# Every other entry of ERROR_CODES says nothing about the original request and does NOT settle:
#   `invalid_request`, `unauthenticated`, `session_expired`, `forbidden`, `policy_refused` (the
#   replay path re-checks authorization first), `not_found`, `idempotency_conflict`,
#   `operation_in_progress`, `rate_limited`, `internal_error`, `unavailable`;
#   `appointment_not_found` (a lookup refusal; treated like `not_found`, conservatively);
#   `appointment_in_past` (a refusal before any change; treated the same way);
#   `route_not_supported` and `method_not_allowed` (routing refusals before any method runs);
# nor do unrecognized errors, client codes (transport, timeout, invalid response, the local
# zero-attempt `session_ended`) or further `pending`/`unknown`.
SETTLING_CODES: Final = frozenset(
    {"operation_failed", "slot_no_longer_available", "version_conflict"}
)


def settles(outcome: CallOutcome) -> bool:
    """Whether ``outcome`` establishes the final outcome of the operation it answers."""
    if outcome.status in SUCCESS_STATUSES:
        return True
    return outcome.status in ERROR_STATUSES and outcome.code in SETTLING_CODES


# Client-side outcomes that never came from the server (no §2.1 row).
CLIENT_CODES: Final[dict[str, str]] = {
    "timeout": "The service did not answer in time.",
    "transport_error": "The service could not be reached.",
    "invalid_response": "The service gave an unexpected answer.",
    "invalid_arguments": "The request was not valid. Check the details and try again.",
    # OC-23: the runtime holds no current verification, so the request is never sent.
    "verification_required": (
        "The caller is not verified. Without verification only a new request can be created; "
        "an existing ticket cannot be changed."
    ),
    # OC-21: an anonymous session may look up availability only.
    "booking_verification_required": (
        "The caller is not verified. You can share available times, but proposing, booking, "
        "changing or cancelling an appointment needs verification first."
    ),
    # SEC-02f: reading or updating the caller's profile needs current verification.
    "profile_verification_required": (
        "The caller is not verified. Reading or updating a customer profile needs verification "
        "first."
    ),
    # The runtime's session ended (closed, or the server reported it ended or expired); nothing is
    # sent and no new session is started silently.
    "session_ended": (
        "This call's session has ended. Nothing more can be looked up or changed in this call. "
        "Tell the caller and offer that they call again."
    ),
    # A verification challenge was refused: locked, or not possible for this caller. Deliberately
    # says neither which nor how many attempts remain.
    "verification_unavailable": (
        "Verification is not possible for this caller right now. Do not guess why. Offer to "
        "create a new ticket or a callback without verification instead."
    ),
    # No runtime-recorded customer confirmation for exactly this request: nothing was sent.
    "confirmation_required": (
        "The caller has not confirmed this exact choice. Nothing was sent. Propose it with "
        "propose_booking and wait until the caller confirms it on screen; what the caller says "
        "in the conversation does not count as confirmation."
    ),
}
GENERIC_ERROR_MESSAGE: Final = "The service had a problem."
UNCERTAIN_MESSAGE: Final = (
    "The outcome is not confirmed yet. Do not tell the caller that it succeeded or failed."
)


@dataclass(frozen=True)
class CallOutcome:
    """Result of one logical call. ``status`` keeps the server's envelope status verbatim.

    ``code`` is the §2.1 error code, or a :data:`CLIENT_CODES` key for client-side failures.
    """

    method: str
    status: EnvelopeStatus
    code: str | None = None
    retryable: bool = False
    # Not in the repr: server data can carry challenge or confirmation tokens (runtime-only).
    data: dict[str, Any] = field(default_factory=dict, repr=False)
    operation_id: str | None = None
    correlation_id: str | None = None
    http_status: int | None = None
    attempts: int = 1
    # The logical write's idempotency key, for the runtime's evidence only: never in the repr,
    # a log line or a tool result.
    idempotency_key: str | None = field(default=None, repr=False)

    @property
    def succeeded(self) -> bool:
        return self.status in SUCCESS_STATUSES


def model_error_message(code: str | None) -> str:
    if code in ERROR_CODES:
        return ERROR_CODES[code].model_message
    if code in CLIENT_CODES:
        return CLIENT_CODES[code]
    return GENERIC_ERROR_MESSAGE


def tool_result(outcome: CallOutcome, data: dict[str, Any] | None = None) -> dict[str, Any]:
    """Model-safe projection of a call outcome (docs/12 §2: states preserved verbatim).

    - ``ok``/``committed``: status and ``data`` (or the caller's projection of it), never a
      :data:`CREDENTIAL_FIELDS` field.
    - ``pending``/``unknown``: status unchanged plus a fixed warning; never reported as success.
    - ``rejected``/``failed``: status, code, retryable and a fixed message from the table.
    Correlation IDs, HTTP details and server text are never included.
    """
    if outcome.status in SUCCESS_STATUSES:
        shown = outcome.data if data is None else data
        # Credentials and one-time codes never reach the model, whatever a server sends.
        shown = {k: v for k, v in shown.items() if k not in CREDENTIAL_FIELDS}
        return {"status": outcome.status, "data": shown}
    if outcome.status in UNCERTAIN_STATUSES:
        result: dict[str, Any] = {"status": outcome.status, "message": UNCERTAIN_MESSAGE}
        if outcome.operation_id:
            result["operation_id"] = outcome.operation_id
        return result
    return {
        "status": outcome.status,
        "code": outcome.code
        if outcome.code in ERROR_CODES or outcome.code in CLIENT_CODES
        else "error",
        "retryable": outcome.retryable,
        "message": model_error_message(outcome.code),
    }


def dump_tool_result(result: dict[str, Any]) -> str:
    """Deterministic JSON text handed to the model as the tool output."""
    return json.dumps(result, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
