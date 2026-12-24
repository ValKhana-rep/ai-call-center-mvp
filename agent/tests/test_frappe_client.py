"""R2 (a)-(c): client headers, idempotency, timeout, bounded retry and §2.1 status mapping."""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest

from receptionist.config import ApiCredential
from receptionist.contract import (
    CLIENT_CODES,
    ERROR_CODES,
    PUBLISHED_METHODS,
    RUNTIME_ONLY_METHODS,
    CallOutcome,
    tool_result,
)
from receptionist.frappe_client import MAX_ATTEMPTS_KEYED, FrappeClient, SessionContext
from receptionist.secrets import Secret
from tests.conftest import BASE_URL, RECEPTIONIST_KEY, RECEPTIONIST_SECRET, SESSION_TOKEN
from tests.contract_fake import ERRORS, METHODS, FakeSite, Operation, fingerprint

PROBE = "testonly.journal_probe"
PROBE_KIND = "test.journal_probe"


def test_contract_tables_match_docs12_section_2_1() -> None:
    # Literal §2.1 copy in the fake vs. the client's table (independent copies).
    assert {code: (e.http_status, e.status, e.retryable) for code, e in ERROR_CODES.items()} == (
        ERRORS
    )
    assert {k: (s.http_method, s.keyed) for k, s in PUBLISHED_METHODS.items()} == {
        "ping": ("GET", False),
        "kb.search_kb": ("GET", False),
        "testonly.journal_probe": ("POST", True),
        "ticket.create_ticket": ("POST", True),
        "ticket.escalate": ("POST", True),
        "booking.find_slots": ("GET", False),
        "booking.get_my_appointments": ("GET", False),
        "booking.propose_booking": ("POST", True),
        "booking.confirm_booking_choice": ("POST", False),
        "booking.book": ("POST", True),
        "booking.reschedule": ("POST", True),
        "booking.cancel": ("POST", True),
        "session.start_session": ("POST", True),
        "session.end_session": ("POST", False),
        "verification.verify_customer": ("POST", False),
        "verification.complete_verification": ("POST", True),
        "customer.get_my_profile": ("GET", False),
        "customer.update_profile_field": ("POST", True),
        "calls.record_call_event": ("POST", False),
        "transcripts.store_transcript": ("POST", True),
        "session.verification_state": ("GET", False),
        "handoff.list_pending": ("GET", False),
        "handoff.validate": ("POST", False),
        "handoff.complete": ("POST", True),
        # S1-4c (docs/12 §2.1; desk-methods.md §1-§4): runtime only, keyed.
        "calls.set_call_live": ("POST", True),
        "calls.start_call_log": ("POST", True),
        "calls.end_call_log": ("POST", True),
        "call_notify.renotify": ("POST", True),
        "call_notify.mark_unanswered": ("POST", True),
        "handoff.reset_after_recovery": ("POST", True),
        # S1-4c G2 (docs/12 §2.1; desk-methods.md §4a): runtime only, keyed.
        "ticket.set_callback_details": ("POST", True),
    }
    # Headerless methods (docs/12 §1.4/§1.5) match the fake's unbound rows.
    assert {k for k, s in PUBLISHED_METHODS.items() if not s.session_header} == {
        "session.start_session",
        "verification.complete_verification",
    }
    # Every client method has a fake row with the same verb and keyed-ness.
    for name, spec in PUBLISHED_METHODS.items():
        row = METHODS[f"ai_call_center.api.{name}"]
        assert (row.http_method, row.keyed) == (spec.http_method, spec.keyed)


async def test_callback_details_are_runtime_only(client: FrappeClient) -> None:
    assert "ticket.set_callback_details" in RUNTIME_ONLY_METHODS
    refused = await client.call("ticket.set_callback_details", {})
    assert (refused.status, refused.code) == ("rejected", "forbidden")


async def test_authorization_and_session_headers_come_from_the_runtime(
    client: FrappeClient, site: FakeSite
) -> None:
    outcome = await client.call("ping")
    assert outcome.status == "ok"
    assert outcome.data == {"service": "ai_call_center"}
    sent = site.requests[0]
    assert sent.path == "/api/method/ai_call_center.api.ping"
    assert sent.method == "GET"
    assert sent.headers["authorization"] == f"token {RECEPTIONIST_KEY}:{RECEPTIONIST_SECRET}"
    assert sent.headers["x-ai-session"] == SESSION_TOKEN
    assert "idempotency-key" not in sent.headers  # unkeyed read


async def test_no_session_header_without_a_runtime_session(
    site: FakeSite, credential: ApiCredential
) -> None:
    async with FrappeClient(BASE_URL, credential, transport=site.transport()) as frappe:
        assert (await frappe.call("ping")).status == "ok"
    assert "x-ai-session" not in site.requests[0].headers


async def test_timeout_is_five_seconds(client: FrappeClient) -> None:
    assert client.timeout_seconds == 5.0
    assert client._http.timeout == httpx2.Timeout(5.0)


async def test_keyed_call_generates_one_key_per_logical_call(
    client: FrappeClient, site: FakeSite
) -> None:
    first = await client.call(PROBE, {"title": "Synthetic A"})
    second = await client.call(PROBE, {"title": "Synthetic A"})
    keys = [r.headers["idempotency-key"] for r in site.requests]
    assert first.status == second.status == "committed"
    assert len(set(keys)) == 2  # two logical calls -> two keys -> two operations
    assert first.operation_id != second.operation_id
    assert site.writes == 2


async def test_transport_error_on_keyed_call_retries_once_with_the_same_key(
    client: FrappeClient, site: FakeSite
) -> None:
    # The first attempt is processed but its response is lost; the retry replays it.
    site.fail_after.append(httpx2.ReadTimeout("synthetic timeout"))
    outcome = await client.call(PROBE, {"title": "Synthetic B"})
    assert outcome.status == "committed"
    assert outcome.attempts == 2
    keys = {r.headers["idempotency-key"] for r in site.requests}
    assert len(site.requests) == 2 and len(keys) == 1
    assert site.writes == 1  # replayed, not executed twice
    assert len({r.headers["x-correlation-id"] for r in site.requests}) == 1


async def test_keyed_retry_is_bounded_and_ends_unknown_never_success(
    client: FrappeClient, site: FakeSite
) -> None:
    site.fail_before.extend(httpx2.ConnectTimeout("synthetic") for _ in range(5))
    outcome = await client.call(PROBE, {"title": "Synthetic C"})
    assert outcome.attempts == MAX_ATTEMPTS_KEYED == 2
    assert len(site.fail_before) == 3  # exactly two attempts consumed
    assert outcome.status == "unknown"
    assert not outcome.succeeded
    assert tool_result(outcome)["status"] == "unknown"


async def test_unkeyed_read_is_never_retried_and_timeout_never_claims_success(
    client: FrappeClient, site: FakeSite
) -> None:
    site.fail_before.extend([httpx2.ReadTimeout("synthetic"), httpx2.ReadTimeout("synthetic")])
    outcome = await client.call("kb.search_kb", {"query": "parking"})
    assert outcome.attempts == 1 and len(site.fail_before) == 1
    assert outcome.status == "failed" and outcome.code == "timeout"
    result = tool_result(outcome)
    assert result == {
        "status": "failed",
        "code": "timeout",
        "retryable": True,
        "message": CLIENT_CODES["timeout"],
    }


async def test_server_errors_are_not_retried(client: FrappeClient, site: FakeSite) -> None:
    site.forced_error = "internal_error"
    outcome = await client.call(PROBE, {"title": "Synthetic D"})
    assert outcome.attempts == 1 and len(site.requests) == 1
    assert (outcome.status, outcome.code, outcome.retryable) == ("failed", "internal_error", True)


@pytest.mark.parametrize("code", sorted(ERRORS))
async def test_every_section_2_1_error_maps_to_a_model_safe_result(
    client: FrappeClient, site: FakeSite, code: str
) -> None:
    site.forced_error = code
    outcome = await client.call("kb.search_kb", {"query": "parking"})
    http_status, status, retryable = ERRORS[code]
    assert (outcome.http_status, outcome.status, outcome.code, outcome.retryable) == (
        http_status,
        status,
        code,
        retryable,
    )
    result = tool_result(outcome)
    assert result == {
        "status": status,
        "code": code,
        "retryable": retryable,
        "message": ERROR_CODES[code].model_message,
    }
    text = json.dumps(result)
    assert outcome.correlation_id is not None and outcome.correlation_id not in text
    assert str(http_status) not in text


@pytest.mark.parametrize("status", ["pending", "unknown"])
async def test_uncertain_replay_is_passed_through_unchanged(
    client: FrappeClient, site: FakeSite, status: str
) -> None:
    key = "synthetic-key-0001"
    # OC-1: the journal identity carries the bound session, not the "none" placeholder.
    session_id = site.seeded_session_id(SESSION_TOKEN)
    site.journal[("ai-receptionist", session_id, PROBE_KIND, key)] = Operation(
        "AIOP-90001", fingerprint(PROBE_KIND, {"title": "Synthetic E"}), status, {}
    )
    outcome = await client.call(PROBE, {"title": "Synthetic E"}, idempotency_key=key)
    assert (outcome.http_status, outcome.status, outcome.operation_id) == (
        202,
        status,
        "AIOP-90001",
    )
    assert not outcome.succeeded
    result = tool_result(outcome)
    assert result["status"] == status
    assert result["operation_id"] == "AIOP-90001"
    assert "succeed" in result["message"] and "Do not" in result["message"]
    assert site.writes == 0


@pytest.mark.parametrize(
    ("response", "keyed", "expected"),
    [
        (
            httpx2.Response(502, text="<html>Bad gateway</html>"),
            False,
            ("failed", "invalid_response"),
        ),
        (httpx2.Response(502, text="<html>Bad gateway</html>"), True, ("unknown", None)),
        (
            httpx2.Response(200, json={"message": {"status": "weird"}}),
            False,
            ("failed", "invalid_response"),
        ),
        (
            httpx2.Response(200, json={"message": {"status": "ok", "data": []}}),
            True,
            ("unknown", None),
        ),
        (
            httpx2.Response(
                500, json={"message": {"status": "failed", "code": "exc: boom", "retryable": False}}
            ),
            False,
            ("failed", "unrecognized_error"),
        ),
    ],
)
async def test_malformed_responses_never_claim_success(
    client: FrappeClient,
    site: FakeSite,
    response: httpx2.Response,
    keyed: bool,
    expected: tuple[str, str | None],
) -> None:
    site.raw_response = response
    params: dict[str, Any] = {"title": "Synthetic F"} if keyed else {"query": "parking"}
    outcome = await client.call(PROBE if keyed else "kb.search_kb", params)
    assert (outcome.status, outcome.code) == expected
    assert not outcome.succeeded
    result = tool_result(outcome)
    assert "boom" not in json.dumps(result) and "html" not in json.dumps(result).lower()


def test_tool_result_success_shapes() -> None:
    assert tool_result(CallOutcome(method="ping", status="ok", data={"a": 1})) == {
        "status": "ok",
        "data": {"a": 1},
    }
    assert tool_result(CallOutcome(method=PROBE, status="committed", data={"n": 1}))["status"] == (
        "committed"
    )


async def test_unpublished_method_is_refused_locally(client: FrappeClient, site: FakeSite) -> None:
    with pytest.raises(ValueError, match="unpublished"):
        await client.call("frappe.client.get_list")
    assert site.requests == []


def test_session_context_repr_hides_the_token() -> None:
    from receptionist.secrets import Secret

    ctx = SessionContext(Secret(SESSION_TOKEN))
    assert SESSION_TOKEN not in repr(ctx)


@pytest.mark.parametrize(
    ("method", "params"),
    [
        (PROBE, {"title": "Synthetic G"}),  # keyed, session header
        # keyed but headerless: no X-AI-Session, still bound to the session's lifecycle
        ("verification.complete_verification", {"challenge_id": "c", "verification_token": "1"}),
    ],
)
async def test_retry_is_not_sent_once_the_session_has_ended(
    site: FakeSite, credential: ApiCredential, method: str, params: dict[str, str]
) -> None:
    # The session ends (runtime close) while the first attempt is in flight and times out: the
    # second attempt must not be sent, and a keyed write stays uncertain (never "not written").
    context = SessionContext(Secret(SESSION_TOKEN))
    sent: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        context.end()
        raise httpx2.ReadTimeout("synthetic timeout")

    async with FrappeClient(
        BASE_URL, credential, session=context, transport=httpx2.MockTransport(handler)
    ) as frappe:
        outcome = await frappe.call(method, params)
    assert len(sent) == 1
    assert outcome.status == "unknown"
    assert not outcome.succeeded


@pytest.mark.parametrize("status", [["ok"], {"ok": 1}, 7, None])
async def test_non_string_envelope_status_is_a_malformed_response(
    client: FrappeClient, site: FakeSite, status: object
) -> None:
    site.raw_response = httpx2.Response(
        200, json={"message": {"status": status, "data": {"service": "x"}}}
    )
    keyed = await client.call(PROBE, {"title": "Synthetic H"})
    assert (keyed.status, keyed.code) == ("unknown", None)
    unkeyed = await client.call("kb.search_kb", {"query": "parking"})
    assert (unkeyed.status, unkeyed.code) == ("failed", "invalid_response")


async def test_headerless_calls_are_not_sent_after_the_session_ended_but_start_session_is(
    site: FakeSite, credential: ApiCredential
) -> None:
    sent: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        raise httpx2.ReadTimeout("synthetic timeout")

    context = SessionContext()
    async with FrappeClient(
        BASE_URL, credential, session=context, transport=httpx2.MockTransport(handler)
    ) as frappe:
        # No session yet: start_session legitimately runs (and replays once) before one exists.
        started = await frappe.call("session.start_session", {"channel": "browser"})
        assert (started.status, started.attempts, len(sent)) == ("unknown", 2, 2)
        context.end()
        sent.clear()
        refused = await frappe.call(
            "verification.complete_verification", {"challenge_id": "c", "verification_token": "1"}
        )
        assert (refused.status, refused.code, refused.attempts) == ("rejected", "session_ended", 0)
        assert sent == []


def _lost_then(reply: httpx2.Response) -> httpx2.MockTransport:
    sent: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        if len(sent) == 1:
            raise httpx2.ReadTimeout("synthetic timeout")
        return reply

    return httpx2.MockTransport(handler)


@pytest.mark.parametrize(
    ("http_status", "status", "code"),
    [
        (429, "rejected", "rate_limited"),
        (409, "rejected", "operation_in_progress"),
        (503, "failed", "unavailable"),
        (500, "failed", "internal_error"),
        (403, "rejected", "policy_refused"),
        (401, "rejected", "unauthenticated"),
    ],
)
async def test_an_ambiguous_attempt_then_a_non_settling_refusal_stays_unknown(
    credential: ApiCredential, http_status: int, status: str, code: str
) -> None:
    from receptionist.session_runtime import SessionEvidence

    reply = httpx2.Response(
        http_status, json={"message": {"status": status, "code": code, "retryable": True}}
    )
    evidence = SessionEvidence()
    async with FrappeClient(
        BASE_URL,
        credential,
        session=SessionContext(Secret(SESSION_TOKEN)),
        transport=_lost_then(reply),
    ) as frappe:
        frappe.add_observer(evidence.observe)
        outcome = await frappe.call("booking.book", {"slot_id": "s"})
    assert (outcome.status, outcome.code, outcome.attempts) == ("unknown", None, 2)
    assert outcome.idempotency_key is not None
    assert evidence.outcome(disconnected=False) == "unknown"  # the write stays open


@pytest.mark.parametrize(
    ("http_status", "message", "expected"),
    [
        (200, {"status": "committed", "data": {"appointment_id": "A"}}, ("committed", None)),
        (
            422,
            {"status": "failed", "code": "operation_failed", "retryable": False},
            ("failed", "operation_failed"),
        ),
        (
            409,
            {"status": "rejected", "code": "version_conflict", "retryable": False},
            ("rejected", "version_conflict"),
        ),
    ],
)
async def test_an_ambiguous_attempt_then_a_settling_response_is_definite(
    credential: ApiCredential,
    http_status: int,
    message: dict[str, Any],
    expected: tuple[str, str | None],
) -> None:
    from receptionist.session_runtime import SessionEvidence

    evidence = SessionEvidence()
    async with FrappeClient(
        BASE_URL,
        credential,
        session=SessionContext(Secret(SESSION_TOKEN)),
        transport=_lost_then(httpx2.Response(http_status, json={"message": message})),
    ) as frappe:
        frappe.add_observer(evidence.observe)
        outcome = await frappe.call("booking.book", {"slot_id": "s"})
    assert (outcome.status, outcome.code) == expected
    assert evidence.outcome(disconnected=False) != "unknown"
