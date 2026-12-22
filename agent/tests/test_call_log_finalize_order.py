"""S1-4c PR C on top of PR B: the final order. The call-log end and the transcript are among the
final writes; the in-flight reset is settled immediately before ``end_session``, with the whole
remaining window. The test has a reset still in flight AND a call-log end that needs a retry."""

from __future__ import annotations

import asyncio

from receptionist.call_log import CallLogNotConfirmed
from tests.test_s14c_pr_b_fix2_finalize import RESET, RESET_HEAD, _until
from tests.test_s14c_pr_b_fix2_recovery import TICKET, Rig
from tests.test_s14c_pr_b_round1 import committed
from tests.test_supervisor import settle

CALL_LOG_END = "frappe.call_log_end"


async def test_order_with_a_reset_in_flight_and_a_call_log_end_that_needs_a_retry() -> None:
    release = asyncio.Event()
    saved = committed(RESET, changed=True, handoff_status="requested")
    rig = Rig(
        routes={RESET: [saved]},
        finalize_window_ms=2_000,
        settle_before_end=True,
        hold=release,
        hold_for=lambda method, params: method == RESET,
    )
    rig.stub("frappe.store_transcript")
    rig.stub("frappe.end_session")
    attempts: list[int] = []  # the call-log end attempts, in order (the first one fails)
    settled_at_end: list[bool] = []

    async def call_log_end(effect: str) -> None:
        attempts.append(len(attempts))
        rig.order.append(CALL_LOG_END)
        if len(attempts) == 1:
            raise CallLogNotConfirmed()  # uncertain: the finalizer retries the same effect
        rig.ports.effects.append(effect)

    async def end_session(effect: str) -> None:
        entry = rig.escalations.current()
        assert entry is not None and entry.reset_task is not None
        settled_at_end.append(entry.reset_task.done())
        rig.ports.effects.append(effect)
        rig.order.append("frappe.end_session")

    settle_inner = rig.sup._before_finalize

    async def settle_recorded(timeout_ms: int) -> None:
        rig.order.append("settle")  # the PR B settle, recorded when the finalizer runs it
        assert settle_inner is not None
        await settle_inner(timeout_ms)

    rig.sup._before_finalize = settle_recorded
    rig.ports.handlers[CALL_LOG_END] = call_log_end
    rig.ports.handlers["frappe.end_session"] = end_session

    await rig.connect()
    await rig.warm(TICKET, 1)
    await rig.handlers[RESET_HEAD](f"{RESET_HEAD}:unanswered")
    await rig.sup.guest_left("g1", "CLIENT_INITIATED")

    # The retry succeeds and the transcript is written while the reset is still in flight.
    await _until(lambda: "frappe.store_transcript" in rig.ports.effects)
    await settle()
    assert len(attempts) == 2 and CALL_LOG_END in rig.ports.effects
    assert "frappe.end_session" not in rig.ports.effects  # held: the reset is not settled yet
    release.set()  # Frappe answers the reset inside the window
    await _until(lambda: "frappe.end_session" in rig.ports.effects)

    assert settled_at_end == [True]  # the reset had settled when end_session ran
    last_log_end = max(i for i, name in enumerate(rig.order) if name == CALL_LOG_END)
    transcript = rig.order.index("frappe.store_transcript")
    end_at = rig.order.index("frappe.end_session")
    settle_at = rig.order.index("settle")
    assert last_log_end < transcript < settle_at < end_at  # the reset settles last, before end
    assert rig.order.index(RESET) < end_at
    assert rig.order[-1] == "frappe.end_session"
    assert rig.audits.count("finalization.write_lost") == 0
