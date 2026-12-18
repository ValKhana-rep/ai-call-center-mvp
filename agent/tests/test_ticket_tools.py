"""R4 (a), (b), (d): ``create_ticket`` and ``escalate`` against the contract fake.

Assertions on tool result content and on what reached the fake, never on model prose.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest

from receptionist.config import ApiCredential
from receptionist.contract import CLIENT_CODES, ERROR_CODES, UNCERTAIN_MESSAGE
from receptionist.frappe_client import FrappeClient
from receptionist.secrets import Secret
from receptionist.tools import (
    HANDOFF_DISABLED_CALLBACK_MESSAGE,
    HANDOFF_DISABLED_MESSAGE,
    HANDOFF_DISABLED_MESSAGE_RECORDED,
    HANDOFF_DISABLED_REQUEST_MESSAGE,
    HANDOFF_MESSAGES,
    KeyLedger,
    create_ticket,
    escalate,
)
from tests.conftest import BASE_URL, SESSION_TOKEN
from tests.contract_fake import ERRORS, FakeSessionState, FakeSite, FakeTicket

CREATE = "/api/method/ai_call_center.api.ticket.create_ticket"
ESCALATE = "/api/method/ai_call_center.api.ticket.escalate"
CONTACT = "CONT-SYN-0001"


def verify(client: FrappeClient, site: FakeSite, *, server_current: bool = True) -> None:
    """Simulate R3's runtime after ``complete_verification`` (synthetic contact)."""
    site.sessions[SESSION_TOKEN] = FakeSessionState(contact=CONTACT, verified=server_current)
    client.session.set(
        Secret(SESSION_TOKEN), verified_until=datetime.now(UTC) + timedelta(minutes=15)
    )


async def new_ticket(client: FrappeClient, ledger: KeyLedger, **overrides: str) -> dict[str, Any]:
    args = {"category": "faq", "issue": "Synthetic issue", "summary": "Synthetic summary"}
    args.update(overrides)
    result: dict[str, Any] = json.loads(await create_ticket(client, ledger, **args))
    return result


def keys(site: FakeSite, path: str) -> list[str | None]:
    return [r.headers.get("idempotency-key") for r in site.requests if r.path == path]


# --- (a)/(b) create_ticket ---------------------------------------------------------------------


async def test_create_ticket_anonymous_is_unlinked_and_reports_only_safe_fields(
    client: FrappeClient, site: FakeSite
) -> None:
    result = await new_ticket(client, KeyLedger(), category="  sensitive ")
    assert result == {
        "status": "committed",
        "data": {"ticket_id": "HD-00001", "ticket_status": "Open"},
    }
    (ticket,) = site.tickets
    assert ticket.customer is None  # OC-23: anonymous session -> unlinked ticket
    # From the server's deterministic rule (`ticket_rules.CATEGORY_DEFAULTS`), not the caller.
    assert (ticket.priority, ticket.team) == ("High", "Front Desk")
    sent = site.requests[0]
    assert sent.path == CREATE
    assert sent.params == {
        "category": "sensitive",
        "issue": "Synthetic issue",
        "summary": "Synthetic summary",
    }
    assert sent.headers["x-ai-session"] == SESSION_TOKEN
    assert sent.headers["idempotency-key"]


async def test_create_ticket_verified_is_linked(client: FrappeClient, site: FakeSite) -> None:
    verify(client, site)
    assert (await new_ticket(client, KeyLedger()))["status"] == "committed"
    assert site.tickets[0].customer == CONTACT


@pytest.mark.parametrize(
    "overrides",
    [
        {"category": " "},
        {"issue": ""},
        {"issue": "x" * 2001},
        {"summary": "x" * 141},  # kb-tkt-2: `summary: text(1, 140)`
        {"category": "complaint"},  # not one of the five server categories
        {"category": "general"},
        {"category": "FAQ"},
    ],
)
async def test_invalid_ticket_arguments_are_refused_without_a_request(
    client: FrappeClient, site: FakeSite, overrides: dict[str, str]
) -> None:
    result = await new_ticket(client, KeyLedger(), **overrides)
    assert result == {
        "status": "rejected",
        "code": "invalid_arguments",
        "retryable": False,
        "message": CLIENT_CODES["invalid_arguments"],
    }
    assert site.requests == []


async def test_ticket_methods_require_the_receptionist_role(site: FakeSite) -> None:
    site.add_principal(
        "synthetic-agent-key", "synthetic-agent-secret", "agent@example.test", "Agent"
    )
    staff = ApiCredential(
        principal="agent",
        api_key=Secret("synthetic-agent-key"),
        api_secret=Secret("synthetic-agent-secret"),
    )
    async with FrappeClient(BASE_URL, staff, transport=site.transport()) as other:
        for method, params in (
            ("ticket.create_ticket", {"category": "faq", "issue": "i", "summary": "s"}),
            ("ticket.escalate", {"request_type": "callback", "summary": "s"}),
        ):
            outcome = await other.call(method, params)
            assert (outcome.http_status, outcome.code) == (403, "forbidden")
    assert site.tickets == []


async def test_unknown_fields_are_rejected_by_the_fake(
    client: FrappeClient, site: FakeSite
) -> None:
    for method, params in (
        (
            "ticket.create_ticket",
            {"category": "faq", "issue": "i", "summary": "s", "priority": "1"},
        ),
        (
            "ticket.create_ticket",
            {"category": "faq", "issue": "i", "summary": "s", "assignee": "x"},
        ),
        ("ticket.escalate", {"request_type": "callback", "summary": "s", "team": "x"}),
        ("ticket.escalate", {"request_type": "live_phone", "summary": "s"}),
    ):
        outcome = await client.call(method, params)
        assert (outcome.http_status, outcome.code) == (400, "invalid_request")
    assert site.tickets == []


@pytest.mark.parametrize(
    "params",
    [
        {"category": "general", "issue": "i", "summary": "s"},
        {"category": "FAQ", "issue": "i", "summary": "s"},
        {"category": "faq", "issue": "i", "summary": "s" * 141},
        {"category": "faq", "issue": "i", "summary": "s", "team": "Billing"},
        {"category": "faq", "issue": "i", "summary": "s", "contact": "CONT-SYN-0002"},
        {"category": "faq", "issue": "i", "summary": "s", "customer": "CUST-SYN-0002"},
        {"category": "faq", "issue": "i", "summary": "s", "ticket_type": "Incident"},
    ],
)
async def test_fake_refuses_unknown_category_and_injected_fields_like_the_server(
    client: FrappeClient, site: FakeSite, params: dict[str, str]
) -> None:
    # kb-tkt-2: `category` is `choice(ticket_rules.CATEGORIES)` and unknown fields are rejected
    # by the boundary (E2E-22); both are 400 `invalid_request` with no ticket and no journal row.
    outcome = await client.call("ticket.create_ticket", params, idempotency_key="tk-inj")
    assert (outcome.http_status, outcome.code) == (400, "invalid_request")
    assert site.tickets == [] and site.journal == {}


@pytest.mark.parametrize(
    ("category", "team", "priority"),
    [
        ("faq", "Front Desk", "Low"),
        ("booking", "Front Desk", "Medium"),
        ("billing_complaint", "Front Desk", "Medium"),
        ("ambiguous", "Front Desk", "Medium"),
        ("sensitive", "Front Desk", "High"),
    ],
)
async def test_each_server_category_is_accepted_and_routed_by_the_server(
    client: FrappeClient, site: FakeSite, category: str, team: str, priority: str
) -> None:
    assert (await new_ticket(client, KeyLedger(), category=category))["status"] == "committed"
    (ticket,) = site.tickets
    assert (ticket.category, ticket.team, ticket.priority) == (category, team, priority)


async def test_missing_session_is_refused(site: FakeSite, client: FrappeClient) -> None:
    client.session.set(None)
    result = await new_ticket(client, KeyLedger())
    # SEC-02b: a missing session is 401 `unauthenticated` (`ai_session_required`).
    assert (result["status"], result["code"]) == ("rejected", "unauthenticated")
    assert site.tickets == []


# --- keyed journal: replay, conflict, one key per logical call -----------------------------


async def test_same_key_replays_and_changed_payload_conflicts(
    client: FrappeClient, site: FakeSite
) -> None:
    params = {"category": "faq", "issue": "i", "summary": "s"}
    first = await client.call("ticket.create_ticket", params, idempotency_key="tk-1")
    again = await client.call("ticket.create_ticket", params, idempotency_key="tk-1")
    assert first.status == again.status == "committed"
    assert again.operation_id == first.operation_id and again.data == first.data
    changed = await client.call(
        "ticket.create_ticket", {**params, "issue": "other"}, idempotency_key="tk-1"
    )
    assert (changed.http_status, changed.code) == (409, "idempotency_conflict")
    assert len(site.tickets) == 1


@pytest.mark.parametrize("uncertain", ["pending", "unknown"])
async def test_unconfirmed_creation_is_not_confirmed_and_retry_reuses_the_key(
    client: FrappeClient, site: FakeSite, uncertain: str
) -> None:
    ledger = KeyLedger()
    site.write_status = uncertain
    first = await new_ticket(client, ledger)
    assert first == {
        "status": uncertain,
        "message": UNCERTAIN_MESSAGE,
        "operation_id": "AIOP-00001",
    }
    assert "ticket_id" not in json.dumps(first)
    # The model retries the same logical call: same key, the server replays, no second ticket.
    second = await new_ticket(client, ledger)
    assert second["status"] == uncertain
    site.finalize_operations()
    third = await new_ticket(client, ledger)
    assert third == {
        "status": "committed",
        "data": {"ticket_id": "HD-00001", "ticket_status": "Open"},
    }
    created = keys(site, CREATE)
    assert len(created) == 3 and len(set(created)) == 1
    assert len(site.tickets) == 1
    # Committed: the key is released, so a later identical request is a new logical call.
    assert len(ledger) == 0
    site.write_status = "committed"
    await new_ticket(client, ledger)
    assert len(set(keys(site, CREATE))) == 2


async def test_lost_responses_end_unknown_and_the_retry_replays_without_duplicate(
    client: FrappeClient, site: FakeSite
) -> None:
    ledger = KeyLedger()
    # Both attempts reach the server and commit once; both responses are lost.
    site.fail_after.extend([httpx2.ReadTimeout("lost"), httpx2.ReadTimeout("lost")])
    first = await new_ticket(client, ledger)
    assert first == {"status": "unknown", "message": UNCERTAIN_MESSAGE}
    second = await new_ticket(client, ledger)
    assert second["status"] == "committed"
    assert second["data"]["ticket_id"] == "HD-00001"
    assert len(set(keys(site, CREATE))) == 1
    assert len(site.tickets) == 1


async def test_retryable_error_keeps_the_key_and_final_error_releases_it(
    client: FrappeClient, site: FakeSite
) -> None:
    ledger = KeyLedger()
    site.forced_error = "unavailable"
    await new_ticket(client, ledger)
    site.forced_error = None
    await new_ticket(client, ledger)
    assert len(set(keys(site, CREATE))) == 1
    site.forced_error = "policy_refused"
    await new_ticket(client, ledger, summary="different")
    assert len(ledger) == 0


async def test_committed_without_ticket_id_is_unknown_and_keeps_the_key(
    client: FrappeClient, site: FakeSite
) -> None:
    ledger = KeyLedger()
    site.raw_response = httpx2.Response(
        200, json={"message": {"status": "committed", "correlation_id": "c" * 8, "data": {}}}
    )
    result = await new_ticket(client, ledger)
    assert result == {"status": "unknown", "message": UNCERTAIN_MESSAGE}
    site.raw_response = None
    await new_ticket(client, ledger)
    assert len(set(keys(site, CREATE))) == 1


@pytest.mark.parametrize("code", sorted(ERRORS))
async def test_every_error_is_model_safe(client: FrappeClient, site: FakeSite, code: str) -> None:
    site.forced_error = code
    _, status, retryable = ERRORS[code]
    assert await new_ticket(client, KeyLedger()) == {
        "status": status,
        "code": code,
        "retryable": retryable,
        "message": ERROR_CODES[code].model_message,
    }
    sent = len(site.requests)
    result = json.loads(await escalate(client, KeyLedger(), "callback", "Synthetic summary"))
    if code == "session_expired":
        # R3: the server ended the session; the runtime drops it and sends nothing more.
        assert client.session.ended and len(site.requests) == sent
        assert result == {
            "status": "rejected",
            "code": "session_ended",
            "retryable": False,
            "message": CLIENT_CODES["session_ended"],
        }
    else:
        assert result == {
            "status": status,
            "code": code,
            "retryable": retryable,
            "message": ERROR_CODES[code].model_message,
        }


# --- (a)/(b)/(d) escalate ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("request_type", "handoff_status"),
    [
        # kb-tkt-2 `api/ticket.py` HANDOFF_STATUS.
        ("callback", "requested"),
        ("message", "queued"),
        ("transfer_simulated", "queued"),
        ("warm_transfer", "requested"),
    ],
)
async def test_anonymous_escalation_creates_an_unlinked_ticket(
    client: FrappeClient, site: FakeSite, request_type: str, handoff_status: str
) -> None:
    text = await escalate(client, KeyLedger(), request_type, "Caller wants a person")
    result = json.loads(text)
    assert result["status"] == "committed"
    assert result["data"]["ticket_id"] == "HD-00001"
    assert result["data"]["handoff_status"] == handoff_status
    assert result["message"] == HANDOFF_MESSAGES[handoff_status]
    assert "transferred" not in text.lower()
    (ticket,) = site.tickets
    assert ticket.customer is None and ticket.escalations == [request_type]
    assert site.requests[0].params == {
        "request_type": request_type,
        "summary": "Caller wants a person",
        "category": "ambiguous",
    }


async def test_escalate_category_is_sent_and_an_unknown_one_is_refused_before_sending(
    client: FrappeClient, site: FakeSite
) -> None:
    """The optional escalate category is one of the server's categories; it is sent as given, and an
    unknown one is refused by the runtime without a request (the server would refuse it too)."""
    result = json.loads(
        await escalate(
            client, KeyLedger(), "callback", "Call me back", category="billing_complaint"
        )
    )
    assert result["status"] == "committed"
    assert site.requests[-1].params["category"] == "billing_complaint"
    sent = len(site.requests)
    refused = json.loads(
        await escalate(client, KeyLedger(), "callback", "Call me back", category="general")
    )
    assert (refused["status"], refused["code"]) == ("rejected", "invalid_arguments")
    assert len(site.requests) == sent


async def test_callback_reference_is_reported(client: FrappeClient) -> None:
    result = json.loads(await escalate(client, KeyLedger(), "callback", "Call me back"))
    assert result["data"] == {
        "ticket_id": "HD-00001",
        "handoff_status": "requested",
        "callback_ref": "CB-AIOP-00001",
    }


@pytest.mark.parametrize("handoff_status", ["requested", "queued", "transferred", "failed"])
async def test_handoff_status_is_reported_exactly_as_returned(
    client: FrappeClient, site: FakeSite, handoff_status: str
) -> None:
    site.handoff_status = handoff_status
    text = await escalate(client, KeyLedger(), "warm_transfer", "Wants a person")
    result = json.loads(text)
    assert result["data"]["handoff_status"] == handoff_status
    assert result["message"] == HANDOFF_MESSAGES[handoff_status]
    # OC-8: the word appears only when the server itself returned it.
    assert ("transferred" in text.lower()) is (handoff_status == "transferred")


@pytest.mark.parametrize("handoff_status", ["requested", "queued"])
async def test_handoff_disabled_replaces_waiting_messages_with_followup_guidance(
    client: FrappeClient, site: FakeSite, handoff_status: str
) -> None:
    site.handoff_status = handoff_status
    text = await escalate(
        client, KeyLedger(), "warm_transfer", "Wants a person", handoff_enabled=False
    )
    result = json.loads(text)
    assert result["data"]["handoff_status"] == handoff_status
    assert result["message"] == HANDOFF_DISABLED_MESSAGE
    lower = result["message"].lower()
    assert "no live transfer" in lower
    assert "logged for the team" in lower
    assert "hold" in lower
    assert "will follow up" not in lower
    assert "do not promise that staff will contact them" in lower
    # The request is already logged: no invitation to a second (duplicate) escalate.
    assert "do not call escalate again" in lower
    assert "request_type callback or message" not in lower
    assert "transferred" not in text.lower()


@pytest.mark.parametrize("request_type", ["callback", "message"])
@pytest.mark.parametrize("handoff_status", ["requested", "queued"])
async def test_handoff_disabled_uses_request_specific_guidance(
    client: FrappeClient, site: FakeSite, request_type: str, handoff_status: str
) -> None:
    site.handoff_status = handoff_status
    text = await escalate(
        client, KeyLedger(), request_type, "Please call back", handoff_enabled=False
    )
    result = json.loads(text)
    assert result["data"]["handoff_status"] == handoff_status
    expected = {
        "callback": HANDOFF_DISABLED_CALLBACK_MESSAGE,
        "message": HANDOFF_DISABLED_MESSAGE_RECORDED,
    }[request_type]
    assert result["message"] == expected
    lower = result["message"].lower()
    assert "recorded" in lower
    assert "no person can join this call" in lower
    for banned in ("has been asked", "yet", "will follow up", "in the queue"):
        assert banned not in lower
    assert "do not promise that staff will contact them or when" in lower
    assert "do not ask the caller to hold or wait" in lower


@pytest.mark.parametrize("request_type", ["transfer_simulated"])
async def test_handoff_disabled_unmapped_request_type_uses_generic_recorded_guidance(
    client: FrappeClient, site: FakeSite, request_type: str
) -> None:
    site.handoff_status = "requested"
    text = await escalate(client, KeyLedger(), request_type, "Please help", handoff_enabled=False)
    result = json.loads(text)
    assert result["message"] == HANDOFF_DISABLED_REQUEST_MESSAGE
    lower = result["message"].lower()
    assert lower.startswith("the request was recorded.")
    assert "no person can join this call" in lower
    assert "do not ask the caller to hold or wait" in lower
    assert "do not promise that staff will contact them or when" in lower


@pytest.mark.parametrize("handoff_status", ["transferred", "failed"])
async def test_handoff_disabled_preserves_terminal_handoff_messages(
    client: FrappeClient, site: FakeSite, handoff_status: str
) -> None:
    site.handoff_status = handoff_status
    text = await escalate(
        client, KeyLedger(), "warm_transfer", "Wants a person", handoff_enabled=False
    )
    result = json.loads(text)
    assert result["message"] == HANDOFF_MESSAGES[handoff_status]


@pytest.mark.parametrize("bogus", ["connected", "TRANSFERRED", None, 7])
async def test_unrecognized_handoff_status_is_never_reported_as_success(
    client: FrappeClient, site: FakeSite, bogus: object
) -> None:
    site.raw_response = httpx2.Response(
        200,
        json={
            "message": {
                "status": "committed",
                "correlation_id": "c" * 8,
                "data": {"ticket_id": "HD-00009", "handoff_status": bogus},
            }
        },
    )
    text = await escalate(client, KeyLedger(), "warm_transfer", "Wants a person")
    assert json.loads(text) == {"status": "unknown", "message": UNCERTAIN_MESSAGE}
    assert "transferred" not in text.lower()


async def test_anonymous_escalate_with_existing_ticket_is_never_sent(
    client: FrappeClient, site: FakeSite
) -> None:
    result = json.loads(
        await escalate(client, KeyLedger(), "callback", "About my ticket", "HD-00001")
    )
    assert result == {
        "status": "rejected",
        "code": "verification_required",
        "retryable": False,
        "message": CLIENT_CODES["verification_required"],
    }
    assert site.requests == [] and site.tickets == []


async def test_expired_runtime_verification_blocks_existing_ticket(
    client: FrappeClient, site: FakeSite
) -> None:
    site.sessions[SESSION_TOKEN] = FakeSessionState(contact=CONTACT, verified=True)
    client.session.set(
        Secret(SESSION_TOKEN), verified_until=datetime.now(UTC) - timedelta(seconds=1)
    )
    result = json.loads(await escalate(client, KeyLedger(), "callback", "s", "HD-00001"))
    assert result["code"] == "verification_required"
    assert site.requests == []


async def test_anonymous_existing_ticket_is_refused_by_the_fake_if_sent(
    client: FrappeClient, site: FakeSite
) -> None:
    # Bypassing the tool layer: the server-side rule (OC-23) still refuses, with no mutation.
    verify(client, site)
    await new_ticket(client, KeyLedger())
    site.sessions[SESSION_TOKEN] = FakeSessionState()  # anonymous session
    outcome = await client.call(
        "ticket.escalate",
        {"request_type": "callback", "summary": "s", "existing_ticket_id": "HD-00001"},
    )
    assert (outcome.http_status, outcome.code) == (403, "policy_refused")
    assert site.tickets[0].escalations == [] and len(site.tickets) == 1
    assert site.denials == [("ticket.escalate", "HD-00001")]


async def test_expired_server_verification_refuses_linked_ticket(
    client: FrappeClient, site: FakeSite
) -> None:
    # Bound while verified, verification since expired on the server: refused (OC-23) even
    # though the runtime still believes it is verified.
    verify(client, site)
    await new_ticket(client, KeyLedger())
    site.sessions[SESSION_TOKEN] = FakeSessionState(contact=CONTACT, verified=False)
    result = json.loads(await escalate(client, KeyLedger(), "callback", "s", "HD-00001"))
    assert (result["status"], result["code"]) == ("rejected", "policy_refused")
    assert site.tickets[0].escalations == []
    assert site.denials == [("ticket.escalate", "HD-00001")]


async def test_verified_escalation_of_own_ticket_and_refusal_of_another(
    client: FrappeClient, site: FakeSite
) -> None:
    verify(client, site)
    await new_ticket(client, KeyLedger())
    ok = json.loads(await escalate(client, KeyLedger(), "callback", "s", " HD-00001 "))
    assert ok["data"]["ticket_id"] == "HD-00001"
    assert site.requests[-1].params["existing_ticket_id"] == "HD-00001"
    assert site.tickets[0].escalations == ["callback"]
    other = json.loads(await escalate(client, KeyLedger(), "callback", "s", "HD-09999"))
    # kb-tkt-2 `_scoped_ticket`: a verified caller's missing ticket is 404 `not_found`.
    assert other == {
        "status": "rejected",
        "code": "not_found",
        "retryable": False,
        "message": ERROR_CODES["not_found"].model_message,
    }


async def test_foreign_ticket_is_indistinguishable_from_a_missing_one(
    client: FrappeClient, site: FakeSite
) -> None:
    # Another contact's ticket (seeded directly) and a missing ID give the identical answer.
    site.tickets.append(FakeTicket("HD-00001", "faq", "i", "s", "Low", customer="CONT-SYN-0002"))
    verify(client, site)
    answers = []
    for ticket_id in ("HD-00001", "HD-09999"):
        outcome = await client.call(
            "ticket.escalate",
            {"request_type": "callback", "summary": "s", "existing_ticket_id": ticket_id},
            idempotency_key=f"k-{ticket_id}",
        )
        answers.append((outcome.http_status, outcome.status, outcome.code, outcome.retryable))
    assert answers == [(404, "rejected", "not_found", False)] * 2
    assert site.tickets[0].escalations == [] and site.journal == {}
    assert site.denials == [("ticket.escalate", "HD-00001"), ("ticket.escalate", "HD-09999")]


async def test_closed_ticket_escalation_is_policy_refused(
    client: FrappeClient, site: FakeSite
) -> None:
    verify(client, site)
    await new_ticket(client, KeyLedger())
    site.tickets[0].status = "Closed"
    result = json.loads(await escalate(client, KeyLedger(), "message", "s", "HD-00001"))
    assert (result["status"], result["code"]) == ("rejected", "policy_refused")
    assert site.tickets[0].escalations == []


async def test_ticket_version_is_the_string_of_modified(client: FrappeClient) -> None:
    # kb-tkt-2 `_ticket_data`: "version": str(row.modified) (Frappe's naive datetime string).
    outcome = await client.call(
        "ticket.create_ticket",
        {"category": "faq", "issue": "i", "summary": "s"},
        idempotency_key="k-version",
    )
    assert outcome.data["version"] == "2026-12-01 10:00:00.000001"
    assert "T" not in outcome.data["version"] and "+" not in outcome.data["version"]


async def test_existing_ticket_replay_rechecks_verification(
    client: FrappeClient, site: FakeSite
) -> None:
    verify(client, site)
    await new_ticket(client, KeyLedger())
    params = {"request_type": "callback", "summary": "s", "existing_ticket_id": "HD-00001"}
    first = await client.call("ticket.escalate", params, idempotency_key="k-esc")
    assert first.status == "committed"
    site.sessions[SESSION_TOKEN].verified = False  # verification expired on the server
    replay = await client.call("ticket.escalate", params, idempotency_key="k-esc")
    # `recheck_existing`: refused before the stored result or operation ID is returned.
    assert (replay.http_status, replay.code, replay.operation_id) == (403, "policy_refused", None)
    assert replay.data == {}


@pytest.mark.parametrize(
    ("request_type", "summary", "existing"),
    [("live_phone", "s", None), ("callback", " ", None), ("callback", "s", "x" * 141)],
)
async def test_invalid_escalation_arguments_are_refused_without_a_request(
    client: FrappeClient, site: FakeSite, request_type: str, summary: str, existing: str | None
) -> None:
    verify(client, site)
    result = json.loads(await escalate(client, KeyLedger(), request_type, summary, existing))
    assert result["code"] == "invalid_arguments"
    assert site.requests == []


async def test_blank_existing_ticket_id_is_treated_as_absent(
    client: FrappeClient, site: FakeSite
) -> None:
    result = json.loads(await escalate(client, KeyLedger(), "message", "s", "  "))
    assert result["status"] == "committed"
    assert "existing_ticket_id" not in site.requests[0].params


def test_session_verification_is_runtime_state_and_resets_on_rotation() -> None:
    from receptionist.frappe_client import SessionContext

    later = datetime.now(UTC) + timedelta(minutes=15)
    session = SessionContext(Secret(SESSION_TOKEN), verified_until=later)
    assert session.is_verified()
    assert not session.is_verified(now=later)  # expiry is exclusive
    assert SESSION_TOKEN not in repr(session)
    session.set(Secret(SESSION_TOKEN))  # a new credential without verification
    assert not session.is_verified()
    session.set(None, verified_until=later)  # no credential: never verified
    assert not session.is_verified()
