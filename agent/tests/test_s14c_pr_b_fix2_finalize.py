"""S1-4c PR B, fix round 2: the finalizer. An in-flight reset or unanswered mark is settled
immediately before the end-session effect, with the whole remaining finalize window, after the
other final writes (clear, transcript). A reset is never scheduled to give up while the call is
live: its budget is the finalize window, which starts at the end. ``end_session`` always gets at
least one attempt. Real handlers (``build_effects``) and the real supervisor; no real sleeps longer
than the finalize window the test sets (100 ms to 1 s).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from tests.test_s14c_pr_b_fix2_recovery import SET_LIVE, TICKET, Rig
from tests.test_s14c_pr_b_round1 import committed, unknown
from tests.test_supervisor import CALL_KEY, settle

RESET = "handoff.reset_after_recovery"
RESET_HEAD = "frappe.reset_after_recovery"


async def _finalize_after_reset(rig: Rig) -> None:
    await rig.connect()
    await rig.warm(TICKET, 1)
    await rig.handlers[RESET_HEAD](f"{RESET_HEAD}:unanswered")
    await rig.sup.guest_left("g1", "CLIENT_INITIATED")


async def _until(predicate: Callable[[], bool], tries: int = 400) -> None:
    for _ in range(tries):
        if predicate():
            return
        await asyncio.sleep(0.002)
    raise AssertionError("condition not reached")


async def test_frappe_returns_late_in_the_window_and_the_reset_commits_before_end_session() -> None:
    release = asyncio.Event()
    saved = committed(RESET, changed=True, handoff_status="requested")
    rig = Rig(
        routes={RESET: [saved]},
        finalize_window_ms=600,
        settle_before_end=True,
        hold=release,
        hold_for=lambda method, params: method == RESET,
    )
    rig.stub("frappe.store_transcript")
    rig.stub("frappe.end_session")
    await _finalize_after_reset(rig)
    await _until(lambda: "frappe.store_transcript" in rig.ports.effects)
    await settle()
    # The other writes ran; the reset is still in flight, so end_session has not run.
    assert "frappe.end_session" not in rig.ports.effects
    release.set()  # Frappe answers in the later part of the window
    await _until(lambda: "frappe.end_session" in rig.ports.effects)
    entry = rig.escalations.current()
    assert entry is not None and entry.reset_task is not None and entry.reset_task.done()
    assert entry.callback_saved is True  # the reset committed with handoff requested
    assert rig.audits.count("reset.unconfirmed") == 0
    assert rig.order.index(RESET) < rig.order.index("frappe.end_session")


async def test_frappe_never_returns_end_session_is_attempted_and_finalization_is_done() -> None:
    never = asyncio.Event()
    rig = Rig(
        finalize_window_ms=100,
        settle_before_end=True,
        hold=never,
        hold_for=lambda method, params: method == RESET,
    )
    rig.stub("frappe.end_session")
    await _finalize_after_reset(rig)
    await _until(lambda: rig.sup.machine.ctx.finalized)
    assert "frappe.end_session" in rig.ports.effects  # attempted once the window closed
    assert rig.sup.machine.ended is True
    assert rig.sup.machine.ctx.finalized is True
    entry = rig.escalations.current()
    assert entry is not None and entry.reset_task is not None
    assert entry.callback_saved is False  # the reset never committed: lost, by design
    entry.reset_task.cancel()
    await settle()


async def test_order_is_clear_then_transcript_then_reset_settled_then_end_session() -> None:
    rig = Rig(finalize_window_ms=1_000, settle_before_end=True)
    settled_at_end: list[bool] = []
    rig.stub("frappe.store_transcript")

    async def end(effect: str) -> None:
        entry = rig.escalations.current()
        assert entry is not None and entry.reset_task is not None
        settled_at_end.append(entry.reset_task.done())
        rig.ports.effects.append(effect)
        rig.order.append("frappe.end_session")

    rig.ports.handlers["frappe.end_session"] = end
    await rig.connect()
    await rig.warm(TICKET, 1)  # an -on is sent, so the clear sends its -off
    await settle()
    await rig.handlers[RESET_HEAD](f"{RESET_HEAD}:unanswered")
    await rig.sup.guest_left("g1", "CLIENT_INITIATED")
    await _until(lambda: "frappe.end_session" in rig.ports.effects)
    assert settled_at_end == [True]
    clears = [i for i, name in enumerate(rig.order) if name == SET_LIVE]
    transcript = rig.order.index("frappe.store_transcript")
    reset = rig.order.index(RESET)
    end_at = rig.order.index("frappe.end_session")
    assert clears[-1] < transcript < end_at
    assert reset < end_at
    assert rig.order[-1] == "frappe.end_session"


async def test_a_reset_is_not_given_up_while_the_call_is_live() -> None:
    # Frappe is unreachable for 20 attempts while the call is live: the reset keeps its key and
    # retries until it commits (its budget starts at the finalize window, at the end of the call).
    saved = committed(RESET, changed=True, handoff_status="requested")
    rig = Rig(routes={RESET: [*[unknown(RESET) for _ in range(20)], saved]})
    await rig.connect()
    await rig.warm(TICKET, 1)
    await rig.handlers[RESET_HEAD](f"{RESET_HEAD}:unanswered")
    entry = rig.escalations.current()
    assert entry is not None and entry.reset_task is not None
    await asyncio.wait_for(entry.reset_task, 2)
    assert len(rig.trusted.sent(RESET)) == 21
    assert {key for _, key in rig.trusted.sent(RESET)} == {f"reset-{CALL_KEY}-1"}
    assert entry.callback_saved is True
    assert rig.audits.count("reset.unconfirmed") == 0
