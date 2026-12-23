"""PR D round 5: what a timer counts from after a wait (B2, B3), and the refused timer (P1).

Inputs, the timer pass included, are judged at their arrival. The timers a step arms count from
the moment the step takes effect, except max_call. Each test runs the real supervisor and state
table; the lock is held by a holder task, and the clock moves while inputs wait. Expected values
come from the contract table (docs/receptionist/contracts/call-state.md), row ids in comments.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any
from unittest import mock

import pytest

from receptionist import call_contract as cc
from receptionist.call_state import CallStateSettings, Event, Refused, Transition
from receptionist.supervisor import CallSupervisor, disconnect_reason
from tests.test_call_action_claim import _gate_effects
from tests.test_call_action_route import WALL, _Call, _transferred_call
from tests.test_supervisor import (
    CALL_KEY,
    GUEST,
    STAFF,
    FakePorts,
    _staff_joins,
    _supervisor,
    settle,
)

SECOND = 1_000
VERIFY_MS = CallStateSettings().floor_verify_ms
STAFF_GRACE_MS = CallStateSettings().staff_grace_ms
HOLD_MAX_MS = CallStateSettings().staff_hold_hard_max_ms
RECOVERY_MS = CallStateSettings().recovery_start_ms


async def _lock(call_or_sup: Any) -> tuple[asyncio.Event, asyncio.Task[None]]:
    """Take the supervisor's lock in a holder task (a slow step ahead of the next inputs)."""
    sup = getattr(call_or_sup, "sup", call_or_sup)
    gate = asyncio.Event()

    async def hold() -> None:
        async with sup._lock:
            await gate.wait()

    holder = asyncio.ensure_future(hold())
    await settle()
    return gate, holder


async def _start(work: Any) -> asyncio.Task[Any]:
    """Run ``work`` as far as it can now: it queues behind the lock."""
    task: asyncio.Task[Any] = asyncio.ensure_future(work)
    await settle()
    return task


async def _release(gate: asyncio.Event, holder: asyncio.Task[None]) -> None:
    gate.set()
    await holder
    await settle()


def _lost(call: _Call, role: str) -> Event:
    name = cc.EVENT_STAFF_DISCONNECTED if role == "staff" else cc.EVENT_GUEST_DISCONNECTED
    sid = "s1" if role == "staff" else "g1"
    return call.sup.event(name, sid=sid, reason=disconnect_reason("CONNECTION_TIMEOUT"))


def _left(call: _Call) -> Event:
    return call.sup.event(
        cc.EVENT_STAFF_DISCONNECTED, sid="s1", reason=disconnect_reason("CLIENT_INITIATED")
    )


def _back(call: _Call, role: str) -> Event:
    if role == "staff":
        return call.sup.event(cc.EVENT_STAFF_RECONNECTED, sid="s2", identity=STAFF)
    return call.sup.event(cc.EVENT_GUEST_RECONNECTED, sid="g2")


def _deadline(call: _Call, timer: str) -> int:
    return call.sup.machine.ctx.timers[timer]


def _goes_on(call: _Call, state: str) -> None:
    assert call.sup.machine.state == state, call.sup.machine.ctx.end_reason
    assert call.ports.effects.count("frappe.end_session") == 0


# --- B2: a staff action that waited ------------------------------------------------------------

# action -> the state once settled. Hold: T50. Return to AI: T52, then T60 and T62.
AFTER: dict[str, str] = {"hold": "staff_hold", "return_to_ai": "ai_active"}


@pytest.mark.parametrize("waited", [0, 1_990, 2_000, 2_500, 4_000])
@pytest.mark.parametrize("action", list(AFTER))
async def test_an_action_that_waited_for_the_lock_is_applied_and_the_call_goes_on(
    action: str, waited: int
) -> None:
    call = await _transferred_call()
    gate, holder = await _lock(call)
    pressed = await _start(call.cap(call.token(action=action, epoch=call.epoch())))
    call.ports.now += waited
    await _release(gate, holder)
    assert await pressed == (200, None)
    await settle()
    _goes_on(call, AFTER[action])
    call.ports.now += 2 * VERIFY_MS  # the silence check was answered: its timer is gone
    await call.sup.submit(None)
    _goes_on(call, AFTER[action])
    await call.sup.aclose()


@pytest.mark.parametrize("action", list(AFTER))
async def test_a_floor_check_that_fails_still_ends_the_call_2_s_after_the_effect(
    action: str,
) -> None:
    call = await _transferred_call()
    call.ports.floor.staff_silent_value = False
    gate, holder = await _lock(call)
    pressed = await _start(call.cap(call.token(action=action, epoch=call.epoch())))
    call.ports.now += 4 * SECOND
    effect = call.ports.now
    await _release(gate, holder)
    assert await pressed == (200, None)
    assert not call.sup.machine.ended
    assert _deadline(call, cc.TIMER_FLOOR_VERIFY) == effect + VERIFY_MS
    call.ports.now = effect + VERIFY_MS - 1
    await call.sup.submit(None)
    assert not call.sup.machine.ended
    call.ports.now = effect + VERIFY_MS
    await call.sup.submit(None)
    assert call.sup.machine.ended  # G06
    assert call.sup.machine.ctx.end_reason == "floor_unverifiable"
    await call.sup.aclose()


async def test_the_published_hold_clock_counts_from_the_effect() -> None:
    """room-metadata: the durations are those at the write. A hold that waited 4 s has its whole
    limit left and no hold time yet."""
    call = await _transferred_call()
    gate, holder = await _lock(call)
    pressed = await _start(call.cap(call.token(epoch=call.epoch())))
    call.ports.now += 4 * SECOND
    await _release(gate, holder)
    assert await pressed == (200, None)
    clock = call.ports.metadata[-1]["clock"]
    assert clock["hold_limit_in_ms"] == HOLD_MAX_MS
    assert clock["hold_elapsed_ms"] == 0
    assert clock["call_elapsed_ms"] == call.ports.now - call.sup.machine.ctx.connected_at
    await call.sup.aclose()


async def test_a_staff_leave_that_waited_starts_the_recovery() -> None:
    call = await _transferred_call()
    gate, holder = await _lock(call)
    leave = await _start(call.sup.submit(_left(call)))
    call.ports.now += 2_500
    await _release(gate, holder)
    result = await leave
    assert isinstance(result, Transition) and result.row_id == "T54"  # -> ai_recovery
    await settle()
    _goes_on(call, "ai_active")  # T60, T62
    await call.sup.aclose()


async def test_a_staff_loss_that_waited_gets_the_whole_grace() -> None:
    call = await _transferred_call()
    gate, holder = await _lock(call)
    lost = await _start(call.sup.submit(_lost(call, "staff")))
    call.ports.now += 2_500
    await _release(gate, holder)
    result = await lost
    assert isinstance(result, Transition) and result.row_id == "T55"  # stays, grace starts
    _goes_on(call, "transferred")
    assert _deadline(call, cc.TIMER_STAFF_GRACE) == call.ports.now + STAFF_GRACE_MS
    await call.sup.aclose()


@pytest.mark.parametrize("state", ["transferred", "staff_hold"])
async def test_a_staff_grace_run_late_starts_the_recovery(state: str) -> None:
    call = await _transferred_call()
    if state == "staff_hold":
        assert await call.cap(call.token(epoch=call.epoch())) == (200, None)
        await settle()
    await call.sup.submit(_lost(call, "staff"))  # T55, T76
    call.ports.now = _deadline(call, cc.TIMER_STAFF_GRACE) + 2_500
    await call.sup.submit(None)  # T57, T78
    await settle()
    _goes_on(call, "ai_active")
    await call.sup.aclose()


# --- B3: the timer pass is judged at the time it was made ---------------------------------------


@pytest.mark.parametrize("role", ["guest", "staff"])
async def test_a_return_before_the_grace_ends_wins_over_a_pass_queued_ahead(role: str) -> None:
    call = await _transferred_call()
    await call.sup.submit(_lost(call, role))  # C11, T55
    timer = cc.TIMER_GUEST_GRACE if role == "guest" else cc.TIMER_STAFF_GRACE
    ends = _deadline(call, timer)
    gate, holder = await _lock(call)
    call.ports.now = ends - 600
    timer_pass = await _start(call.sup.submit(None))
    call.ports.now = ends - 300
    back = await _start(call.sup.submit(_back(call, role)))
    call.ports.now = ends + 3 * SECOND  # the slow step ends after the grace
    await _release(gate, holder)
    await timer_pass
    result = await back
    assert isinstance(result, Transition)
    assert result.row_id == ("C12" if role == "guest" else "T56")
    _goes_on(call, "transferred")
    assert timer not in call.sup.machine.ctx.timers
    await call.sup.aclose()


@pytest.mark.parametrize("role", ["guest", "staff"])
async def test_a_return_after_the_grace_ended_loses_to_the_timer(role: str) -> None:
    call = await _transferred_call()
    await call.sup.submit(_lost(call, role))
    timer = cc.TIMER_GUEST_GRACE if role == "guest" else cc.TIMER_STAFF_GRACE
    ends = _deadline(call, timer)
    gate, holder = await _lock(call)
    call.ports.now = ends - 600
    timer_pass = await _start(call.sup.submit(None))
    call.ports.now = ends + 300
    back = await _start(call.sup.submit(_back(call, role)))
    await _release(gate, holder)
    await timer_pass
    await back
    await settle()
    if role == "guest":
        assert call.sup.machine.ended  # C13
        assert call.sup.machine.ctx.end_reason == "guest_lost"
    else:
        assert call.sup.machine.state == "ai_active"  # T57, T60, T62
    await call.sup.aclose()


# --- max_call: no wait carries a call past its reservation --------------------------------------


async def test_a_guest_join_that_waited_does_not_move_the_call_limit() -> None:
    ports = FakePorts()
    sup = _supervisor(ports, max_call_ms=60 * SECOND)
    ports.now = SECOND
    gate, holder = await _lock(sup)
    joined = await _start(sup.submit(sup.event(cc.EVENT_CALL_CONNECTED, sid="g1")))
    ports.now = 4 * SECOND
    await _release(gate, holder)
    await joined
    assert sup.machine.ctx.connected_at == SECOND
    assert sup.machine.ctx.timers[cc.TIMER_MAX_CALL] == 61 * SECOND
    ports.now = 61 * SECOND
    await sup.submit(None)
    assert sup.machine.ended  # C14
    assert sup.machine.ctx.end_reason == "max_duration"
    await sup.aclose()


async def test_several_long_waits_never_carry_a_call_past_its_reservation() -> None:
    ports = FakePorts()
    wall = [float(WALL)]
    sup = CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping(
            {"max_call_ms": 60 * SECOND, "recovery_reserve_ms": 10 * SECOND}
        ),
        wall_clock=lambda: wall[0],
    )
    call = _Call(sup, ports, wall)
    ports.now = SECOND
    gate, holder = await _lock(call)
    joined = await _start(sup.submit(sup.event(cc.EVENT_CALL_CONNECTED, sid="g1")))  # arrives
    ports.now = 8 * SECOND  # the first long wait
    await _release(gate, holder)
    await joined
    limit = SECOND + 60 * SECOND  # the join's arrival plus the reserved length
    ports.now = 9 * SECOND
    await sup.submit(sup.event(cc.EVENT_AI_ESCALATE, live=True, recipients=2))  # T10
    await sup.submit(sup.event(cc.EVENT_AI_LINE_DONE))  # T21
    await _staff_joins(sup)  # A01, T32
    await settle()  # T40
    await sup.submit(sup.event(cc.EVENT_ADMISSION_COMPLETED))  # T41
    _goes_on(call, "transferred")
    for action, state in (
        ("hold", "staff_hold"),
        ("resume", "transferred"),
        ("hold", "staff_hold"),
        ("return_to_ai", "ai_active"),
    ):
        gate, holder = await _lock(call)
        pressed = await _start(call.cap(call.token(action=action, epoch=call.epoch())))
        call.ports.now += 7 * SECOND
        await _release(gate, holder)
        assert await pressed == (200, None)
        await settle()
        _goes_on(call, state)
        assert _deadline(call, cc.TIMER_MAX_CALL) == limit
        hard = call.sup.machine.ctx.timers.get(cc.TIMER_STAFF_HOLD_HARD)
        assert hard is None or hard == limit - 10 * SECOND  # capped by the window left
    call.ports.now = limit
    await call.sup.submit(None)
    assert call.sup.machine.ended  # C14 at the reserved length
    assert call.sup.machine.ctx.end_reason == "max_duration"
    assert call.sup.machine.ctx.now == limit
    await call.sup.aclose()


async def test_a_hold_that_waited_is_capped_by_the_window_really_left() -> None:
    call = await _transferred_call()
    s = call.sup.machine.settings
    window_end = call.sup.machine.ctx.connected_at + s.max_call_ms - s.recovery_reserve_ms
    call.ports.now = 700 * SECOND
    gate, holder = await _lock(call)
    pressed = await _start(call.cap(call.token(epoch=call.epoch())))
    call.ports.now = 704 * SECOND
    await _release(gate, holder)
    assert await pressed == (200, None)
    assert _deadline(call, cc.TIMER_STAFF_HOLD_HARD) == window_end
    assert call.ports.metadata[-1]["clock"]["hold_limit_in_ms"] == window_end - call.ports.now
    await call.sup.aclose()


async def test_a_hold_taken_after_its_window_closed_goes_straight_to_the_recovery() -> None:
    """Judged at its arrival the window was open (T50); at the effect it is not. The limit is the
    window's end, never later, so T74 runs at once."""
    call = await _transferred_call()
    s = call.sup.machine.settings
    window_end = call.sup.machine.ctx.connected_at + s.max_call_ms - s.recovery_reserve_ms
    call.ports.now = window_end - SECOND
    gate, holder = await _lock(call)
    pressed = await _start(call.cap(call.token(epoch=call.epoch())))
    call.ports.now = window_end + 4 * SECOND
    await _release(gate, holder)
    assert await pressed == (200, None)
    await asyncio.sleep(0.01)  # the overdue hold limit's own timer handle
    await settle()
    _goes_on(call, "ai_active")  # T74, T60, T62
    assert cc.TIMER_STAFF_HOLD_HARD not in call.sup.machine.ctx.timers
    await call.sup.aclose()


# --- the slow reconnect grant ------------------------------------------------------------------


async def _behind_a_slow_grant(
    call: _Call, work: Any
) -> tuple[asyncio.Task[Any], asyncio.Task[None]]:
    """Staff lost (T55) and back (T56); the grant holds the lock while ``work`` queues 5 s."""
    await call.sup.submit(_lost(call, "staff"))
    gate, reached = asyncio.Event(), asyncio.Event()
    _gate_effects(call.sup, "lk.grant_publish", gate, reached)
    rejoin = asyncio.ensure_future(call.sup.staff_joined(STAFF, "s2"))
    await asyncio.wait_for(reached.wait(), 2)
    queued = await _start(work())
    assert not queued.done()
    call.ports.now += 5 * SECOND
    gate.set()
    await rejoin
    await settle()
    return queued, rejoin


@pytest.mark.parametrize("action", ["hold", "return_to_ai", "hang_up"])
async def test_an_action_behind_a_slow_reconnect_grant_is_applied(action: str) -> None:
    call = await _transferred_call()
    pressed, _ = await _behind_a_slow_grant(
        call, lambda: call.cap(call.token(action=action, epoch=call.epoch()))
    )
    assert await pressed == (200, None)
    await settle()
    if action == "hang_up":
        assert call.sup.machine.state == "ended"  # T53
        assert call.ports.effects.count("frappe.end_session") == 1
    else:
        _goes_on(call, AFTER[action])
    await call.sup.aclose()


async def test_a_staff_leave_behind_a_slow_reconnect_grant_starts_the_recovery() -> None:
    call = await _transferred_call()
    leave = lambda: call.sup.submit(  # noqa: E731
        call.sup.event(
            cc.EVENT_STAFF_DISCONNECTED, sid="s2", reason=disconnect_reason("CLIENT_INITIATED")
        )
    )
    queued, _ = await _behind_a_slow_grant(call, leave)
    result = await queued
    assert isinstance(result, Transition) and result.row_id == "T54"
    await settle()
    _goes_on(call, "ai_active")
    await call.sup.aclose()


# --- a late pass runs one row, not a chain ------------------------------------------------------


async def test_a_late_pass_cannot_run_the_hold_limit_the_timeouts_and_the_end_in_one_go() -> None:
    call = await _transferred_call(staff_hold_soft_ms=4 * SECOND, staff_hold_hard_max_ms=6_000)
    assert await call.cap(call.token(epoch=call.epoch())) == (200, None)
    await settle()
    starts = asyncio.Event()  # never set: no recovery session ever finishes starting

    async def stuck() -> Any:
        await starts.wait()
        raise AssertionError("never released")

    call.ports.start_ai_session = stuck  # type: ignore[method-assign]

    async def late_pass(timer: str) -> int:
        """A pass made at ``timer``'s deadline that waits 5 s for the lock: the effect time."""
        call.ports.now = _deadline(call, timer)
        gate, holder = await _lock(call)
        made = await _start(call.sup.submit(None))
        call.ports.now += 5 * SECOND
        effect = call.ports.now
        await _release(gate, holder)
        await made
        return effect

    call.ports.floor.staff_silent_value = False  # hold the silence check open for a look
    effect = await late_pass(cc.TIMER_STAFF_HOLD_HARD)
    _goes_on(call, "ai_recovery")  # T74 only, not G06 in the same pass
    assert _deadline(call, cc.TIMER_FLOOR_VERIFY) == effect + VERIFY_MS
    call.ports.floor.staff_silent_value = True
    await asyncio.sleep(0.05)  # the check's poll
    await settle()
    assert _deadline(call, cc.TIMER_RECOVERY_START) == effect + RECOVERY_MS  # T60
    effect = await late_pass(cc.TIMER_RECOVERY_START)
    _goes_on(call, "ai_recovery")  # T66
    assert _deadline(call, cc.TIMER_RECOVERY_START) == effect + RECOVERY_MS
    await late_pass(cc.TIMER_RECOVERY_START)
    assert call.sup.machine.ended  # T67
    assert call.sup.machine.ctx.end_reason == "recovery_failed"
    await call.sup.aclose()


# --- the machine's own now ----------------------------------------------------------------------


async def test_the_effect_time_does_not_move_the_machines_now() -> None:
    """An input that arrived before an earlier input took effect is still judged at its arrival."""
    call = await _transferred_call()
    call.ports.floor.staff_silent_value = False  # no floor result: it would move now on
    gate, holder = await _lock(call)
    pressed = await _start(call.cap(call.token(epoch=call.epoch())))
    call.ports.now += SECOND
    second = call.ports.now
    lost = await _start(call.sup.submit(_lost(call, "guest")))  # arrives during the wait
    call.ports.now += 3 * SECOND
    await _release(gate, holder)
    assert await pressed == (200, None)
    await lost
    assert call.sup.machine.ctx.now == second  # its arrival, not the effect
    grace = call.sup.machine.settings.guest_grace_ms
    assert _deadline(call, cc.TIMER_GUEST_GRACE) == call.ports.now + grace
    await call.sup.aclose()


def test_the_machine_arms_from_the_effect_time_only_when_it_is_given_one() -> None:
    from receptionist.call_state import CallStateMachine

    for effect, armed in ((None, 100), (5_100, 5_100), (50, 100)):  # never before the event
        machine = CallStateMachine()
        machine.step(Event(cc.EVENT_CALL_CONNECTED, 10, sid="g1"))
        lost = Event(cc.EVENT_GUEST_DISCONNECTED, 100, sid="g1", reason="connection_timeout")
        if effect is not None:
            lost = replace(lost, effect_ms=effect)
        machine.step(lost)
        assert machine.ctx.now == 100
        assert machine.ctx.timers[cc.TIMER_GUEST_GRACE] == armed + machine.settings.guest_grace_ms


# --- P1: a refused timer never freezes the call -------------------------------------------------


async def test_a_timer_the_machine_refuses_is_audited_dropped_and_the_others_still_run() -> None:
    call = await _transferred_call(staff_hold_soft_ms=4 * SECOND, staff_hold_hard_max_ms=6_000)
    assert await call.cap(call.token(epoch=call.epoch())) == (200, None)
    await settle()
    step = call.sup.machine.step
    refusals = 0

    def refuse_the_warning(ev: Event) -> Transition | Refused:
        nonlocal refusals
        if ev.name == f"{cc.TIMER_EVENT_PREFIX}{cc.TIMER_STAFF_HOLD_SOFT}":
            refusals += 1
            if refusals > 3:  # without the drop the pass loops for ever: fail, do not hang
                raise AssertionError("the refused timer is retried without end")
            return Refused("timer_not_armed")
        return step(ev)

    call.ports.now = _deadline(call, cc.TIMER_STAFF_HOLD_HARD)
    with mock.patch.object(call.sup.machine, "step", refuse_the_warning):
        await call.sup.submit(None)
    assert refusals == 1
    assert "timer.dropped" in call.ports.audits
    assert cc.TIMER_STAFF_HOLD_SOFT not in call.sup.machine.ctx.timers
    await settle()
    _goes_on(call, "ai_active")  # the hard limit behind it ran (T74)
    await call.sup.aclose()
