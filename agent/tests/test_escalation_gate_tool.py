"""The escalation gate on the model's escalate tool (S1-4b, T12): past the live cap a warm transfer
makes no Frappe call and answers the fixed refusal; the recipient count never reaches the model."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any, cast

import pytest

from receptionist import tools
from receptionist.agent import Receptionist
from receptionist.contract import CallOutcome
from receptionist.frappe_client import FrappeClient


class _Gate:
    def __init__(self, *, at_cap: bool, allowed: bool = True) -> None:
        self._at_cap = at_cap
        self._allowed = allowed
        self._lock = asyncio.Lock()
        self.capped_calls = 0
        self.escalated_with: list[tuple[str | None, int | None, int | None]] = []

    def at_cap(self) -> bool:
        return self._at_cap

    def escalation_allowed(self) -> bool:
        return self._allowed

    def warm_lock(self) -> asyncio.Lock:
        return self._lock

    async def capped(self) -> None:
        self.capped_calls += 1

    async def escalated(self, ticket_id: str | None, n: int | None, recipients: int | None) -> None:
        self.escalated_with.append((ticket_id, n, recipients))
        self._allowed = False  # the machine left ai_active: the transfer is pending now


def _agent(gate: _Gate) -> Receptionist:
    return Receptionist(FrappeClient.__new__(FrappeClient), gate=gate)


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"live_recipients": 3}, 3),
        ({"live_recipients": 0}, 0),
        ({"live_recipients": 1000}, 1000),
        ({"live_recipients": True}, None),
        ({"live_recipients": -1}, None),
        ({"live_recipients": 1001}, None),
        ({"live_recipients": "2"}, None),
        ({}, None),
        (None, None),
    ],
)
def test_live_recipients_are_whole_numbers_in_range_only(data: Any, expected: int | None) -> None:
    assert tools.live_recipients_of(data) == expected


def test_the_cap_result_is_the_fixed_refusal_with_no_recipient_count() -> None:
    result = json.loads(tools.ESCALATION_CAP_RESULT)
    assert result["status"] == "rejected"
    assert result["code"] == "escalation_cap"
    assert result["message"] == tools.ESCALATION_CAP_MESSAGE
    assert "live_recipients" not in tools.ESCALATION_CAP_RESULT


async def test_a_warm_transfer_past_the_cap_makes_no_frappe_call() -> None:
    gate = _Gate(at_cap=True)
    agent = _agent(gate)
    result = await agent.escalate("warm_transfer", "needs a person")
    assert result == tools.ESCALATION_CAP_RESULT
    assert gate.capped_calls == 1
    assert gate.escalated_with == []


async def test_the_gate_is_not_asked_about_a_callback_or_a_message_at_the_cap() -> None:
    gate = _Gate(at_cap=True)
    agent = _agent(gate)
    # With no Frappe reachable the callback fails as a transport fault; the gate must not be
    # consulted in either case.
    with contextlib.suppress(Exception):
        await agent.escalate("callback", "call me back")
    assert gate.capped_calls == 0


class _Committed:
    """A Frappe client whose every call commits with the given data (the escalate reply)."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data
        self.calls: list[str] = []

    async def call(self, method: str, params: Any, idempotency_key: str | None = None) -> Any:
        self.calls.append(method)
        return CallOutcome(
            method=method,
            status="committed",
            data=self._data,
            operation_id="op-1",
            idempotency_key=idempotency_key,
        )


@pytest.mark.parametrize(
    ("live", "expected"),
    [
        ({"n": 1, "live_recipients": 3}, [("ticket-1", 1, 3)]),
        ({"n": 2, "live_recipients": "2"}, [("ticket-1", 2, None)]),
        ({"live_recipients": 1}, [("ticket-1", None, 1)]),
        ({"n": "2", "live_recipients": 2}, [("ticket-1", None, 2)]),
        ({"n": True}, [("ticket-1", None, None)]),
        ({}, [("ticket-1", None, None)]),
    ],
)
async def test_a_committed_warm_transfer_reports_the_server_n_and_recipients_to_the_gate(
    live: dict[str, Any], expected: list[tuple[str | None, int | None, int | None]]
) -> None:
    gate = _Gate(at_cap=False)
    client = _Committed({"ticket_id": "ticket-1", "handoff_status": "queued", **live})
    agent = Receptionist(cast(Any, client), gate=gate)
    result = await agent.escalate("warm_transfer", "needs a person")
    assert client.calls == ["ticket.escalate"]
    assert gate.escalated_with == expected
    assert "live_recipients" not in json.loads(result)


async def test_a_second_warm_transfer_while_one_is_pending_is_refused_before_frappe() -> None:
    gate = _Gate(at_cap=False)
    client = _Committed({"ticket_id": "ticket-1", "handoff_status": "queued", "n": 1})
    agent = Receptionist(cast(Any, client), gate=gate)
    first = json.loads(await agent.escalate("warm_transfer", "needs a person"))
    assert first.get("code") != "escalation_unavailable"
    assert client.calls == ["ticket.escalate"]
    second = json.loads(await agent.escalate("warm_transfer", "a second person"))
    assert client.calls == ["ticket.escalate"]  # no second Frappe call
    assert second["status"] == "rejected"
    assert second["code"] == "escalation_unavailable"  # tools.ESCALATION_UNAVAILABLE_RESULT
    assert second["retryable"] is False
    assert gate.capped_calls == 0
    assert gate.escalated_with == [("ticket-1", 1, None)]
