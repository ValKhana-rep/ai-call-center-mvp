"""Function-tool logic over the Frappe client. The model supplies only business arguments;
credentials, ``X-AI-Session`` and idempotency keys come from the runtime (docs/12 §1, §2)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, time
from typing import Any, Final, Protocol

from receptionist import service_catalogue
from receptionist.business_time import DEFAULT_BUSINESS_TIMEZONE, load_zone
from receptionist.contract import (
    CONTACT_PREFERENCES,
    ERROR_STATUSES,
    ESCALATION_REQUEST_TYPES,
    HANDOFF_STATUSES,
    PROFILE_FIELDS,
    TICKET_CATEGORIES,
    UNCERTAIN_STATUSES,
    CallOutcome,
    dump_tool_result,
    settles,
    tool_result,
)
from receptionist.frappe_client import FrappeClient, new_idempotency_key

KB_RESULT_LIMIT: Final = 5
KB_QUERY_MAX: Final = 500  # docs/12 §2: bounded free text, query 500 chars
KB_NO_ANSWER: Final = (
    "No matching information was found. Tell the caller you don't have that information and "
    "offer a ticket or a callback instead of guessing."
)


def _no_answer(outcome: CallOutcome | None) -> dict[str, Any]:
    result: dict[str, Any] = {"answer_available": False, "message": KB_NO_ANSWER}
    if outcome is None:
        result.update(status="rejected", code="invalid_arguments")
    elif not outcome.succeeded:
        # Keep the contract state (status/code/retryable) but replace the message.
        base = tool_result(outcome)
        result.update({k: v for k, v in base.items() if k != "message"})
    else:
        result["status"] = outcome.status
    return result


async def search_kb(client: FrappeClient, query: str) -> str:
    """Search published knowledge-base articles; returns the model-facing tool result text."""
    query = query.strip() if isinstance(query, str) else ""
    if not 1 <= len(query) <= KB_QUERY_MAX:
        return dump_tool_result(_no_answer(None))
    outcome = await client.call("kb.search_kb", {"query": query, "limit": KB_RESULT_LIMIT})
    items = outcome.data.get("items") if outcome.succeeded else None
    if not isinstance(items, list) or not items:
        return dump_tool_result(_no_answer(outcome))
    articles = [
        {"title": str(item.get("title", "")), "excerpt": str(item.get("excerpt", ""))}
        for item in items[:KB_RESULT_LIMIT]
        if isinstance(item, dict)
    ]
    if not articles:
        return dump_tool_result(_no_answer(outcome))
    return dump_tool_result(
        {"status": outcome.status, "answer_available": True, "articles": articles}
    )


# --- tickets (docs/12 §2 `ticket.create_ticket`, `ticket.escalate`) ------------------------------

TICKET_TEXT_MAX: Final = 2000  # kb-tkt-2 api/ticket.py: `issue: text(1, 2000)`
TICKET_SUMMARY_MAX: Final = 140  # kb-tkt-2 api/ticket.py: `summary: text(1, 140)` (both methods)
TICKET_ID_MAX: Final = 140  # docs/12 §2: IDs are opaque strings of 1-140 chars

# Fixed per-`handoff_status` guidance (OC-8). Only the server's own value is echoed; none of
# these texts claims a completed handoff except the one for the server-reported live handoff.
HANDOFF_MESSAGES: Final[dict[str, str]] = {
    "requested": (
        "A person has been asked to help. Nobody has joined yet: tell the caller the request "
        "was placed, not that they are now speaking with a person."
    ),
    "queued": (
        "The request is in the queue for a person to follow up. Nobody has joined yet: tell the "
        "caller the request was placed, not that they are now speaking with a person."
    ),
    "transferred": "The server confirms that a person has taken over the conversation.",
    "failed": "The handoff did not succeed. Say so once and offer another way to help.",
}
_HANDOFF_DISABLED_TAIL: Final = (
    "No person can join this call. Do not ask the caller to hold or wait, do not say anyone "
    "is connecting or joining, and do not promise that staff will contact them or when."
)
# Disabled-mode guidance for a `requested`/`queued` result, whatever the request type.
HANDOFF_DISABLED_CALLBACK_MESSAGE: Final = (
    "Your callback request was recorded. " + _HANDOFF_DISABLED_TAIL
)
HANDOFF_DISABLED_MESSAGE_RECORDED: Final = "The message was recorded. " + _HANDOFF_DISABLED_TAIL
HANDOFF_DISABLED_REQUEST_MESSAGE: Final = "The request was recorded. " + _HANDOFF_DISABLED_TAIL
# A warm_transfer that got past the schema already logged a ticket: do not invite a second
# escalate call that would duplicate it.
HANDOFF_DISABLED_MESSAGE: Final = (
    "No live transfer is available right now, so no person can join this call. "
    "The request has been logged for the team. Do not ask the caller to hold "
    "or say anyone is connecting or joining, and do not promise that staff will "
    "contact them or when. The request is already logged: do not call escalate again "
    "for it, and do not offer a second callback or message request."
)
_HANDOFF_DISABLED_BY_TYPE: Final[dict[str, str]] = {
    "callback": HANDOFF_DISABLED_CALLBACK_MESSAGE,
    "message": HANDOFF_DISABLED_MESSAGE_RECORDED,
    "warm_transfer": HANDOFF_DISABLED_MESSAGE,
}


class KeyLedger:
    """One ``Idempotency-Key`` per logical call (docs/12 §2), held by the runtime per session.

    A call is identified by its method and validated business fields. "Open before send, close
    only on settle": :meth:`key_for` marks the operation open BEFORE the first send, and only a
    response for which ``contract.settles`` is true closes it. A cancellation, an exception, a
    timeout or a non-settling answer therefore leaves it open: an identical call is a retry of
    the same logical call and reuses the key, so the server replays instead of writing twice.
    The one exception is a definite, non-retryable refusal of the FIRST send (no earlier attempt
    that may have landed): nothing executed, so the key is released.
    """

    def __init__(self) -> None:
        self._keys: dict[str, str] = {}
        self._sending: set[str] = set()  # sent, no response seen yet
        self._ambiguous: set[str] = set()  # an attempt that may have landed has no settling answer

    @staticmethod
    def _identity(method: str, params: Mapping[str, Any]) -> str:
        canonical = json.dumps([method, dict(params)], sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    def key_for(self, method: str, params: Mapping[str, Any]) -> str:
        """The key to send. Marks the operation open now; call it immediately before sending."""
        identity = self._identity(method, params)
        if identity in self._sending:
            # An earlier send of this operation never produced a response (cancelled, raised).
            self._ambiguous.add(identity)
        self._sending.add(identity)
        return self._keys.setdefault(identity, new_idempotency_key())

    def settle(self, method: str, params: Mapping[str, Any], outcome: CallOutcome) -> None:
        identity = self._identity(method, params)
        if outcome.idempotency_key is not None and outcome.idempotency_key != self._keys.get(
            identity
        ):
            # A late reply for an older key (an overlapping send, an interrupted tool task): it
            # settled that key's operation, not the current one, and touches nothing here.
            return
        self._sending.discard(identity)  # a response arrived for the latest send
        if outcome.status in UNCERTAIN_STATUSES:
            self._ambiguous.add(identity)
            return
        if settles(outcome):  # executed/replayed, or proven not executed: the key is spent
            self._keys.pop(identity, None)
            self._ambiguous.discard(identity)
            return
        if identity in self._ambiguous:
            return  # a refusal of a retry says nothing about the attempt that may have landed
        if outcome.status in ERROR_STATUSES and outcome.retryable:
            return
        self._keys.pop(identity, None)

    def __len__(self) -> int:
        return len(self._keys)


def _bounded(value: object, max_len: int) -> str | None:
    """Stripped text of 1..max_len chars, else ``None``."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if 1 <= len(value) <= max_len else None


def _invalid_arguments() -> str:
    return dump_tool_result(
        tool_result(CallOutcome(method="", status="rejected", code="invalid_arguments"))
    )


def _unconfirmed(outcome: CallOutcome) -> CallOutcome:
    # A success envelope whose data is unusable: the write may have happened, so the outcome
    # stays open (never success, never "nothing written"); the key is kept for the retry.
    return replace(outcome, status="unknown", data={})


Projection = Callable[[dict[str, Any]], dict[str, Any] | None]


async def _keyed_call(
    client: FrappeClient,
    ledger: KeyLedger,
    method: str,
    params: dict[str, Any],
    project: Projection,
    *,
    error_messages: Mapping[str, str] | None = None,
    on_outcome: Callable[[CallOutcome, dict[str, Any] | None], None] | None = None,
    refusal_generation: int | None = None,
    handoff_enabled: bool = True,
    max_attempts: int | None = None,
) -> str:
    """Run one logical keyed call and return the model-facing result. ``project`` maps success
    data to the model-safe fields, or ``None`` when the data is unusable. ``on_outcome`` is the
    runtime's own observer (trusted state, never model text): it gets the settled outcome and
    the projected data."""
    # max_attempts is passed only when a caller sets it: the client default stands otherwise
    limit: dict[str, Any] = {} if max_attempts is None else {"max_attempts": max_attempts}
    outcome = await client.call(
        method, params, idempotency_key=ledger.key_for(method, params), **limit
    )
    data = project(outcome.data) if outcome.succeeded else None
    if outcome.succeeded and data is None:
        outcome = _unconfirmed(outcome)
    ledger.settle(method, params, outcome)
    if on_outcome is not None:
        on_outcome(outcome, data)
    if refusal_generation is not None and _verification_gone(client, outcome, refusal_generation):
        return _verification_required()
    if data is None:
        result = tool_result(outcome)
        if error_messages and outcome.code is not None and outcome.code in error_messages:
            result["message"] = error_messages[outcome.code]
        return dump_tool_result(result)
    result = tool_result(outcome, data)
    handoff_status = data.get("handoff_status")
    if isinstance(handoff_status, str):
        if not handoff_enabled and handoff_status in ("requested", "queued"):
            result["message"] = _HANDOFF_DISABLED_BY_TYPE.get(
                str(params.get("request_type")), HANDOFF_DISABLED_REQUEST_MESSAGE
            )
        else:
            result["message"] = HANDOFF_MESSAGES[handoff_status]
    return dump_tool_result(result)


def _ticket_data(data: dict[str, Any]) -> dict[str, Any] | None:
    ticket_id = _bounded(data.get("ticket_id"), TICKET_ID_MAX)
    if ticket_id is None:
        return None
    projected: dict[str, Any] = {"ticket_id": ticket_id}
    ticket_status = _bounded(data.get("status"), TICKET_ID_MAX)
    if ticket_status is not None:
        projected["ticket_status"] = ticket_status
    return projected


LIVE_RECIPIENTS_MAX: Final = 1000
ESCALATION_CAP_MESSAGE: Final = (
    "No one else can join this call now. Offer a callback or a message instead."
)
ESCALATION_UNAVAILABLE_MESSAGE: Final = (
    "A person cannot be connected to this call right now, so nothing was sent. "
    "Offer a callback or a message instead."
)
# The refused result of a warm transfer past the call's live-escalation cap (no Frappe call made).
ESCALATION_CAP_RESULT: Final = dump_tool_result(
    {
        "status": "rejected",
        "code": "escalation_cap",
        "retryable": False,
        "message": ESCALATION_CAP_MESSAGE,
    }
)
# A warm transfer while the machine would not accept one (a transfer is pending, a person is on the
# call, or a recovery is under way): refused before any Frappe call (P-155).
ESCALATION_UNAVAILABLE_RESULT: Final = dump_tool_result(
    {
        "status": "rejected",
        "code": "escalation_unavailable",
        "retryable": False,
        "message": ESCALATION_UNAVAILABLE_MESSAGE,
    }
)


# The server's escalation number `n` is a whole number 1..1000000 (api/ticket.py; calls.py `n`).
ESCALATION_N_MAX: Final = 1_000_000


def live_n_of(data: Mapping[str, Any] | None) -> int | None:
    """The server's escalation number ``n`` from a committed warm transfer, or ``None`` when it is
    missing or not a whole number in 1..1000000 (a boolean is not a number here). Only the trusted
    result carries it: the model's text never does, and the worker's own count is not used."""
    if data is None:
        return None
    value = data.get("n")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 1 <= value <= ESCALATION_N_MAX else None


def live_recipients_of(data: Mapping[str, Any] | None) -> int | None:
    """The server's ``live_recipients`` from a committed escalation, or ``None`` when it is missing
    or not a whole number in 0..1000 (a boolean is not a number here)."""
    if data is None:
        return None
    value = data.get("live_recipients")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= LIVE_RECIPIENTS_MAX else None


class EscalationGate(Protocol):
    """The call's live-escalation gate (supervisor-backed): the cap check before a warm transfer,
    and the committed escalation's recipients. The model never sees either."""

    def at_cap(self) -> bool: ...

    def escalation_allowed(self) -> bool: ...

    def warm_lock(self) -> asyncio.Lock:
        """The call's lock for the warm-transfer path (P-155): one warm transfer at a time."""
        ...

    async def capped(self) -> None: ...

    async def escalated(self, ticket_id: str, n: int | None, recipients: int | None) -> str | None:
        """A committed warm transfer. Returns the guidance the tool result must carry instead of
        its own (the line the caller hears next), or ``None``."""
        ...


def with_guidance(result: str, message: str) -> str:
    """The tool result ``result`` with ``message`` as its guidance to the model."""
    shown: dict[str, Any] = json.loads(result)
    shown["message"] = message
    return dump_tool_result(shown)


def _escalation_data(data: dict[str, Any]) -> dict[str, Any] | None:
    ticket_id = _bounded(data.get("ticket_id"), TICKET_ID_MAX)
    handoff_status = data.get("handoff_status")
    if (
        ticket_id is None
        or not isinstance(handoff_status, str)  # a list or dict is not hashable
        or handoff_status not in HANDOFF_STATUSES
    ):
        return None
    projected: dict[str, Any] = {"ticket_id": ticket_id, "handoff_status": handoff_status}
    callback_ref = _bounded(data.get("callback_ref"), TICKET_ID_MAX)
    if callback_ref is not None:
        projected["callback_ref"] = callback_ref
    return projected


async def create_ticket(
    client: FrappeClient, ledger: KeyLedger, category: str, issue: str, summary: str
) -> str:
    """Create a ticket for the caller. Only category (one of :data:`TICKET_CATEGORIES`), issue
    and summary are sent; priority, team and assignee come from the server's deterministic rules
    (docs/12 §5)."""
    cleaned = category.strip() if isinstance(category, str) else None
    params = {
        "category": cleaned if cleaned in TICKET_CATEGORIES else None,
        "issue": _bounded(issue, TICKET_TEXT_MAX),
        "summary": _bounded(summary, TICKET_SUMMARY_MAX),
    }
    if None in params.values():
        return _invalid_arguments()
    return await _keyed_call(client, ledger, "ticket.create_ticket", params, _ticket_data)


async def request_table(
    client: FrappeClient,
    ledger: KeyLedger,
    outlet_code: str,
    local_date: str,
    local_time: str,
    party_size: int,
    notes: str | None = None,
    *,
    business_timezone: str = DEFAULT_BUSINESS_TIMEZONE,
) -> str:
    """Send a restaurant table request (S3-1) as ``ticket.create_ticket`` with a dining block.
    The server records a booking-category ticket, never an Appointment: nothing is reserved by this
    call. Only the outlet code, the local day and time (sent as RFC3339 with the business zone's
    offset), the party size (1..DINING_MAX_PARTY_SIZE) and optional notes are sent."""
    day = local_date.strip() if isinstance(local_date, str) else ""
    clock = local_time.strip() if isinstance(local_time, str) else ""
    party = party_size if isinstance(party_size, int) and not isinstance(party_size, bool) else 0
    if (
        outlet_code not in service_catalogue.OUTLET_CODES
        or not service_catalogue.LOCAL_DATE_RE.fullmatch(day)
        or not service_catalogue.LOCAL_TIME_RE.fullmatch(clock)
        or not 1 <= party <= service_catalogue.DINING_MAX_PARTY_SIZE
    ):
        return _invalid_arguments()
    try:
        local_day = date.fromisoformat(day)
    except ValueError:
        return _invalid_arguments()
    hour, minute = (int(part) for part in clock.split(":"))
    moment = datetime.combine(local_day, time(hour, minute), tzinfo=load_zone(business_timezone))
    issue = "Restaurant table request."
    if notes is not None and notes.strip():
        bounded = _bounded(notes, service_catalogue.TABLE_NOTES_MAX)
        if bounded is None:
            return _invalid_arguments()
        issue = bounded
    params: dict[str, Any] = {
        "category": "booking",
        "issue": issue,
        "summary": "Restaurant table request",
        "request": {
            "kind": "dining",
            "outlet": outlet_code,
            "time": moment.isoformat(timespec="seconds"),
            "party_size": party,
        },
    }
    return await _keyed_call(client, ledger, "ticket.create_ticket", params, _ticket_data)


async def request_room_stay(
    client: FrappeClient,
    ledger: KeyLedger,
    room_code: str,
    check_in: str,
    nights: int,
    guests: int,
    notes: str | None = None,
) -> str:
    """Send a room-stay reservation request (S3-1) as ``ticket.create_ticket`` with a room_stay
    block. The server records a booking-category ticket for the front desk, never an Appointment or
    Event: nothing is reserved by this call. Only the room code, the check-in day (YYYY-MM-DD,
    business local), the number of nights, the guest count (1..the room's capacity) and optional
    notes are sent. A room stay is a date, not an instant, so no timezone is involved."""
    day = check_in.strip() if isinstance(check_in, str) else ""
    room_guests = guests if type(guests) is int else 0
    room_nights = nights if type(nights) is int else 0
    if (
        room_code not in service_catalogue.ROOM_CODES
        or not service_catalogue.LOCAL_DATE_RE.fullmatch(day)
        or not 1 <= room_nights <= service_catalogue.ROOM_MAX_NIGHTS
        or not 1 <= room_guests <= service_catalogue.ROOM_CAPACITY[room_code]
    ):
        return _invalid_arguments()
    try:
        date.fromisoformat(day)
    except ValueError:
        return _invalid_arguments()
    issue = "Room stay request."
    if notes is not None and notes.strip():
        bounded = _bounded(notes, service_catalogue.TABLE_NOTES_MAX)
        if bounded is None:
            return _invalid_arguments()
        issue = bounded
    params: dict[str, Any] = {
        "category": "booking",
        "issue": issue,
        "summary": "Room stay request",
        "request": {
            "kind": "room_stay",
            "room_type": room_code,
            "check_in": day,
            "nights": room_nights,
            "guests": room_guests,
        },
    }
    return await _keyed_call(client, ledger, "ticket.create_ticket", params, _ticket_data)


async def escalate(
    client: FrappeClient,
    ledger: KeyLedger,
    request_type: str,
    summary: str,
    existing_ticket_id: str | None = None,
    warm_tickets: set[str] | None = None,
    *,
    handoff_enabled: bool = True,
    category: str = "ambiguous",
    on_warm_committed: Callable[[str, int | None, int | None], None] | None = None,
    max_attempts: int | None = None,
    on_callback_committed: Callable[[str], None] | None = None,
) -> str:
    """Ask for human help (callback, message, simulated or warm handoff). The result reports the
    server's ``handoff_status`` verbatim; nothing here claims a handoff the server did not report
    (OC-8). With ``existing_ticket_id`` the runtime must hold a current verification, otherwise
    nothing is sent (OC-23; the server enforces the same rule). ``category`` (one of
    :data:`TICKET_CATEGORIES`) sets the stored type of a new ticket on the server.

    ``on_warm_committed`` receives, for each warm transfer this call committed, the server's ticket
    ID (always a string), and its escalation number ``n`` and ``live_recipients``, each ``None``
    when the server's value is missing or malformed. It is the runtime's observer only: the
    model-facing result never carries those values."""
    summary_text = _bounded(summary, TICKET_SUMMARY_MAX)
    if (
        request_type not in ESCALATION_REQUEST_TYPES
        or summary_text is None
        or category not in TICKET_CATEGORIES
    ):
        return _invalid_arguments()
    params: dict[str, Any] = {
        "request_type": request_type,
        "summary": summary_text,
        "category": category,
    }
    if existing_ticket_id is not None and existing_ticket_id.strip():
        ticket_ref = _bounded(existing_ticket_id, TICKET_ID_MAX)
        if ticket_ref is None:
            return _invalid_arguments()
        if not client.session.is_verified():
            code = "session_ended" if client.session.ended else "verification_required"
            return dump_tool_result(
                tool_result(CallOutcome(method="", status="rejected", code=code))
            )
        params["existing_ticket_id"] = ticket_ref

    def record(outcome: CallOutcome, data: dict[str, Any] | None) -> None:
        # The set of tickets THIS session escalated as `warm_transfer`, taken from the trusted
        # tool result (the server ticket ID and the type that was actually sent), never from
        # model text. The latest escalation of a ticket decides, as on the server.
        if data is None or not outcome.succeeded:
            return
        if (
            request_type == "callback"
            and on_callback_committed is not None
            and data["handoff_status"] in ("requested", "queued")
        ):
            on_callback_committed(data["ticket_id"])  # S1-4c G2: the ticket can take a name
        if warm_tickets is None:
            return
        ticket_id = data["ticket_id"]
        if request_type == "warm_transfer":
            # `WarmTickets` records the server's commit order of this escalation (its operation's
            # identity and creation time), not the moment this response was processed.
            add_escalation = getattr(warm_tickets, "add_escalation", None)
            if add_escalation is not None:
                add_escalation(ticket_id, outcome.operation_id, outcome.data)
            else:
                warm_tickets.add(ticket_id)
            if on_warm_committed is not None:
                n = live_n_of(outcome.data)
                on_warm_committed(ticket_id, n, live_recipients_of(outcome.data))
        else:
            warm_tickets.discard(ticket_id)

    return await _keyed_call(
        client,
        ledger,
        "ticket.escalate",
        params,
        _escalation_data,
        on_outcome=record,
        handoff_enabled=handoff_enabled,
        max_attempts=max_attempts,
    )


# --- profile (docs/12 §1.7, §2 `customer.get_my_profile`, `customer.update_profile_field`) -----

PROFILE_ID_MAX: Final = 140
PROFILE_VALUE_MAX: Final = 140  # api/customer.py: `value: text(1, 140)`
PROFILE_VERSION_MAX: Final = 64  # api/customer.py: `expected_version: text(1, 64)`
PROFILE_HISTORY_LIMIT: Final = 20  # profile.py: `HISTORY_LIMIT = 20`
PROFILE_VERSION_CONFLICT_MESSAGE: Final = (
    "The profile changed since it was last read. Nothing was changed. "
    "Read the profile again with get_my_profile before trying to update."
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _require_verified(client: FrappeClient, clock: Callable[[], datetime]) -> str | None:
    if client.session.is_verified(clock()):
        return None
    code = "session_ended" if client.session.ended else "profile_verification_required"
    return dump_tool_result(tool_result(CallOutcome(method="", status="rejected", code=code)))


def _verification_required() -> str:
    outcome = CallOutcome(method="", status="rejected", code="profile_verification_required")
    return dump_tool_result(tool_result(outcome))


def _verification_gone(client: FrappeClient, outcome: CallOutcome, generation: int) -> bool:
    """A verified-only profile call refused with 403 `policy_refused`: docs/12 §1.9 says that for
    the profile methods this means the verification is no longer current (anonymous, expired, idle
    or invalidated). Drop the local verified state (``ever_verified`` is kept); no retry.

    ``generation`` is the session's identity read when the request was sent. A refusal that
    arrives after a newer credential was adopted (a re-verification during the call) describes
    the old verification: the new one stays and the refusal is an ordinary rejection."""
    if outcome.status == "rejected" and outcome.code == "policy_refused":
        return client.session.clear_verification_if(generation)
    return False


def _history_names(raw: object) -> list[str] | None:
    if not isinstance(raw, list):
        return None
    names: list[str] = []
    for item in raw[:PROFILE_HISTORY_LIMIT]:
        name = _bounded(item, PROFILE_ID_MAX)
        if name is None:
            return None
        names.append(name)
    return names


def _profile_data(data: dict[str, Any]) -> dict[str, Any] | None:
    """Allow-listed fields only (profile.py `profile_of`). Never email, phone or last_name."""
    contact_id = _bounded(data.get("contact_id"), PROFILE_ID_MAX)
    version = _bounded(data.get("version"), PROFILE_VERSION_MAX)
    if contact_id is None or version is None:
        return None
    raw_customer = data.get("customer_id")
    if raw_customer is None:
        customer_id: str | None = None
    elif isinstance(raw_customer, str):
        if raw_customer.strip():
            customer_id = _bounded(raw_customer, PROFILE_ID_MAX)
            if customer_id is None:
                return None
        else:
            customer_id = None
    else:
        return None
    raw_display_name = data.get("display_name")
    if not isinstance(raw_display_name, str):
        return None
    display_name = raw_display_name.strip()
    if len(display_name) > PROFILE_VALUE_MAX:
        return None
    raw_pref = data.get("contact_preference")
    if not isinstance(raw_pref, str) or (raw_pref != "" and raw_pref not in CONTACT_PREFERENCES):
        return None
    raw_history = data.get("history")
    if not isinstance(raw_history, dict):
        return None
    tickets = _history_names(raw_history.get("tickets"))
    appointments = _history_names(raw_history.get("appointments"))
    if tickets is None or appointments is None:
        return None
    return {
        "customer_id": customer_id,
        "display_name": display_name,
        "contact_preference": raw_pref,
        "history": {"tickets": tickets, "appointments": appointments},
        "version": version,
    }


def _profile_update_data(data: dict[str, Any]) -> dict[str, Any] | None:
    """Allow-listed fields only (profile.py `update_result`)."""
    contact_id = _bounded(data.get("contact_id"), PROFILE_ID_MAX)
    field = data.get("field")
    updated_value = data.get("updated_value")
    version = _bounded(data.get("version"), PROFILE_VERSION_MAX)
    if (
        contact_id is None
        or field not in PROFILE_FIELDS
        or not isinstance(updated_value, str)
        or version is None
    ):
        return None
    cleaned_value = updated_value.strip()
    if len(cleaned_value) > PROFILE_VALUE_MAX:
        return None
    return {
        "field": field,
        "updated_value": cleaned_value,
        "version": version,
    }


async def get_my_profile(client: FrappeClient, *, clock: Callable[[], datetime] = _utc_now) -> str:
    """Read the verified caller's own allow-listed profile (docs/12 §1.7)."""
    refused = _require_verified(client, clock)
    if refused is not None:
        return refused
    generation = client.session.generation  # the verification this request is sent under
    outcome = await client.call("customer.get_my_profile")
    if _verification_gone(client, outcome, generation):
        return _verification_required()
    data = _profile_data(outcome.data) if outcome.succeeded else None
    if outcome.succeeded and data is None:
        outcome = replace(outcome, status="failed", code="invalid_response", data={})
    return dump_tool_result(tool_result(outcome, data))


async def update_profile_field(
    client: FrappeClient,
    ledger: KeyLedger,
    field: str,
    value: str,
    expected_version: str,
    *,
    clock: Callable[[], datetime] = _utc_now,
) -> str:
    """Update one allow-listed field (``display_name`` or ``contact_preference``) on the
    verified caller's profile with optimistic concurrency (docs/12 §1.7)."""
    cleaned_value = _bounded(value, PROFILE_VALUE_MAX)
    version = _bounded(expected_version, PROFILE_VERSION_MAX)
    if field not in PROFILE_FIELDS or cleaned_value is None or version is None:
        return _invalid_arguments()
    if field == "contact_preference" and cleaned_value not in CONTACT_PREFERENCES:
        return _invalid_arguments()
    if field == "display_name" and not cleaned_value.isprintable():
        return _invalid_arguments()
    refused = _require_verified(client, clock)
    if refused is not None:
        return refused
    params = {"field": field, "value": cleaned_value, "expected_version": version}
    generation = client.session.generation  # the verification this request is sent under
    return await _keyed_call(
        client,
        ledger,
        "customer.update_profile_field",
        params,
        _profile_update_data,
        error_messages={"version_conflict": PROFILE_VERSION_CONFLICT_MESSAGE},
        refusal_generation=generation,
    )
