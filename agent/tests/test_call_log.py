"""R9 item 7: `calls.log_call` at session end (CALL-01; `call-01-log-call` api/calls.py, docs/12
"CALL-01"). One call log per session, written by the trusted runtime before `end_session` on every
termination path, never blocking `end_session`; the fake enforces the server's gates."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest

from receptionist.config import ApiCredential
from receptionist.contract import CallOutcome
from receptionist.frappe_client import FrappeClient, SessionContext
from receptionist.session_runtime import SessionEvidence
from receptionist.tools import KeyLedger, create_ticket, escalate, search_kb
from tests.conftest import BASE_URL
from tests.contract_fake import FakeSite, FakeTicket
from tests.session_support import END, KB, LOG, START, Call, open_call

TRUSTED_AUTH = "token MARKER-trusted-runtime-key:"


def log_requests(site: FakeSite) -> list[dict[str, Any]]:
    return [r.params for r in site.requests if r.path == LOG]


def paths(site: FakeSite) -> list[str]:
    return [r.path for r in site.requests]


def log_ops(site: FakeSite) -> list[Any]:
    return [op for identity, op in site.journal.items() if identity[2] == "calls.log_call"]


def verify_session(call: Call, site: FakeSite, contact: str = "CONT-SYN-0001") -> None:
    """Mark the runtime's session verified on the fake (as `complete_verification` would)."""
    state = site.session_by_name(call.runtime.session_id or "")
    assert state is not None
    state.contact, state.verified, state.state = contact, True, "verified"
    state.verification_expires_at = site.now + timedelta(minutes=30)
    # The tool layer checks verification against the wall clock (tools.escalate).
    call.client.session.set(
        call.client.session.token, verified_until=datetime.now(UTC) + timedelta(minutes=30)
    )


def log_params(site: FakeSite, overrides: dict[str, str] | None = None) -> dict[str, str]:
    params = {
        "direction": "inbound",
        "started_at": site.now.isoformat(),
        "ended_at": site.now.isoformat(),
        "summary": "Synthetic summary.",
        "outcome": "unknown",
    }
    params.update(overrides or {})
    return params


# --- termination paths ---------------------------------------------------------------------------


async def test_normal_end_logs_the_call_then_ends_the_session(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        started = site.now
        await search_kb(call.client, "opening hours")
        site.now += timedelta(minutes=3)
        assert await call.runtime.close() == "resolved_by_ai"
    assert paths(site) == [START, KB, LOG, END]
    log_request = next(r for r in site.requests if r.path == LOG)
    assert log_request.headers["authorization"].startswith(TRUSTED_AUTH)
    assert log_request.headers["x-ai-session"] == site.issued_tokens[-1]
    assert log_request.headers["idempotency-key"]
    assert log_request.params == {
        "direction": "inbound",
        "started_at": started.isoformat(),
        "ended_at": (started + timedelta(minutes=3)).isoformat(),
        "summary": (
            "AI receptionist call (structured summary, no transcript). Outcome: resolved_by_ai. "
            "Ended by: call close. Caller verified: no. Handoff: none. Tickets: 0. "
            "Requests: kb.search_kb ok x1."
        ),
        "outcome": "resolved_by_ai",
    }
    (log,) = site.call_logs.values()
    assert (log.call_log_id, log.principal, log.ticket_id) == (
        "AI-CALL-AIS-0001",
        "ai-trusted-runtime",
        None,
    )
    assert call.runtime.call_log is not None and call.runtime.call_log.status == "committed"
    state = site.session_by_name("AIS-0001")
    assert state is not None and (state.state, state.outcome) == ("ended", "resolved_by_ai")


async def test_caller_disconnect_logs_an_abandoned_call(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        assert await call.runtime.close(disconnected=True) == "abandoned"
    assert paths(site) == [START, LOG, END]
    (params,) = log_requests(site)
    assert params["outcome"] == "abandoned"
    assert "Ended by: caller disconnect." in params["summary"]
    assert "Requests: none." in params["summary"]


async def test_completed_handoff_links_the_ticket_created_in_this_session(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        ledger = KeyLedger()
        await create_ticket(call.client, ledger, "faq", "Synthetic issue", "Synthetic summary")
        await escalate(call.client, ledger, "warm_transfer", "Caller asked for a person")
        assert await call.runtime.close(disconnected=True) == "escalated"
    (params,) = log_requests(site)
    assert params["ticket_id"] == "HD-00002"  # the most recent ticket of this session
    assert params["outcome"] == "escalated"
    assert "Handoff: requested. Tickets: 2." in params["summary"]
    assert "HD-0000" not in params["summary"]  # identifiers travel in fields, never the summary
    (log,) = site.call_logs.values()
    assert log.ticket_id == "HD-00002"
    assert paths(site)[-2:] == [LOG, END]


async def test_error_and_timeout_outcomes_are_logged_as_unknown(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        # Both attempts lose the response: the ticket write stays open (`unknown`).
        site.fail_after.extend([httpx2.ReadTimeout("lost"), httpx2.ReadTimeout("lost")])
        await create_ticket(call.client, KeyLedger(), "faq", "Synthetic issue", "Synthetic")
        assert await call.runtime.close() == "unknown"
    (params,) = log_requests(site)
    assert params["outcome"] == "unknown"
    assert "ticket.create_ticket unknown x1" in params["summary"]
    assert "ticket_id" not in params  # no ticket ID was ever confirmed
    assert paths(site)[-2:] == [LOG, END]


async def test_server_ended_session_sends_neither_log_nor_end(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        site.now += timedelta(minutes=15)  # idle: the server expires the session
        await search_kb(call.client, "parking")
        assert call.client.session.ended
        await call.runtime.close(disconnected=True)
        assert call.runtime.call_log is None
    # The server would refuse both (401 session_expired); nothing is sent after the expiry.
    assert paths(site) == [START, KB]
    assert site.call_logs == {}


async def test_failed_start_sends_neither_log_nor_end(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    site.method_errors["ai_call_center.api.session.start_session"] = "forbidden"
    async with open_call(site, credential, trusted_credential, start=False) as call:
        assert await call.runtime.start() is False
        await call.runtime.close(disconnected=True)
    assert paths(site) == [START]


async def test_close_is_idempotent_and_logs_exactly_once(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        await call.runtime.close()
        await call.runtime.close(disconnected=True)
    assert paths(site) == [START, LOG, END]
    assert len(site.call_logs) == 1


# --- failure isolation ---------------------------------------------------------------------------


@pytest.mark.parametrize("code", ["internal_error", "policy_refused", "forbidden", "unavailable"])
async def test_a_refused_or_failed_log_never_prevents_end_session(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential, code: str
) -> None:
    site.method_errors["ai_call_center.api.calls.log_call"] = code
    async with open_call(site, credential, trusted_credential) as call:
        assert await call.runtime.close() == "unknown"
        assert call.runtime.call_log is not None and call.runtime.call_log.code == code
    assert paths(site)[-1] == END and LOG in paths(site)
    state = site.session_by_name("AIS-0001")
    assert state is not None and state.state == "ended"


async def test_a_log_transport_failure_never_prevents_end_session(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        # Both keyed attempts of log_call (MAX_ATTEMPTS_KEYED) fail before reaching the server.
        site.fail_before.extend([httpx2.ConnectError("down")] * 2)
        await call.runtime.close()
        assert call.runtime.call_log is not None
        assert call.runtime.call_log.status in ("failed", "unknown")
    state = site.session_by_name("AIS-0001")
    assert state is not None and state.state == "ended"
    assert site.call_logs == {}


async def test_an_exception_while_logging_never_prevents_end_session(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(self: SessionEvidence, *args: object, **kwargs: object) -> str:
        raise RuntimeError("synthetic summary failure")

    monkeypatch.setattr(SessionEvidence, "summary", broken)
    async with open_call(site, credential, trusted_credential) as call:
        assert await call.runtime.close() == "unknown"
        assert call.runtime.state == "ended" and call.client.session.ended
    assert paths(site) == [START, END]


# --- replay semantics and the server gates -------------------------------------------------------


async def test_lost_log_response_is_replayed_with_the_same_key(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        site.fail_after.append(httpx2.ReadError("synthetic lost response"))
        await call.runtime.close()
        assert call.runtime.call_log is not None
        assert call.runtime.call_log.status == "committed"
    logs = [r for r in site.requests if r.path == LOG]
    assert len(logs) == 2 and len({r.headers["idempotency-key"] for r in logs}) == 1
    assert len(site.call_logs) == 1 and len(log_ops(site)) == 1
    assert paths(site)[-1] == END


async def test_one_call_log_per_session_replay_and_conflict(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        params = log_params(site)
        first = await call.trusted.call("calls.log_call", params, idempotency_key="k-log")
        again = await call.trusted.call("calls.log_call", params, idempotency_key="k-log")
        assert first.status == again.status == "committed"
        assert again.operation_id == first.operation_id
        assert again.data == first.data == {"call_log_id": "AI-CALL-AIS-0001"}
        changed = await call.trusted.call(
            "calls.log_call", {**params, "outcome": "abandoned"}, idempotency_key="k-log"
        )
        assert (changed.http_status, changed.code) == (409, "idempotency_conflict")
        second = await call.trusted.call("calls.log_call", params, idempotency_key="k-log-2")
        assert (second.http_status, second.code) == (403, "policy_refused")  # already logged
        # The runtime close then meets `call_already_logged` and still ends the session.
        await call.runtime.close()
    assert len(site.call_logs) == 1
    assert ("calls.log_call", "call_already_logged") in site.denials
    assert paths(site)[-1] == END


async def test_ended_session_replay_is_refused_without_a_result(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        token = call.client.session.token
        await call.runtime.close()
    key = next(r.headers["idempotency-key"] for r in site.requests if r.path == LOG)
    params = log_requests(site)[0]
    async with FrappeClient(
        BASE_URL, trusted_credential, session=SessionContext(token), transport=site.transport()
    ) as trusted:
        replay = await trusted.call("calls.log_call", params, idempotency_key=key)
    assert (replay.http_status, replay.code, replay.operation_id) == (401, "session_expired", None)
    assert replay.data == {}


async def test_ticket_of_another_session_is_refused_like_a_missing_one(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    site.tickets.append(FakeTicket("HD-00001", "faq", "i", "s", "Low", None, session="AIS-9999"))
    async with open_call(site, credential, trusted_credential) as call:
        answers = []
        for ticket_id in ("HD-00001", "HD-09999"):
            outcome = await call.trusted.call(
                "calls.log_call",
                log_params(site, {"ticket_id": ticket_id}),
                idempotency_key=ticket_id,
            )
            answers.append((outcome.http_status, outcome.status, outcome.code))
        assert answers == [(403, "rejected", "policy_refused")] * 2
    assert log_ops(site) == []
    assert site.denials.count(("calls.log_call", "ticket_out_of_scope")) == 2


async def test_out_of_scope_ticket_falls_back_to_a_log_without_a_ticket(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    # Escalating the caller's ticket from an earlier session: its ID is not a ticket of this
    # session, so the server refuses it in the call log; the runtime logs without a ticket.
    site.tickets.append(
        FakeTicket("HD-00001", "faq", "i", "s", "Low", "CONT-SYN-0001", session="AIS-EARLIER")
    )
    async with open_call(site, credential, trusted_credential) as call:
        verify_session(call, site)
        result = json.loads(
            await escalate(call.client, KeyLedger(), "callback", "About my ticket", "HD-00001")
        )
        assert result["status"] == "committed"
        assert await call.runtime.close() == "escalated"
    first, second = log_requests(site)
    assert first["ticket_id"] == "HD-00001" and "ticket_id" not in second
    keys = [r.headers["idempotency-key"] for r in site.requests if r.path == LOG]
    assert keys[0] != keys[1]
    (log,) = site.call_logs.values()
    assert log.ticket_id is None and log.contact == "CONT-SYN-0001"
    assert ("calls.log_call", "ticket_out_of_scope") in site.denials
    assert paths(site)[-1] == END


@pytest.mark.parametrize(
    "overrides",
    [
        {"transcript": "synthetic"},
        {"contact": "CONT-SYN-0002"},
        {"recording_url": "https://example.test/r"},
        {"session_token": "x"},
        {"direction": "sideways"},
        {"outcome": "great"},
        {"summary": "x" * 2001},
        {"started_at": "2026-12-01T10:00:00"},  # no offset
        {"ended_at": "2026-12-01T09:00:00-05:00"},  # before started_at
        {"ended_at": "2026-12-01T10:06:00-05:00"},  # more than 300 s in the future
    ],
)
async def test_fake_rejects_invalid_log_requests_like_the_server(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    overrides: dict[str, str],
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        times = {"started_at": "2026-12-01T09:30:00-05:00", "ended_at": "2026-12-01T10:00:00-05:00"}
        params = log_params(site, {**times, **overrides})
        outcome = await call.trusted.call("calls.log_call", params, idempotency_key="k-bad")
        assert (outcome.http_status, outcome.code) == (400, "invalid_request")
    assert site.call_logs == {}


async def test_conversational_credential_never_authorizes_log_call(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    # Owner decision C-09 / 2026-12-01: `AI Receptionist` with a valid bound session -> 403
    # `forbidden` (`role_missing`); no call log, no journal row.
    async with open_call(site, credential, trusted_credential) as call:
        outcome = await call.client.call("calls.log_call", log_params(site))
        assert (outcome.http_status, outcome.code) == (403, "forbidden")
    assert site.call_logs == {} and log_ops(site) == []


def test_summary_is_built_from_structured_evidence_only() -> None:
    evidence = SessionEvidence()
    for outcome in (
        CallOutcome(method="kb.search_kb", status="ok", data={"items": [{"title": "t"}]}),
        CallOutcome(
            method="ticket.escalate",
            status="committed",
            data={"ticket_id": "HD-01234", "handoff_status": "queued", "callback_ref": "CB-1"},
        ),
        CallOutcome(method="verification.complete_verification", status="committed"),
        CallOutcome(method="booking.book", status="rejected", code="policy_refused"),
        CallOutcome(method="session.end_session", status="ok"),  # not evidence
    ):
        evidence.observe(outcome)
    assert evidence.summary("escalated", disconnected=False, verified=True) == (
        "AI receptionist call (structured summary, no transcript). Outcome: escalated. "
        "Ended by: call close. Caller verified: yes. Handoff: queued. Tickets: 1. "
        "Requests: booking.book rejected x1; kb.search_kb ok x1; ticket.escalate committed x1."
    )
    assert evidence.tickets == ["HD-01234"]


def test_an_open_write_is_settled_only_by_its_own_operation() -> None:
    # A committed second write to the same method must not clear an unrelated unresolved one.
    evidence = SessionEvidence()
    evidence.observe(CallOutcome(method="booking.book", status="unknown", idempotency_key="k-1"))
    evidence.observe(CallOutcome(method="booking.book", status="committed", idempotency_key="k-2"))
    assert evidence.outcome(disconnected=False) == "unknown"
    assert "k-1" not in repr(evidence) and "k-1" not in evidence.summary(
        "unknown", disconnected=False
    )
    # The replay of the original logical write (same key) settles it.
    evidence.observe(CallOutcome(method="booking.book", status="committed", idempotency_key="k-1"))
    assert evidence.outcome(disconnected=False) == "resolved_by_ai"
    assert "k-1" not in repr(CallOutcome(method="booking.book", status="ok", idempotency_key="k-1"))


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("rate_limited", "rejected"),
        ("session_expired", "rejected"),
        ("session_ended", "rejected"),  # the local zero-attempt refusal
        ("unavailable", "failed"),
        ("internal_error", "failed"),
        ("operation_in_progress", "rejected"),
        ("idempotency_conflict", "rejected"),
        ("policy_refused", "rejected"),
        ("invalid_response", "failed"),  # malformed answer
        ("transport_error", "failed"),
    ],
)
def test_a_same_key_response_that_never_established_the_outcome_keeps_the_write_open(
    code: str, status: Any
) -> None:
    evidence = SessionEvidence()
    evidence.observe(CallOutcome(method="booking.book", status="unknown", idempotency_key="k-1"))
    evidence.observe(
        CallOutcome(method="booking.book", status=status, code=code, idempotency_key="k-1")
    )
    assert evidence.outcome(disconnected=False) == "unknown"
    for another in ("unknown", "pending"):  # still uncertain after more retries
        evidence.observe(CallOutcome(method="booking.book", status=another, idempotency_key="k-1"))
    assert evidence.outcome(disconnected=False) == "unknown"


@pytest.mark.parametrize(
    "outcome",
    [
        CallOutcome(method="booking.book", status="committed", idempotency_key="k-1"),
        CallOutcome(
            method="booking.book", status="failed", code="operation_failed", idempotency_key="k-1"
        ),
        CallOutcome(
            method="booking.book",
            status="rejected",
            code="slot_no_longer_available",
            idempotency_key="k-1",
        ),
        CallOutcome(
            method="booking.book", status="rejected", code="version_conflict", idempotency_key="k-1"
        ),
    ],
)
def test_a_definitive_same_key_outcome_settles_the_open_write(outcome: CallOutcome) -> None:
    evidence = SessionEvidence()
    evidence.observe(CallOutcome(method="booking.book", status="unknown", idempotency_key="k-1"))
    evidence.observe(outcome)
    assert evidence.outcome(disconnected=False) != "unknown"


async def test_an_ended_session_refusal_of_the_retry_keeps_the_write_open_end_to_end(
    site: FakeSite, credential: ApiCredential
) -> None:
    context = SessionContext()
    evidence = SessionEvidence()

    def lost(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("synthetic timeout")

    async with FrappeClient(
        BASE_URL, credential, session=context, transport=httpx2.MockTransport(lost)
    ) as frappe:
        frappe.add_observer(evidence.observe)
        first = await frappe.call("booking.book", {"slot_id": "s"}, idempotency_key="k-1")
        assert first.status == "unknown"
        context.end()
        again = await frappe.call("booking.book", {"slot_id": "s"}, idempotency_key="k-1")
        assert (again.status, again.code, again.attempts) == ("rejected", "session_ended", 0)
    assert evidence.outcome(disconnected=True) == "unknown"


@pytest.mark.parametrize("value", [["queued"], {"queued": 1}, 3, None])
async def test_a_committed_escalation_with_a_mistyped_handoff_status_never_raises(
    client: FrappeClient, site: FakeSite, value: object
) -> None:
    evidence = SessionEvidence()
    client.add_observer(evidence.observe)

    def raising(outcome: CallOutcome) -> None:
        raise TypeError("observer bug")

    client.add_observer(raising)  # a failing observer must not break the call either
    site.raw_response = httpx2.Response(
        200,
        json={
            "message": {
                "status": "committed",
                "data": {"ticket_id": "HD-00009", "handoff_status": value},
            }
        },
    )
    result = json.loads(await escalate(client, KeyLedger(), "callback", "synthetic summary"))
    assert result["status"] != "committed"  # unusable data is not reported as success
    assert evidence.handed_off and evidence.tickets == ["HD-00009"]
