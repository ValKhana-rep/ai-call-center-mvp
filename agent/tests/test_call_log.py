"""S1-4c PR C: `calls.start_call_log` at connect and `calls.end_call_log` at the true end
(call-logs.md sections 3-4, contract ``acc-receptionist/1``). The receptionist writes its call log
through :class:`receptionist.call_log.CallLogWriter`; `calls.log_call` is never sent. The fake
enforces the server's gates for the two new methods (``tests/contract_fake.py``)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest

from receptionist.agent import external_ref
from receptionist.call_log import CallLogNotConfirmed, CallLogWriter
from receptionist.config import ApiCredential
from receptionist.contract import PUBLISHED_METHODS, CallOutcome, SessionOutcome
from receptionist.frappe_client import FrappeClient, SessionContext
from receptionist.session_runtime import SessionEvidence
from receptionist.tools import KeyLedger, create_ticket, escalate, search_kb
from tests.conftest import BASE_URL
from tests.contract_fake import FakeCallLog, FakeSite, FakeTicket
from tests.handoff_support import STAFF_USER, handoff_call, live_mic
from tests.session_support import END, Call, open_call
from tests.test_handoff import done, ready

START = "/api/method/ai_call_center.api.session.start_session"
START_LOG = "/api/method/ai_call_center.api.calls.start_call_log"
END_LOG = "/api/method/ai_call_center.api.calls.end_call_log"
REF = "room-synthetic-0001"
START_LOG_METHOD = "calls.start_call_log"
END_LOG_METHOD = "calls.end_call_log"
LOG_CALL = "/api/method/ai_call_center.api.calls.log_call"  # retired: never sent
# The fixed text a summary that cannot be built falls back to (never a caller's words).
FALLBACK_TEXT = "AI receptionist call (structured summary unavailable)."
END_REASONS = (
    ("guest_hangup", "Completed"),
    ("staff_hangup", "Completed"),
    ("max_duration", "Completed"),
    ("guest_lost", "Failed"),
    ("recovery_failed", "Failed"),
    ("floor_unverifiable", "Failed"),
)


def paths(site: FakeSite) -> list[str]:
    return [r.path for r in site.requests]


def requests_to(site: FakeSite, path: str) -> list[Any]:
    return [r for r in site.requests if r.path == path]


def writer_for(
    call: Call,
    site: FakeSite,
    *,
    reason: str | None = None,
    staff_user: str | None = None,
    key: str = REF,
    audit: Any = None,
) -> CallLogWriter:
    return CallLogWriter(
        call.trusted,
        call.runtime,
        call_key=key,
        clock=lambda: site.now,
        audit=audit or (lambda name: None),
        end_reason=lambda: reason,
        staff_user=lambda: staff_user,
    )


async def settle_tasks() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


# --- start: at connect, off the serial queue ----------------------------------------------------


async def test_start_key_is_start_dash_external_ref(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        writer_for(call, site).start()
        await settle_tasks()
    (request,) = requests_to(site, START_LOG)
    assert request.headers["idempotency-key"] == f"start-{REF}"
    assert request.params == {"direction": "inbound", "started_at": site.now.isoformat()}
    assert site.call_logs  # the server created the rows at connect


async def test_start_runs_off_the_serial_queue(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    gate = asyncio.Event()

    async with open_call(site, credential, trusted_credential) as call:
        real_call = call.trusted.call

        async def stalled(method: str, *args: Any, **kwargs: Any) -> CallOutcome:
            if method == "calls.start_call_log":
                await gate.wait()
            return await real_call(method, *args, **kwargs)

        call.trusted.call = stalled  # type: ignore[method-assign]
        writer = writer_for(call, site)
        writer.start()  # returns at once: the write is a tracked task
        await settle_tasks()
        assert requests_to(site, START_LOG) == []  # still stalled, nothing blocked
        gate.set()
        await settle_tasks()
    assert len(requests_to(site, START_LOG)) == 1


async def test_start_skipped_without_active_session(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential, start=False) as call:
        writer_for(call, site).start()
        await settle_tasks()
    assert requests_to(site, START_LOG) == []


# --- end: the true end, once, with the same outcome as end_session ------------------------------


async def test_never_connected_sends_no_end(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        await writer_for(call, site, reason="guest_hangup").end(disconnected=True)
    assert requests_to(site, END_LOG) == []


@pytest.mark.parametrize(("reason", "status"), END_REASONS)
async def test_end_status_by_end_reason(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    reason: str,
    status: str,
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason=reason)
        writer.start()
        await settle_tasks()
        await writer.end(disconnected=False)
    (request,) = requests_to(site, END_LOG)
    assert request.params["status"] == status
    assert request.headers["idempotency-key"] == f"end-{REF}"


async def test_end_without_reached_ended_state_is_failed(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason=None)
        writer.start()
        await settle_tasks()
        await writer.end_at_shutdown(disconnected=False)
    (request,) = requests_to(site, END_LOG)
    assert request.params["status"] == "Failed"


async def test_end_body_identical_across_retries(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        real_call = call.trusted.call
        seen: list[tuple[str, dict[str, Any]]] = []
        lost = {"once": True}

        async def uncertain_once(method: str, params: Any = None, **kwargs: Any) -> CallOutcome:
            if method == "calls.end_call_log":
                seen.append((kwargs["idempotency_key"], dict(params)))
                if lost["once"]:
                    lost["once"] = False
                    return CallOutcome(method=method, status="unknown", retryable=True)
            return await real_call(method, params, **kwargs)

        call.trusted.call = uncertain_once  # type: ignore[method-assign]
        with pytest.raises(CallLogNotConfirmed):
            await writer.end(disconnected=False)
        site.now += timedelta(seconds=5)
        await writer.end(disconnected=False)  # the finalizer's retry
    assert [key for key, _ in seen] == [f"end-{REF}", f"end-{REF}"]
    assert seen[0][1] == seen[1][1]  # built once: the retry sends the same body


async def test_end_outcome_equals_end_session_outcome(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        await search_kb(call.client, "opening hours")
        await writer.end(disconnected=False)  # the freeze: the outcome is resolved_by_ai here
        # The evidence changes after the freeze: a lost ticket write makes its live outcome unknown.
        site.fail_after.extend([httpx2.ReadTimeout("lost"), httpx2.ReadTimeout("lost")])
        await create_ticket(call.client, KeyLedger(), "faq", "Synthetic issue", "Synthetic")
        assert call.runtime.evidence.outcome(disconnected=False) == "unknown"
        assert (
            await call.runtime.close() == "resolved_by_ai"
        )  # the frozen outcome, not the live one
    (end_request,) = requests_to(site, END_LOG)
    (session_end,) = requests_to(site, END)
    assert end_request.params["outcome"] == session_end.params["outcome"] == "resolved_by_ai"
    assert paths(site).index(END_LOG) < paths(site).index(END)  # the log first


async def test_ticket_out_of_scope_retries_same_key_without_ticket(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        ledger = KeyLedger()
        await create_ticket(call.client, ledger, "faq", "Synthetic issue", "Synthetic summary")
        # An escalated ticket of an earlier session is out of scope for this one.
        site.tickets.append(
            FakeTicket(
                ticket_id="HD-OTHER",
                category="faq",
                issue="Synthetic issue",
                summary="Synthetic summary",
                priority="Medium",
                customer=None,
                session="AIS-OTHER",
            )
        )
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        call.runtime.evidence.tickets.append("HD-OTHER")
        await writer.end(disconnected=False)
    first, second = requests_to(site, END_LOG)
    assert first.params["ticket_id"] == "HD-OTHER"
    assert "ticket_id" not in second.params
    assert first.headers["idempotency-key"] == second.headers["idempotency-key"] == f"end-{REF}"
    (log,) = site.call_logs.values()
    assert log.ticket_id is None and log.outcome


async def test_staff_user_only_from_committed_completion(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    # The receiver comes from a real committed handoff.complete (the worker's wiring, the
    # handoff's completed_staff_user), never from a constant or a None the test injects.
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER, live_mic())
        await done(h)
        assert h.handoff.transferred
        assert h.handoff.completed_staff_user == STAFF_USER
        await h.call.writer.end(disconnected=False)
    (end,) = [r for r in site.requests if r.path == END_LOG]
    assert end.params["staff_user"] == STAFF_USER


async def test_unverified_summary_has_no_contact_or_ids(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        await writer.end(disconnected=False)
    (request,) = requests_to(site, END_LOG)
    assert set(request.params) == {
        "started_at",
        "ended_at",
        "status",
        "outcome",
        "summary",
    }  # no contact, no receiver, no ticket on an unverified call
    assert "CONT-" not in request.params["summary"]
    (log,) = site.call_logs.values()
    assert log.contact is None


async def test_shutdown_without_finalization_ends_once(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="max_duration")
        writer.start()
        await settle_tasks()
        await writer.end_at_shutdown(disconnected=False)
        await writer.end_at_shutdown(disconnected=False)  # the second call is a no-op
    assert len(requests_to(site, END_LOG)) == 1
    assert requests_to(site, END_LOG)[0].params["status"] == "Completed"


def test_log_call_is_retired_from_the_contract() -> None:
    assert "calls.log_call" not in PUBLISHED_METHODS
    assert "calls.start_call_log" in PUBLISHED_METHODS
    assert "calls.end_call_log" in PUBLISHED_METHODS


async def test_server_refuses_a_start_after_a_log_call_row_as_call_already_logged(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    # `log_call` is retired from the client, so the earlier row is put on the fake directly.
    async with open_call(site, credential, trusted_credential) as call:
        now = site.now
        session = call.runtime.session_id or ""
        site.call_logs[session] = FakeCallLog(
            call_log_id=f"AI-CALL-{session}",
            session=session,
            principal="ai-trusted-runtime",
            direction="inbound",
            started_at=now,
            ended_at=now,
            summary="",
            ticket_id=None,
            outcome="",
            contact=None,
        )
        outcome = await call.trusted.call(
            START_LOG_METHOD,
            {"direction": "inbound", "started_at": now.isoformat()},
            idempotency_key=f"start-{REF}",
        )
    assert (outcome.http_status, outcome.code) == (403, "policy_refused")
    assert ("calls.start_call_log", "call_already_logged") in site.denials


async def test_server_refuses_an_end_of_a_finished_row_as_call_already_ended(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        site.call_logs[call.runtime.session_id or ""].status = "Completed"  # finished elsewhere
        await writer.end(disconnected=False)
    assert ("calls.end_call_log", "call_already_ended") in site.denials
    assert writer.state == "refused"


def test_summary_builder_needs_no_log_call_fields() -> None:
    # The summary text is built from structured evidence only; the writer reuses it unchanged.
    assert SessionEvidence().summary("unknown", disconnected=False).startswith("AI receptionist")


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


async def test_end_key_is_end_dash_external_ref(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        await writer.end(disconnected=False)
    (request,) = requests_to(site, END_LOG)
    assert request.headers["idempotency-key"] == f"end-{REF}"
    assert writer.state == "ended"  # the fake's key check accepted the key and committed the end


@pytest.mark.parametrize(
    ("method", "params"),
    [
        (START_LOG_METHOD, {"direction": "inbound", "started_at": "2026-12-22T10:00:00+00:00"}),
        (
            END_LOG_METHOD,
            {
                "started_at": "2026-12-22T10:00:00+00:00",
                "ended_at": "2026-12-22T10:01:00+00:00",
                "status": "Completed",
                "outcome": "unknown",
                "summary": "x",
            },
        ),
    ],
)
async def test_a_wrong_key_is_refused_as_invalid_request(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    method: str,
    params: dict[str, Any],
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        outcome = await call.trusted.call(
            method, params, idempotency_key="wrong-key", max_attempts=1
        )
    # The wire answer is the boundary's `invalid_request` (HTTP 400); the reason
    # `idempotency_key_mismatch` is in the body only (call_logs.py `_require_idempotency`).
    assert outcome.code == "invalid_request"
    assert not outcome.succeeded
    assert (method, "idempotency_key_mismatch") in site.denials
    assert site.call_logs == {}  # nothing was written under the wrong key


async def test_a_hashed_room_ref_keys_start_and_end(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    ref = external_ref("room-" + "synthetic" * 30)  # longer than the 140-character ref limit
    assert ref.startswith("room-") and len(ref) == len("room-") + 64
    async with open_call(site, credential, trusted_credential, ref=ref) as call:
        writer = writer_for(call, site, reason="guest_hangup", key=ref)
        writer.start()
        await settle_tasks()
        await writer.end(disconnected=False)
    (start,) = requests_to(site, START_LOG)
    (end,) = requests_to(site, END_LOG)
    assert start.headers["idempotency-key"] == f"start-{ref}"
    assert end.headers["idempotency-key"] == f"end-{ref}"
    assert writer.state == "ended"


@pytest.mark.parametrize("reason", [*(reason for reason, _ in END_REASONS), None])
async def test_log_call_is_never_sent(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    reason: str | None,
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason=reason)
        writer.start()
        await settle_tasks()
        await search_kb(call.client, "opening hours")
        await writer.end(disconnected=True)
        await call.runtime.close(disconnected=True)
    assert LOG_CALL not in paths(site)
    assert START_LOG in paths(site) and END_LOG in paths(site)


# --- failure isolation (restored from the log_call era: S1-4c PR C review B2) ------------------
# The finalizer's order, as tests run it: the call log end is retried while it is not confirmed
# (a bounded number of times here; the finalizer's own window is tested in test_supervisor), then
# close() runs whatever the log did.


async def finalize_like(call: Call, writer: CallLogWriter, *, attempts: int = 3) -> SessionOutcome:
    for _ in range(attempts):
        try:
            await writer.end(disconnected=False)
            break
        except CallLogNotConfirmed:
            continue
    return await call.runtime.close()


@pytest.mark.parametrize("code", ["internal_error", "policy_refused", "forbidden", "unavailable"])
async def test_a_refused_or_failed_log_never_prevents_end_session(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential, code: str
) -> None:
    site.method_errors["ai_call_center.api.calls.end_call_log"] = code
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        assert await finalize_like(call, writer) == "unknown"
        assert writer.state in ("refused", "lost", "pending")
    assert paths(site)[-1] == END and END_LOG in paths(site)
    state = site.session_by_name("AIS-0001")
    assert state is not None and state.state == "ended"


async def test_a_log_transport_failure_never_prevents_end_session(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        # Every attempt of the end fails before reaching the server.
        site.fail_before.extend([httpx2.ConnectError("down")] * 3)
        assert await finalize_like(call, writer) == "unknown"
        assert writer.state == "pending"  # not confirmed: the finalizer's window would retry it
    assert paths(site)[-1] == END
    state = site.session_by_name("AIS-0001")
    assert state is not None and state.state == "ended"
    (log,) = site.call_logs.values()
    assert log.status == "In Progress"  # the start stands; the end never reached the server


async def test_an_exception_while_building_the_summary_never_prevents_end_session(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(self: SessionEvidence, *args: object, **kwargs: object) -> str:
        raise RuntimeError("synthetic summary failure")

    monkeypatch.setattr(SessionEvidence, "summary", broken)
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        # The outcome is still the evidence's; only the text falls back, and the log is written.
        assert await finalize_like(call, writer) == "unknown"
        assert call.runtime.state == "ended" and call.client.session.ended
    (end,) = requests_to(site, END_LOG)
    assert end.params["summary"] == FALLBACK_TEXT and end.params["outcome"] == "unknown"
    assert paths(site)[-1] == END
    assert writer.state == "ended"


async def test_a_summary_failure_does_not_make_the_log_end_retry_for_the_window(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(self: SessionEvidence, *args: object, **kwargs: object) -> str:
        raise RuntimeError("synthetic summary failure")

    monkeypatch.setattr(SessionEvidence, "summary", broken)
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        await writer.end(disconnected=False)  # one call, no CallLogNotConfirmed
    assert len(requests_to(site, END_LOG)) == 1 and writer.state == "ended"


# --- policy refusals: the ticket, then the receiver, each dropped once (S1-4c PR C review P2) ---


async def test_a_refused_ticket_then_a_refused_receiver_are_each_dropped_once(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    site.tickets.append(FakeTicket("HD-OTHER", "faq", "i", "s", "Low", None, session="AIS-OTHER"))
    audits: list[str] = []
    async with open_call(site, credential, trusted_credential) as call:
        call.runtime.evidence.tickets.append("HD-OTHER")  # an earlier session's ticket
        writer = writer_for(
            call,
            site,
            reason="guest_hangup",
            staff_user="robin.synthetic@example.test",
            audit=audits.append,
        )
        writer.start()
        await settle_tasks()
        await writer.end(disconnected=False)
    ends = requests_to(site, END_LOG)
    # The first send carries the ticket and the receiver; the refusals go on in the agreed order:
    # without the ticket, then with the ticket but without the receiver, then without both.
    assert len(ends) == 4
    assert "ticket_id" in ends[0].params and "staff_user" in ends[0].params
    assert "ticket_id" not in ends[1].params and "staff_user" in ends[1].params
    assert "ticket_id" in ends[2].params and "staff_user" not in ends[2].params
    assert "ticket_id" not in ends[3].params and "staff_user" not in ends[3].params
    assert {r.headers["idempotency-key"] for r in ends} == {f"end-{REF}"}
    assert audits.count("call_log.ticket_dropped") == 1
    assert audits.count("call_log.staff_dropped") == 1
    assert writer.state == "ended"
    (log,) = site.call_logs.values()
    assert log.status == "Completed" and log.ticket_id is None


async def test_a_refusal_that_persists_costs_at_most_three_extra_sends(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    site.method_errors["ai_call_center.api.calls.end_call_log"] = "policy_refused"
    audits: list[str] = []
    async with open_call(site, credential, trusted_credential) as call:
        call.runtime.evidence.tickets.append("HD-OTHER")
        writer = writer_for(
            call,
            site,
            reason="guest_hangup",
            staff_user="robin.synthetic@example.test",
            audit=audits.append,
        )
        writer.start()
        await settle_tasks()
        await writer.end(disconnected=False)
        await writer.end(disconnected=False)  # the finalizer's next call: no more sends
    assert len(requests_to(site, END_LOG)) == 4  # the first send and three extra
    assert writer.state == "refused"
    assert audits.count("call_log.ticket_dropped") == 1
    assert audits.count("call_log.staff_dropped") == 1


async def test_a_refused_ticket_alone_is_dropped_and_the_end_commits(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    site.tickets.append(FakeTicket("HD-OTHER", "faq", "i", "s", "Low", None, session="AIS-OTHER"))
    async with open_call(site, credential, trusted_credential) as call:
        call.runtime.evidence.tickets.append("HD-OTHER")
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        await writer.end(disconnected=False)
    first, second = requests_to(site, END_LOG)
    assert first.params["ticket_id"] == "HD-OTHER" and "ticket_id" not in second.params
    assert writer.state == "ended"


# --- a skipped end: the session is already gone (S1-4c PR C review P4) -----------------------


async def test_an_end_with_the_session_already_gone_is_skipped_and_audited(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    audits: list[str] = []
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup", audit=audits.append)
        writer.start()
        await settle_tasks()
        call.client.session.end()  # the server ended or expired it: nothing can be written
        await writer.end(disconnected=True)
        assert writer.state == "skipped"
    assert requests_to(site, END_LOG) == []
    assert audits.count("call_log.end_skipped") == 1


# --- the limitation L-58 in agent/README.md: what it claims, tested --------------------------


async def test_a_lost_end_leaves_the_row_in_progress_and_is_audited_at_shutdown(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    audits: list[str] = []
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup", audit=audits.append)
        writer.start()
        await settle_tasks()
        site.fail_before.extend([httpx2.ConnectError("down")] * 3)  # every end attempt is lost
        with pytest.raises(CallLogNotConfirmed):
            await writer.end(disconnected=False)  # the finalizer's attempt, not confirmed
        await writer.end_at_shutdown(disconnected=False)  # the shutdown's one attempt
        assert writer.state == "lost"
    (log,) = site.call_logs.values()
    assert log.status == "In Progress" and log.ended_at == log.started_at  # nothing repairs it
    assert "call_log.end_retry" in audits and "call_log.end_lost" in audits


async def test_a_lost_start_is_repaired_by_the_end(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    audits: list[str] = []
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup", audit=audits.append)
        site.fail_before.extend([httpx2.ConnectError("down")] * 3)  # every start attempt is lost
        writer.start()
        await settle_tasks()
        await asyncio.sleep(2.2)  # the start's own pauses between its three attempts (real time)
        assert "call_log.start_lost" in audits
        assert site.call_logs == {}  # no row yet: the start never reached the server
        await writer.end(disconnected=False)
    (log,) = site.call_logs.values()
    assert log.status == "Completed"
    (end,) = requests_to(site, END_LOG)
    assert end.params["started_at"] == log.started_at.isoformat()  # the connect time, from the end


async def test_an_end_clock_more_than_300_seconds_ahead_is_refused_and_the_row_stays_in_progress(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    ahead = {"seconds": 0}
    async with open_call(site, credential, trusted_credential) as call:
        writer = CallLogWriter(
            call.trusted,
            call.runtime,
            call_key=REF,
            clock=lambda: site.now + timedelta(seconds=ahead["seconds"]),
            end_reason=lambda: "guest_hangup",
        )
        writer.start()
        await settle_tasks()
        ahead["seconds"] = 301  # the worker's clock is ahead of the server's
        await writer.end(disconnected=False)
        assert writer.state == "refused"
    (log,) = site.call_logs.values()
    assert log.status == "In Progress"
    (end,) = requests_to(site, END_LOG)
    assert end.params["ended_at"] > site.now.isoformat()


# --- restored from the log_call era (S1-4c PR C review P7, P8): the same coverage, new path ---

TRUSTED_AUTH = "token MARKER-trusted-runtime-key:"
SUMMARY_SHORT = (
    "AI receptionist call (structured summary, no transcript). Outcome: resolved_by_ai. "
    "Ended by: call close. Caller verified: no. Handoff: none. Tickets: 0. "
    "Requests: kb.search_kb ok x1."
)


def end_params(site: FakeSite, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    params: dict[str, Any] = {
        "started_at": site.now.isoformat(),
        "ended_at": (site.now + timedelta(minutes=1)).isoformat(),
        "status": "Completed",
        "outcome": "unknown",
        "summary": "Synthetic summary.",
    }
    params.update(overrides or {})
    return params


async def test_the_end_request_body_and_trusted_headers_are_exact(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup")
        started = site.now
        writer.start()
        await settle_tasks()
        await search_kb(call.client, "opening hours")
        site.now += timedelta(minutes=3)
        await writer.end(disconnected=False)
        assert await call.runtime.close() == "resolved_by_ai"
    end = next(r for r in site.requests if r.path == END_LOG)
    assert end.headers["authorization"].startswith(TRUSTED_AUTH)
    assert end.headers["x-ai-session"] == site.issued_tokens[-1]
    assert end.headers["idempotency-key"] == f"end-{REF}"
    assert end.params == {
        "started_at": started.isoformat(),
        "ended_at": (started + timedelta(minutes=3)).isoformat(),
        "status": "Completed",
        "outcome": "resolved_by_ai",
        "summary": SUMMARY_SHORT,
    }
    (log,) = site.call_logs.values()
    assert (log.call_log_id, log.principal, log.ticket_id) == (
        "AI-CALL-AIS-0001",
        "ai-trusted-runtime",
        None,
    )
    state = site.session_by_name("AIS-0001")
    assert state is not None and (state.state, state.outcome) == ("ended", "resolved_by_ai")


async def test_caller_disconnect_ends_an_abandoned_call(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        assert await finish_like(call, writer, disconnected=True) == "abandoned"
    (params,) = [r.params for r in site.requests if r.path == END_LOG]
    assert params["outcome"] == "abandoned"
    assert "Ended by: caller disconnect." in params["summary"]
    assert "Requests: none." in params["summary"]
    assert paths(site)[-2:] == [END_LOG, END]


async def finish_like(call: Call, writer: CallLogWriter, *, disconnected: bool) -> SessionOutcome:
    await writer.end(disconnected=disconnected)
    return await call.runtime.close(disconnected=disconnected)


async def test_a_second_handoff_in_one_call_names_its_most_recent_ticket(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        ledger = KeyLedger()
        await create_ticket(call.client, ledger, "faq", "Synthetic issue", "Synthetic summary")
        await escalate(call.client, ledger, "warm_transfer", "Caller asked for a person")
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        assert await finish_like(call, writer, disconnected=True) == "escalated"
    (params,) = [r.params for r in site.requests if r.path == END_LOG]
    assert params["ticket_id"] == "HD-00002"  # the most recent ticket of this session
    assert "Handoff: requested. Tickets: 2." in params["summary"]
    assert "HD-0000" not in params["summary"]  # identifiers travel in fields, never the summary
    (log,) = site.call_logs.values()
    assert log.ticket_id == "HD-00002"


async def test_error_and_timeout_outcomes_are_ended_as_unknown(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        # Both attempts lose the response: the ticket write stays open (`unknown`).
        site.fail_after.extend([httpx2.ReadTimeout("lost"), httpx2.ReadTimeout("lost")])
        await create_ticket(call.client, KeyLedger(), "faq", "Synthetic issue", "Synthetic")
        assert await finish_like(call, writer, disconnected=False) == "unknown"
    (params,) = [r.params for r in site.requests if r.path == END_LOG]
    assert params["outcome"] == "unknown"
    assert "ticket.create_ticket unknown x1" in params["summary"]
    assert "ticket_id" not in params  # no ticket ID was ever confirmed


async def test_a_failed_start_sends_neither_the_start_nor_the_end(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    site.method_errors["ai_call_center.api.session.start_session"] = "forbidden"
    async with open_call(site, credential, trusted_credential, start=False) as call:
        assert await call.runtime.start() is False
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        await writer.end(disconnected=True)
        await call.runtime.close(disconnected=True)
    assert paths(site) == [START]
    assert writer.state == "pending"  # never connected: no row, no end


async def test_close_and_the_end_are_each_sent_once(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        await writer.end(disconnected=False)
        await writer.end(disconnected=True)  # the shutdown callback: still once
        await call.runtime.close()
        await call.runtime.close(disconnected=True)

    assert paths(site).count(END_LOG) == 1 and paths(site).count(END) == 1
    assert len(site.call_logs) == 1


async def test_a_lost_end_response_is_replayed_with_the_same_key_and_body(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        site.fail_after.append(httpx2.ReadError("synthetic lost response"))
        with pytest.raises(CallLogNotConfirmed):
            await writer.end(disconnected=False)  # the response is lost: not confirmed
        await writer.end(disconnected=False)  # the finalizer's retry: the same key and body
        assert writer.state == "ended"
    ends = requests_to(site, END_LOG)
    assert len(ends) == 2 and len({r.headers["idempotency-key"] for r in ends}) == 1
    assert ends[0].params == ends[1].params
    assert (
        len(site.call_logs) == 1
        and site.call_logs[next(iter(site.call_logs))].status == "Completed"
    )


async def test_one_end_per_session_replay_and_conflict(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        await writer.end(disconnected=False)
        params = writer.end_params
        assert params is not None
        again = await call.trusted.call(
            END_LOG_METHOD, dict(params), idempotency_key=f"end-{REF}", max_attempts=1
        )
        assert again.succeeded  # the same key and body replay the stored result
        changed = await call.trusted.call(
            END_LOG_METHOD,
            {**params, "outcome": "abandoned"},
            idempotency_key=f"end-{REF}",
            max_attempts=1,
        )
        assert (changed.http_status, changed.code) == (409, "idempotency_conflict")
        second = await call.trusted.call(
            END_LOG_METHOD, dict(params), idempotency_key="end-other", max_attempts=1
        )
        # Only the call's own key form is accepted: another key is refused by the key check.
        assert (second.http_status, second.code) == (400, "invalid_request")
        await call.runtime.close()
    assert len(site.call_logs) == 1
    assert len(requests_to(site, END_LOG)) == 4


async def test_an_end_replayed_after_the_session_ended_is_refused_without_a_result(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        token = call.client.session.token
        await writer.end(disconnected=False)
        params = writer.end_params
        await call.runtime.close()
    key = requests_to(site, END_LOG)[0].headers["idempotency-key"]
    assert params is not None
    async with FrappeClient(
        BASE_URL, trusted_credential, session=SessionContext(token), transport=site.transport()
    ) as trusted:
        replay = await trusted.call(END_LOG_METHOD, params, idempotency_key=key, max_attempts=1)
    assert (replay.http_status, replay.code, replay.operation_id) == (401, "session_expired", None)
    assert replay.data == {}


async def test_a_conversational_credential_never_authorizes_the_end(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    # Owner decision C-09 / 2026-12-01: `AI Receptionist` with a valid bound session -> 403
    # `forbidden` (`role_missing`); no call log, no journal row.
    async with open_call(site, credential, trusted_credential) as call:
        outcome = await call.client.call(
            END_LOG_METHOD, end_params(site), idempotency_key=f"end-{REF}"
        )
        assert (outcome.http_status, outcome.code) == (403, "forbidden")
    assert site.call_logs == {} and log_ops(site) == []


def log_ops(site: FakeSite) -> list[Any]:
    return [op for identity, op in site.journal.items() if identity[2] == END_LOG_METHOD]


async def test_a_ticket_of_another_session_is_refused_like_a_missing_one(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    site.tickets.append(FakeTicket("HD-00001", "faq", "i", "s", "Low", None, session="AIS-9999"))
    async with open_call(site, credential, trusted_credential) as call:
        answers = []
        for ticket_id in ("HD-00001", "HD-09999"):
            outcome = await call.trusted.call(
                END_LOG_METHOD,
                end_params(site, {"ticket_id": ticket_id}),
                idempotency_key=f"end-{REF}",
                max_attempts=1,
            )
            answers.append((outcome.http_status, outcome.status, outcome.code))
        assert answers == [(403, "rejected", "policy_refused")] * 2
    assert site.call_logs == {}
    assert site.denials.count((END_LOG_METHOD, "ticket_out_of_scope")) == 2


@pytest.mark.parametrize(
    "overrides",
    [
        {"transcript": "synthetic"},
        {"contact": "CONT-SYN-0002"},
        {"recording_url": "https://example.test/r"},
        {"session_token": "x"},
        {"status": "Maybe"},
        {"outcome": "great"},
        {"summary": "x" * 2001},
        {"started_at": "2026-12-01T10:00:00"},  # no offset
        {"ended_at": "2026-12-01T09:00:00-05:00"},  # before started_at
        {"ended_at": "2026-12-22T23:59:59+00:00"},  # far in the future (more than 300 s)
    ],
)
async def test_the_fake_rejects_invalid_end_requests_like_the_server(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    overrides: dict[str, Any],
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        outcome = await call.trusted.call(
            END_LOG_METHOD,
            end_params(site, overrides),
            idempotency_key=f"end-{REF}",
            max_attempts=1,
        )
        assert (outcome.http_status, outcome.code) == (400, "invalid_request")
    assert site.call_logs == {}


async def test_a_start_still_in_flight_at_the_end_is_repaired_by_the_end(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    gate = asyncio.Event()
    async with open_call(site, credential, trusted_credential) as call:
        real_call = call.trusted.call

        async def stalled(method: str, *args: Any, **kwargs: Any) -> CallOutcome:
            if method == START_LOG_METHOD:
                await gate.wait()  # the start has not reached the server when the end is sent
            return await real_call(method, *args, **kwargs)

        call.trusted.call = stalled  # type: ignore[method-assign]
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        # The end waits at most START_WAIT_S for the start, then sends with the connect time.
        await writer.end(disconnected=False)
        assert writer.state == "ended"
        gate.set()  # the late start arrives after the end: the server refuses it
        await asyncio.sleep(0.05)
        await settle_tasks()
    (log,) = site.call_logs.values()
    assert log.status == "Completed"
    (end,) = requests_to(site, END_LOG)
    assert end.params["started_at"] == log.started_at.isoformat()
    assert ("calls.start_call_log", "call_already_logged") in site.denials


# --- restored guarantees (S1-4c PR C review R2-P3) -----------------------------------------------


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


async def test_a_verified_contact_stays_on_the_log_when_the_ticket_is_dropped(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    # A real escalation of an earlier session's ticket on a verified session: the end drops the
    # ticket (out of scope) and the Contact of the verified session stays on the call log.
    site.tickets.append(
        FakeTicket("HD-00001", "faq", "i", "s", "Low", "CONT-SYN-0001", session="AIS-EARLIER")
    )
    async with open_call(site, credential, trusted_credential) as call:
        verify_session(call, site)
        result = json.loads(
            await escalate(call.client, KeyLedger(), "callback", "About my ticket", "HD-00001")
        )
        assert result["status"] == "committed"
        writer = writer_for(call, site, reason="guest_hangup")
        writer.start()
        await settle_tasks()
        await writer.end(disconnected=False)
    first, second = requests_to(site, END_LOG)
    assert first.params["ticket_id"] == "HD-00001" and "ticket_id" not in second.params
    (log,) = site.call_logs.values()
    assert log.ticket_id is None and log.contact == "CONT-SYN-0001"
    assert ("calls.end_call_log", "ticket_out_of_scope") in site.denials


async def test_an_invalid_direction_is_refused_for_the_start(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential, start=False) as call:
        for direction in ("sideways", "outbound", ""):
            outcome = await call.trusted.call(
                START_LOG_METHOD,
                {"direction": direction, "started_at": site.now.isoformat()},
                idempotency_key=f"start-{REF}",
                max_attempts=1,
            )
            assert (outcome.http_status, outcome.code) == (400, "invalid_request")
    assert site.call_logs == {}
