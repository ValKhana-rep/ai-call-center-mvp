"""Row T34: a commit that arrives when the call is back in its hold. The real supervisor, state
machine and Frappe effect handlers; the room ports and the Frappe client are fakes."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest

from receptionist import call_contract as cc
from receptionist.call_wiring import CurrentSession, EscalationMap, build_effects
from receptionist.keepalive import SilenceKeepalive
from receptionist.supervisor import CallSupervisor
from tests.test_lost_connections import SECOND, _at, _Wired
from tests.test_supervisor import CALL_KEY, _connected, _supervisor, settle

FRAPPE = (
    "frappe.reset_after_recovery",
    "frappe.mark_unanswered",
    "frappe.mark_unanswered_if_pending",
)


async def _late_commit() -> tuple[CallSupervisor, _Wired, list[tuple[str, Any]], EscalationMap]:
    """initial_hold after the claiming staff left, and then the commit of their handoff."""
    ports, sent = _Wired(), []
    sup = _supervisor(ports)

    async def call(method: str, body: Any, **_kwargs: Any) -> Any:
        sent.append((method, body.get("reason")))
        return SimpleNamespace(status="committed", data={}, retryable=False)

    escalations = EscalationMap()
    escalations.record("T-1", 1)
    effects = build_effects(
        hold=SimpleNamespace(hold=lambda: None, release=lambda: None),
        speaker=mock.AsyncMock(),
        current=CurrentSession(lambda: None),
        supervisor=sup,
        usage_ledger=None,
        binder=None,
        binding=SimpleNamespace(reservation_id="res", call_key=CALL_KEY),  # type: ignore[arg-type]
        lifecycle=mock.AsyncMock(),
        runtime=mock.Mock(),
        end_flush_ms=500,
        audit=ports.audit,
        silence=SilenceKeepalive(),
        transcript=None,
        call_log=None,
        trusted=SimpleNamespace(call=call),  # type: ignore[arg-type]
        escalations=escalations,
    )
    ports.handlers = {name: effects[name] for name in FRAPPE}
    await _connected(sup, ports)
    await _at(sup, ports, 10, cc.EVENT_AI_ESCALATE, live=True, recipients=2)
    await _at(sup, ports, 13, cc.EVENT_AI_LINE_DONE)
    await _at(sup, ports, 20, cc.EVENT_STAFF_CLAIMED, sid="s1", identity="staff-1")
    await _at(sup, ports, 21, cc.EVENT_STAFF_DISCONNECTED, sid="s1", reason="transient")
    assert sup.machine.state == cc.STATE_INITIAL_HOLD
    ports.floor.staff_silent_value = False
    await _at(sup, ports, 22, cc.EVENT_ADMISSION_COMPLETED)
    return sup, ports, sent, escalations


async def test_a_late_commit_returns_the_guest_to_the_ai_without_an_unanswered_mark() -> None:
    sup, ports, sent, _ = await _late_commit()
    ctx = sup.machine.ctx
    assert (ctx.state, ctx.floor, ctx.recovery_reason) == ("ai_recovery", "none", "staff_left")
    assert not sup.admitting() and cc.TIMER_INITIAL_HOLD_MAX not in ctx.timers
    ports.floor.staff_silent_value = True
    await asyncio.sleep(0.1)
    await settle()
    assert sup.machine.state == cc.STATE_AI_ACTIVE
    ports.now = 500 * SECOND  # past T31's deadline
    await sup.submit(None)
    await sup.guest_left("g1", "CLIENT_INITIATED")
    await settle()
    assert sent == [("handoff.reset_after_recovery", "staff_left")]
    await sup.aclose()


async def test_a_second_commit_answer_changes_nothing() -> None:
    sup, ports, sent, _ = await _late_commit()
    before = (sup.machine.state, dict(sup.machine.ctx.timers), sup.machine.ctx.epoch)
    await _at(sup, ports, 23, cc.EVENT_ADMISSION_COMPLETED)
    assert (sup.machine.state, dict(sup.machine.ctx.timers), sup.machine.ctx.epoch) == before
    assert sent == [("handoff.reset_after_recovery", "staff_left")]
    await sup.aclose()


@pytest.mark.parametrize("how", ["guest_hangs_up", "shutdown"])
async def test_an_end_racing_the_row_marks_nothing(how: str) -> None:
    sup, ports, sent, _ = await _late_commit()
    if how == "guest_hangs_up":
        await sup.guest_left("g1", "CLIENT_INITIATED")
        assert sup.machine.ctx.end_reason == "guest_hangup"
    else:
        await sup.aclose()
    await settle()
    ports.floor.staff_silent_value = True
    await asyncio.sleep(0.1)
    assert sent == [("handoff.reset_after_recovery", "staff_left")]
    await sup.aclose()


async def test_a_late_commit_during_an_admission_goes_through_the_hold_to_the_ai() -> None:
    ports = _Wired()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    await _at(sup, ports, 10, cc.EVENT_AI_ESCALATE, live=True, recipients=2)
    await _at(sup, ports, 13, cc.EVENT_AI_LINE_DONE)
    await _at(sup, ports, 20, cc.EVENT_STAFF_CLAIMED, sid="s1", identity="staff-1")
    assert await sup.late_commit()
    assert (sup.machine.state, sup.machine.ctx.recovery_reason) == ("ai_recovery", "staff_left")
    assert not await sup.late_commit()  # nothing left to take it
    await sup.aclose()
    assert not await sup.late_commit()
