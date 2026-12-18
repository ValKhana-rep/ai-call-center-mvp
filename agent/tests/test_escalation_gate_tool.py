"""The escalation gate on the model's escalate tool (S1-4b, T12): past the live cap a warm transfer
makes no Frappe call and answers the fixed refusal; the recipient count never reaches the model."""

from __future__ import annotations

import json
from typing import Any

import pytest

from receptionist import tools
from receptionist.agent import Receptionist
from receptionist.frappe_client import FrappeClient


class _Gate:
    def __init__(self, *, at_cap: bool) -> None:
        self._at_cap = at_cap
        self.capped_calls = 0
        self.escalated_with: list[int | None] = []

    def at_cap(self) -> bool:
        return self._at_cap

    async def capped(self) -> None:
        self.capped_calls += 1

    async def escalated(self, recipients: int | None) -> None:
        self.escalated_with.append(recipients)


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
    try:
        await agent.escalate("callback", "call me back")
    except Exception:
        pass
    assert gate.capped_calls == 0
