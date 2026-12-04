"""Round 6: the `SessionEvidence` state machine is pinned: every reply class against every state of
the operation it answers, and a late reply never reopens a settled write."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from receptionist.config import ApiCredential
from receptionist.contract import CallOutcome
from receptionist.frappe_client import FrappeClient, SessionContext
from receptionist.secrets import Secret
from receptionist.session_runtime import SessionEvidence
from receptionist.tools import KeyLedger, create_ticket
from tests.conftest import BASE_URL, SESSION_TOKEN
from tests.contract_fake import FakeSite
from tests.test_round5_stale_replies import Gates

METHOD = "customer.update_profile_field"
KEY = "k-1"


def reply(kind: str) -> CallOutcome:
    table: dict[str, dict[str, Any]] = {
        "success": {"status": "committed"},
        "settling_failure": {"status": "rejected", "code": "operation_failed"},
        "refusal": {"status": "rejected", "code": "policy_refused"},
        "pending": {"status": "pending"},
        "unknown": {"status": "unknown"},
        "local_session_ended": {"status": "rejected", "code": "session_ended"},
    }
    return CallOutcome(method=METHOD, idempotency_key=KEY, **table[kind])


def evidence_in(state: str) -> SessionEvidence:
    evidence = SessionEvidence()
    if state in ("open", "ambiguous", "settled"):
        evidence.begin(METHOD, KEY)
    if state == "ambiguous":
        evidence.begin(METHOD, KEY)  # a second send of an operation that never got an answer
    if state == "settled":
        evidence.observe(reply("success"))
    return evidence


# (open, unresolved, resolved) after the reply, by (state, reply class).
CLOSED_OK = (False, False, True)
CLOSED_FAILED = (False, True, False)
CLOSED_QUIET = (False, False, False)
OPEN = (True, False, False)
KINDS = ("success", "settling_failure", "refusal", "pending", "unknown", "local_session_ended")
EXPECTED: dict[tuple[str, str], tuple[bool, bool, bool]] = {}
for _state in ("never_begun", "open"):
    EXPECTED |= {
        (_state, "success"): CLOSED_OK,
        (_state, "settling_failure"): CLOSED_FAILED,
        (_state, "refusal"): CLOSED_FAILED,  # a definite answer to the first send
        (_state, "pending"): OPEN,
        (_state, "unknown"): OPEN,
        (_state, "local_session_ended"): CLOSED_QUIET,  # never sent; no failure recorded
    }
EXPECTED |= {
    ("ambiguous", "success"): CLOSED_OK,
    ("ambiguous", "settling_failure"): CLOSED_FAILED,
    ("ambiguous", "refusal"): OPEN,  # says nothing about the attempt that may have landed
    ("ambiguous", "pending"): OPEN,
    ("ambiguous", "unknown"): OPEN,
    ("ambiguous", "local_session_ended"): OPEN,
}
for _kind in KINDS:
    EXPECTED[("settled", _kind)] = CLOSED_OK  # a settled key: a late reply changes nothing


@pytest.mark.parametrize(("state", "kind"), sorted(EXPECTED))
def test_the_evidence_state_machine(state: str, kind: str) -> None:
    evidence = evidence_in(state)
    evidence.observe(reply(kind))
    snapshot = (bool(evidence._open), evidence.unresolved, evidence.resolved)
    assert snapshot == EXPECTED[(state, kind)]


@pytest.mark.parametrize("method", [METHOD, "ticket.create_ticket"])
@pytest.mark.parametrize("late", ["pending", "unknown"])
def test_a_late_uncertain_reply_does_not_reopen_a_settled_write(method: str, late: str) -> None:
    evidence = SessionEvidence()
    evidence.begin(method, KEY)  # call 1, K1: its reply is held in transit
    evidence.begin(method, KEY)  # call 2 replays K1
    evidence.observe(CallOutcome(method=method, status="committed", idempotency_key=KEY))
    before = evidence.outcome(disconnected=False)
    assert before in ("resolved_by_ai", "escalated")
    evidence.observe(CallOutcome(method=method, status=late, idempotency_key=KEY))  # type: ignore[arg-type]
    assert evidence.outcome(disconnected=False) == before


def test_an_unkeyed_failure_after_an_unkeyed_success_still_counts() -> None:
    evidence = SessionEvidence()
    items = {"items": [{"title": "x"}]}
    evidence.observe(CallOutcome(method="kb.search_kb", status="ok", data=items))
    evidence.observe(CallOutcome(method="kb.search_kb", status="failed", code="internal_error"))
    assert evidence.unresolved  # no key: nothing is ever "settled" for it


async def test_a_held_pending_ticket_reply_does_not_reopen_the_settled_write(
    site: FakeSite, credential: ApiCredential
) -> None:
    gates = Gates(site, ".ticket.create_ticket", {0})
    async with FrappeClient(
        BASE_URL,
        credential,
        session=SessionContext(Secret(SESSION_TOKEN)),
        transport=gates.transport(),
    ) as client:
        evidence = SessionEvidence()
        client.add_send_observer(evidence.begin)
        client.add_observer(evidence.observe)
        ledger = KeyLedger()
        args = (client, ledger, "faq", "an issue", "a summary")
        site.write_status = "pending"
        first = asyncio.create_task(create_ticket(*args))  # K1: the reply is pending, held
        await gates.entered[0].wait()
        site.write_status = "committed"
        site.finalize_operations()
        second: dict[str, Any] = json.loads(await create_ticket(*args))  # replays K1: committed
        assert second["status"] == "committed"
        assert evidence.outcome(disconnected=False) == "escalated"
        gates.release[0].set()  # the held `pending` reply arrives late
        await first
        assert evidence.outcome(disconnected=False) == "escalated"
        assert len(site.tickets) == 1
