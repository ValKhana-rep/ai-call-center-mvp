"""PR D round 4, B1: an input that waited keeps its arrival time, clamped to the machine's now.

A staff press is stamped when it gets the lock, so the machine's clock can move past a leave
that arrived earlier; the leave is then refused as time_backwards and never sent again. Each
test runs the real supervisor and state table; the lock is held by a holder task so inputs
queue behind it.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest import mock

import pytest

from receptionist import call_contract as cc
from receptionist.call_state import Refused, Transition
from receptionist.supervisor import disconnect_reason
from tests.test_call_action_route import _Call, _transferred_call
from tests.test_supervisor import STAFF, settle

SECOND_MS = 1_000
LEAVES: dict[str, tuple[str, str, str, str]] = {
    # name: (event, livekit reason, sid, the participant who leaves)
    "staff_left": (cc.EVENT_STAFF_DISCONNECTED, "CLIENT_INITIATED", "s1", STAFF),
    "staff_lost": (cc.EVENT_STAFF_DISCONNECTED, "CONNECTION_TIMEOUT", "s1", STAFF),
    "guest_left": (cc.EVENT_GUEST_DISCONNECTED, "CLIENT_INITIATED", "g1", "guest"),
}


async def _hold(sup: Any, gate: asyncio.Event) -> None:
    async with sup._lock:
        await gate.wait()


def _leave_event(call: _Call, leave: str) -> Any:
    name, reason, sid, _who = LEAVES[leave]
    return call.sup.event(name, sid=sid, reason=disconnect_reason(reason))


async def _queued(call: _Call, press: str, leave: str) -> tuple[Any, Any, Any]:
    """Queue ``press`` and then ``leave`` behind a held lock; the clock moves on before release."""
    sup, ports = call.sup, call.ports
    gate = asyncio.Event()
    holder = asyncio.ensure_future(_hold(sup, gate))
    await settle()
    ahead = None
    if press == "stale":  # an accepted hold queued ahead changes the epoch: the press is stale
        ahead = asyncio.ensure_future(call.cap(call.token(action="hold", epoch=call.epoch())))
        await settle()
    token = call.token(action="hold", epoch=call.epoch())
    pressed = asyncio.ensure_future(call.cap(token))
    await settle()
    if press == "refused":  # the connection is gone when the press takes effect
        call.live_state["connected"] = False
    queued_leave = asyncio.ensure_future(sup.submit(_leave_event(call, leave)))
    await settle()
    ports.now += 5 * SECOND_MS  # the lock is taken later than the leave arrived
    gate.set()
    await holder
    if ahead is not None:
        await ahead
    return await pressed, await queued_leave, holder


# (leave, press) -> the contract row that applies the leave, and the state once the call has
# settled. A recovery row (T54, T75) enters ai_recovery; the silent floor then gives T60 (the
# session start) and T62 (recovery.ready): ai_active. A transient loss keeps the state (T55, T76:
# "=") and starts the staff grace. A deliberate guest leave ends the call (C10).
ROWS: dict[tuple[str, str], tuple[str, str]] = {
    ("staff_left", "accepted"): ("T75", "ai_active"),  # held, then left
    ("staff_left", "refused"): ("T54", "ai_active"),  # still transferred, then left
    ("staff_left", "stale"): ("T75", "ai_active"),
    ("staff_lost", "accepted"): ("T76", "staff_hold"),  # held, then lost: grace
    ("staff_lost", "refused"): ("T55", "transferred"),
    ("staff_lost", "stale"): ("T76", "staff_hold"),
    ("guest_left", "accepted"): ("C10", "ended"),
    ("guest_left", "refused"): ("C10", "ended"),
    ("guest_left", "stale"): ("C10", "ended"),
}


def _timers_match_the_machine(call: _Call) -> None:
    """A timer is armed exactly when the machine has a next deadline (the call's own timers)."""
    assert (call.sup._timer is None) == (call.sup.machine.next_deadline() is None)


@pytest.mark.parametrize("press", ["accepted", "refused", "stale"])
@pytest.mark.parametrize("leave", list(LEAVES))
async def test_a_leave_queued_behind_a_press_is_applied_not_refused_as_time_backwards(
    press: str, leave: str
) -> None:
    call = await _transferred_call()
    answer, result, _holder = await _queued(call, press, leave)
    expected = {
        "accepted": (200, None),
        "refused": (403, "capability_mismatch"),
        "stale": (409, "stale_epoch"),
    }[press]
    assert answer == expected
    assert isinstance(result, Transition), result  # applied, not refused
    row, state = ROWS[(leave, press)]
    assert result.row_id == row
    await settle()
    assert call.sup.machine.state == state
    _timers_match_the_machine(call)
    assert call.ports.effects.count("frappe.end_session") == (1 if state == "ended" else 0)
    await call.sup.aclose()


async def test_b_hang_up_then_a_staff_leave_queued_behind_it_ends_the_call_once() -> None:
    """A queued Hang up, then the staff leave behind it. The same with a slow reconnect grant
    holding the lock is in test_call_timer_base.py."""
    call = await _transferred_call()
    gate = asyncio.Event()
    holder = asyncio.ensure_future(_hold(call.sup, gate))
    await settle()
    pressed = asyncio.ensure_future(call.cap(call.token(action="hang_up", epoch=call.epoch())))
    await settle()
    leave = asyncio.ensure_future(call.sup.submit(_leave_event(call, "staff_left")))
    await settle()
    call.ports.now += 5 * SECOND_MS
    gate.set()
    await holder
    assert await pressed == (200, None)
    result = await leave
    assert not (isinstance(result, Refused) and result.reason == "time_backwards")
    assert call.sup.machine.ended
    assert call.ports.effects.count("frappe.end_session") == 1
    await call.sup.aclose()


async def test_c_a_guest_leave_queued_behind_recovery_ready_is_applied_and_ends_the_call() -> None:
    """recovery.ready goes through the when= path (F1); the leave behind it keeps its arrival
    time."""
    call = await _transferred_call()
    sup, ports = call.sup, call.ports
    start_gate = asyncio.Event()
    original_start = ports.start_ai_session

    async def held_start() -> Any:
        await start_gate.wait()  # the recovery session start stays pending: the state stays
        return await original_start()

    ports.start_ai_session = held_start  # type: ignore[method-assign]
    await sup.capability(cc.EVENT_CAP_RETURN_TO_AI, epoch=sup.machine.ctx.epoch)
    await settle()
    assert sup.machine.state == "returned_to_ai"
    gate = asyncio.Event()
    holder = asyncio.ensure_future(_hold(sup, gate))
    await settle()
    ready = asyncio.ensure_future(sup.submit(sup.event(cc.EVENT_RECOVERY_READY), when=lambda: True))
    await settle()
    ports.now += SECOND_MS
    guest = asyncio.ensure_future(sup.submit(_leave_event(call, "guest_left")))
    await settle()
    ports.now += SECOND_MS
    gate.set()
    await holder
    assert isinstance(await ready, Transition)
    result = await guest
    assert isinstance(result, Transition), result
    assert sup.machine.ended
    assert call.ports.effects.count("frappe.end_session") == 1
    start_gate.set()
    await sup.aclose()


async def test_d_a_guest_leave_behind_a_timer_pass_made_before_the_deadline_wins() -> None:
    """The pass is an input: it is judged at the time it was made, not at the lock. Made before the
    deadline and taken at it, it runs no timer, and the guest leave behind it ends the call (C10).
    The max_call timer (C14) does not run first."""
    call = await _transferred_call()
    sup, ports = call.sup, call.ports
    deadline = sup.machine.next_deadline()
    assert deadline is not None
    gate = asyncio.Event()
    holder = asyncio.ensure_future(_hold(sup, gate))
    await settle()
    timer_pass = asyncio.ensure_future(sup.submit(None))  # made before the deadline
    await settle()
    guest = asyncio.ensure_future(sup.submit(_leave_event(call, "guest_left")))
    await settle()
    ports.now = deadline[0]  # both are taken at the deadline
    gate.set()
    await holder
    await timer_pass
    result = await guest
    assert isinstance(result, Transition) and result.row_id == "C10"
    assert sup.machine.ctx.end_reason == "guest_hangup"
    _timers_match_the_machine(call)
    await sup.aclose()


async def test_d2_a_guest_leave_queued_behind_a_timer_pass_that_ran_a_later_timer() -> None:
    """The pass is made at the deadline (C14 runs); the leave arrived earlier and waits behind it.
    It is clamped to the machine's now, not refused: the ended call ignores it (E05)."""
    call = await _transferred_call()
    sup, ports = call.sup, call.ports
    deadline = sup.machine.next_deadline()
    assert deadline is not None
    gate = asyncio.Event()
    holder = asyncio.ensure_future(_hold(sup, gate))
    await settle()
    leave = _leave_event(call, "guest_left")  # arrived before the deadline
    ports.now = deadline[0]
    timer_pass = asyncio.ensure_future(sup.submit(None))
    await settle()
    guest = asyncio.ensure_future(sup.submit(leave))
    await settle()
    gate.set()
    await holder
    await timer_pass
    result = await guest
    assert not (isinstance(result, Refused) and result.reason == "time_backwards")
    assert sup.machine.ended  # the timer that ran first ended the call
    assert sup.machine.ctx.end_reason == "max_duration"
    assert isinstance(result, Transition) and result.row_id == "E05"  # late: ignored after the end
    _timers_match_the_machine(call)
    await sup.aclose()


async def test_guard_an_event_that_arrived_before_a_deadline_wins_over_the_timer() -> None:
    """Rule 5: an event that arrives just before a deadline and is taken after it still wins. The
    guest leave is judged at its arrival, so the timer is not yet due. Re-stamping every input at
    the lock would run the timer first and the call would end by max_duration."""
    call = await _transferred_call()
    sup, ports = call.sup, call.ports
    deadline = sup.machine.next_deadline()
    assert deadline is not None
    gate = asyncio.Event()
    holder = asyncio.ensure_future(_hold(sup, gate))
    await settle()
    guest = asyncio.ensure_future(
        sup.submit(_leave_event(call, "guest_left"))
    )  # before the deadline
    await settle()
    ports.now = deadline[0] + SECOND_MS  # taken after the deadline
    gate.set()
    await holder
    result = await guest
    assert isinstance(result, Transition), result
    assert sup.machine.ended
    assert sup.machine.ctx.end_reason != "max_duration"  # the leave ended it, not the timer
    await sup.aclose()


async def test_e_a_time_backwards_refusal_of_the_machine_is_audited_by_name() -> None:
    """The clamp makes time_backwards impossible for a supervisor input. If the machine still
    refuses one, the refusal is audited by name and returned, never dropped in silence."""
    call = await _transferred_call()
    sup = call.sup
    event = sup.event(cc.EVENT_GUEST_DISCONNECTED, sid="g1", reason="x")
    with mock.patch.object(sup._machine, "step", return_value=Refused("time_backwards")):
        result = await sup._dispatch(event)
    assert result == Refused("time_backwards")
    assert "event.time_backwards" in call.ports.audits
    await sup.aclose()


async def test_f_a_press_that_arrived_before_a_deadline_wins_over_the_timer() -> None:
    """A staff press that arrives before the call's maximum-duration deadline and takes the lock
    after it is applied: the timer is judged at the press's arrival, as any input is. (A press
    judged at the lock would find the timer run first and the call ended.)"""
    call = await _transferred_call()
    sup, ports = call.sup, call.ports
    deadline = sup.machine.next_deadline()
    assert deadline is not None
    gate = asyncio.Event()
    holder = asyncio.ensure_future(_hold(sup, gate))
    await settle()
    pressed = asyncio.ensure_future(call.cap(call.token(action="hold", epoch=call.epoch())))
    await settle()
    ports.now = deadline[0] + SECOND_MS  # taken after the deadline
    gate.set()
    await holder
    assert await pressed == (200, None)  # applied: it arrived in time, so it is not call_ended
    await settle()
    await sup.aclose()
