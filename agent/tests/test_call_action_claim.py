"""S1-4c PR D, round 3: the staff call action's claim (item 1b) and the guards of item 4b.

A 503 from the wait limit must always mean "not applied"; an applied action always answers 200.
The route (on its loop) and the step (on the call's loop) take ONE atomic claim. These tests run
the real supervisor, the real router and, where stated, the real CallShutdown. Two event loops are
real threads. Keys are generated at run time.
"""

from __future__ import annotations

import asyncio
import logging
import random
import threading
import time
from collections.abc import Awaitable
from typing import Any
from unittest import mock

import pytest

from receptionist import call_contract as cc
from receptionist import handoff_endpoint
from receptionist.call_state import CallStateSettings, Event
from receptionist.call_wiring import CallShutdown
from receptionist.handoff_endpoint import HandoffRouter
from receptionist.supervisor import CallSupervisor, StepClaim
from tests.test_call_action_route import WALL, _Call, _Stub, _transferred_call
from tests.test_supervisor import CALL_KEY, GUEST, STAFF, FakePorts, settle

# action -> (state before, state after an applied action, the effect that gates it)
CASES: dict[str, tuple[str, str, str]] = {
    "hold": ("transferred", "staff_hold", "lk.revoke_publish:staff"),
    "resume": ("staff_hold", "transferred", "lk.grant_publish:staff"),
    "return_to_ai": ("transferred", "returned_to_ai", "lk.revoke_publish:staff"),
    "hang_up": ("transferred", "ended", "lk.remove_participant:staff"),
}
ACTIONS = tuple(CASES)
# The steady state once the effects have run: a return to the AI starts its recovery session,
# which reaches ai_active after the answer has gone out.
FINAL: dict[str, str] = {"return_to_ai": "ai_active"}


async def _prepared(action: str) -> _Call:
    """A transferred call, held first when the action is resume (the state it needs)."""
    call = await _transferred_call()
    if action == "resume":
        assert await call.cap(call.token(action="hold", epoch=call.epoch())) == (200, None)
    return call


def _gate_effects(
    sup: CallSupervisor, prefix: str, gate: asyncio.Event, reached: asyncio.Event
) -> None:
    """Hold the step at the effect whose name starts with ``prefix`` until ``gate`` is set. The
    effects run inside the step, under the lock, after the commit."""
    original = sup._run_effect

    async def gated(effect: str) -> None:
        if effect.startswith(prefix):
            reached.set()
            await gate.wait()
        await original(effect)

    sup._run_effect = gated  # type: ignore[method-assign]


async def _hold_lock(sup: CallSupervisor, gate: asyncio.Event) -> None:
    async with sup._lock:
        await gate.wait()


# --- 1b: the 503 from the wait limit means "not applied", for all four actions ---------------


@pytest.mark.parametrize("action", ACTIONS)
async def test_1b_a_lock_held_past_the_limit_is_503_and_nothing_applies_when_it_clears(
    action: str,
) -> None:
    before, _after, _gate = CASES[action]
    call = await _prepared(action)
    assert call.sup.machine.state == before
    epoch = call.epoch()
    router = HandoffRouter()
    _register_route(router, call)
    token = call.token(action=action, epoch=epoch)
    gate = asyncio.Event()
    holder = asyncio.ensure_future(_hold_lock(call.sup, gate))
    await settle()
    answer = await router.call_action(token, now=float(WALL), key=call.key, timeout=0.05)
    assert answer == (503, "unavailable")  # the wait limit: the route gives up
    gate.set()
    await holder
    await settle()
    assert call.sup.machine.state == before  # nothing applied
    assert call.epoch() == epoch  # no epoch change
    assert await router.call_action(token, now=float(WALL), key=call.key, timeout=5) == (
        409,
        "capability_replayed",
    )  # the token is used up
    await call.sup.aclose()


@pytest.mark.parametrize("action", ACTIONS)
async def test_1b_effects_slower_than_the_limit_answer_200_within_it_and_apply_once(
    action: str,
) -> None:
    _before, after, gated_effect = CASES[action]
    call = await _prepared(action)
    gate, reached = asyncio.Event(), asyncio.Event()
    _gate_effects(call.sup, gated_effect, gate, reached)
    router = HandoffRouter()
    _register_route(router, call)
    loop = asyncio.get_running_loop()
    started = loop.time()
    answer = await router.call_action(
        call.token(action=action, epoch=call.epoch()), now=float(WALL), key=call.key, timeout=0.3
    )
    assert answer == (200, None)
    assert loop.time() - started < 0.3  # the answer is at the commit, not after the effects
    await asyncio.wait_for(reached.wait(), 2)
    assert call.sup.machine.state == after  # applied
    gate.set()
    await settle()
    assert call.sup.machine.state == FINAL.get(action, after)  # still once: not re-applied
    await call.sup.aclose()


@pytest.mark.parametrize("order", ["route_first", "step_first"])
async def test_1b_claim_race_in_both_orders_on_two_loops(order: str) -> None:
    """The route and the call on two different loops (two threads). In route_first the wait ends
    while the lock is still held, so the claim is abandoned before the release; in step_first the
    release comes first and the step claims in time. The answer and the state agree either way."""
    loop_b, _thread = _start_loop()
    call = _run_on(loop_b, _transferred_call())
    router = HandoffRouter()
    _run_on(loop_b, _register_on_loop(router, call))
    gate = _make_gate(loop_b)
    asyncio.run_coroutine_threadsafe(_hold_lock(call.sup, gate), loop_b)
    _wait_locked(loop_b, call.sup)
    token = call.token(action="hold", epoch=call.epoch())
    if order == "route_first":
        answer = await router.call_action(token, now=float(WALL), key=call.key, timeout=0.05)
        loop_b.call_soon_threadsafe(gate.set)  # released only after the route's wait has ended
    else:
        route = asyncio.ensure_future(
            router.call_action(token, now=float(WALL), key=call.key, timeout=2.0)
        )
        await asyncio.sleep(0.01)
        loop_b.call_soon_threadsafe(gate.set)  # the step claims now
        answer = await route
    _run_on(loop_b, asyncio.sleep(0.05))  # let the step on the call's loop run to its end
    if order == "route_first":
        assert answer == (503, "unavailable")
        assert _state(loop_b, call) == "transferred"
    else:
        assert answer == (200, None)
        assert _state(loop_b, call) == "staff_hold"
    _stop_loop(loop_b)


async def test_1b_randomised_race_keeps_503_meaning_not_applied_and_200_meaning_applied() -> None:
    """Many draws of the release time around the wait limit, two loops: a 503 never applied; a 200
    always applied. Both outcomes occur, or the draws do not test the race."""
    loop_b, _thread = _start_loop()
    rng = random.Random(4)  # noqa: S311 - a seeded schedule of release times, not a secret
    outcomes: set[int] = set()
    for _ in range(40):
        call = _run_on(loop_b, _transferred_call())
        router = HandoffRouter()
        _run_on(loop_b, _register_on_loop(router, call))
        gate = _make_gate(loop_b)
        asyncio.run_coroutine_threadsafe(_hold_lock(call.sup, gate), loop_b)
        _wait_locked(loop_b, call.sup)
        token = call.token(action="hold", epoch=call.epoch())
        route = asyncio.ensure_future(
            router.call_action(token, now=float(WALL), key=call.key, timeout=0.02)
        )
        await asyncio.sleep(rng.uniform(0.0, 0.04))
        loop_b.call_soon_threadsafe(gate.set)
        status, _code = await route
        outcomes.add(status)
        await asyncio.sleep(0.01)
        state = _state(loop_b, call)
        if status == 503:
            assert state == "transferred"
        else:
            assert (status, _code) == (200, None) and state == "staff_hold"
    assert outcomes == {200, 503}
    _stop_loop(loop_b)


@pytest.mark.parametrize("action", ACTIONS)
# session.lost (C15) only applies with an open AI session, so a transferred call cannot take it.
@pytest.mark.parametrize("interference", ["spend_stop", "aclose"])
async def test_1b_a_stop_an_end_or_aclose_queued_before_the_claim_answers_call_ended(
    action: str, interference: str
) -> None:
    call = await _prepared(action)
    router = HandoffRouter()
    _register_route(router, call)
    token = call.token(action=action, epoch=call.epoch())
    gate = asyncio.Event()
    holder = asyncio.ensure_future(_hold_lock(call.sup, gate))
    await settle()
    stop: asyncio.Future[Any] | None = None
    if interference != "aclose":  # the stop is queued before the action, so it applies first
        stop = asyncio.ensure_future(call.sup.submit(Event(cc.EVENT_SPEND_STOP, call.ports.now)))
        await settle()
    route = asyncio.ensure_future(
        router.call_action(token, now=float(WALL), key=call.key, timeout=5)
    )
    await settle()
    if interference == "aclose":
        await call.sup.aclose()
    gate.set()
    await holder
    if stop is not None:
        await asyncio.wait_for(stop, 5)
    assert await route == (409, "call_ended")
    if interference == "aclose":
        assert call.sup._closed
    else:
        assert call.sup.machine.ended
    await call.sup.aclose()


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("interference", ["spend_stop", "aclose"])
async def test_1b_a_stop_or_aclose_during_the_effects_keeps_the_200(
    action: str, interference: str
) -> None:
    _before, after, gated_effect = CASES[action]
    call = await _prepared(action)
    gate, reached = asyncio.Event(), asyncio.Event()
    _gate_effects(call.sup, gated_effect, gate, reached)
    router = HandoffRouter()
    _register_route(router, call)
    answer = asyncio.ensure_future(
        router.call_action(
            call.token(action=action, epoch=call.epoch()), now=float(WALL), key=call.key, timeout=5
        )
    )
    await asyncio.wait_for(reached.wait(), 2)
    assert await asyncio.wait_for(answer, 2) == (200, None)  # answered at the commit
    if interference == "aclose":
        await asyncio.wait_for(call.sup.aclose(), 5)  # cancels the owned step
        await settle()
        assert call.sup.machine.state == after
        assert not call.sup._tasks  # no step left running after aclose
    else:
        stop = asyncio.ensure_future(
            call.sup.submit(Event(cc.EVENT_SPEND_STOP, call.ports.now))
        )  # queued behind the effects; it applies after them
        await settle()
        assert not stop.done()
        gate.set()
        await asyncio.wait_for(stop, 5)
        assert call.sup.machine.ended
        await call.sup.aclose()


# --- 1b: the route and the step, the cancelled route ----------------------------------------------


async def test_1b_a_cancelled_route_before_the_claim_abandons_and_applies_nothing() -> None:
    call = await _transferred_call()
    router = HandoffRouter()
    _register_route(router, call)
    token = call.token(action="hold", epoch=call.epoch())
    gate = asyncio.Event()
    holder = asyncio.ensure_future(_hold_lock(call.sup, gate))
    await settle()
    route = asyncio.ensure_future(
        router.call_action(token, now=float(WALL), key=call.key, timeout=5)
    )
    await settle()
    route.cancel()
    with pytest.raises(asyncio.CancelledError):
        await route
    gate.set()
    await holder
    await settle()
    assert call.sup.machine.state == "transferred"
    await call.sup.aclose()


# --- 1b, c3: an exception before the commit is "not applied"; after it, 200 stays ---------------


async def test_c3_an_exception_before_the_commit_is_503_not_applied_and_the_jti_stays_used() -> (
    None
):
    call = await _transferred_call()
    router = HandoffRouter()
    _register_route(router, call)
    token = call.token(action="hold", epoch=call.epoch())
    with mock.patch("receptionist.supervisor.hc.consume", side_effect=RuntimeError("store down")):
        assert await router.call_action(token, now=float(WALL), key=call.key, timeout=5) == (
            503,
            "unavailable",
        )
    assert call.sup.machine.state == "transferred"
    assert await router.call_action(token, now=float(WALL), key=call.key, timeout=5) == (
        409,
        "capability_replayed",
    )
    await call.sup.aclose()


async def test_c3_an_effect_that_hangs_or_fails_after_the_commit_leaves_the_200() -> None:
    call = await _transferred_call()
    gate, reached = asyncio.Event(), asyncio.Event()
    _gate_effects(call.sup, "lk.revoke_publish:staff", gate, reached)  # a hang
    router = HandoffRouter()
    _register_route(router, call)
    assert await router.call_action(
        call.token(action="hold", epoch=call.epoch()), now=float(WALL), key=call.key, timeout=5
    ) == (200, None)
    await asyncio.wait_for(reached.wait(), 2)
    gate.set()
    await call.sup.aclose()
    failing_call = await _transferred_call()
    original = failing_call.sup._run_effect

    async def failing(effect: str) -> None:
        if effect.startswith("lk.revoke_publish:staff"):
            raise RuntimeError("the effect failed")
        await original(effect)

    failing_call.sup._run_effect = failing  # type: ignore[method-assign]
    failing_router = HandoffRouter()
    _register_route(failing_router, failing_call)
    assert await failing_router.call_action(
        failing_call.token(action="hold", epoch=failing_call.epoch()),
        now=float(WALL),
        key=failing_call.key,
        timeout=5,
    ) == (200, None)
    await failing_call.sup.aclose()


# --- c6: staff_left during the effects of Return to AI and Hang up changes nothing ------------


@pytest.mark.parametrize("action", ["return_to_ai", "hang_up"])
async def test_c6_staff_left_while_the_effects_run_queues_and_changes_nothing(action: str) -> None:
    """staff_left arrives during the effects: it queues behind the lock and changes nothing, so
    the call has one recovery (return to AI) or one end (hang up) in total."""
    _before, after, gated_effect = CASES[action]
    call = await _prepared(action)
    gate, reached = asyncio.Event(), asyncio.Event()
    _gate_effects(call.sup, gated_effect, gate, reached)
    router = HandoffRouter()
    _register_route(router, call)
    answer = asyncio.ensure_future(
        router.call_action(
            call.token(action=action, epoch=call.epoch()), now=float(WALL), key=call.key, timeout=5
        )
    )
    await asyncio.wait_for(reached.wait(), 2)
    assert await asyncio.wait_for(answer, 2) == (200, None)
    left = asyncio.ensure_future(call.sup.staff_left(STAFF, "s1", "CLIENT_INITIATED"))
    await settle()
    assert not left.done()  # queued behind the lock held by the effects
    gate.set()
    await asyncio.wait_for(left, 5)
    await settle()
    assert call.sup.machine.state == FINAL.get(action, after)
    if action == "hang_up":
        assert call.ports.effects.count("frappe.end_session") == 1  # one end, not two
    else:
        assert call.ports.log.count("start") == 1  # one recovery session, not two
    await call.sup.aclose()


# --- 4b: the guards have tests that fail when each is removed ----------------------------------


async def test_4b_a_closed_call_runs_no_timer_step_before_refusing_a_queued_input() -> None:
    """The first closed check of capability_input: a queued input of a call shut down while it
    waited runs no timer step (removing the check runs the advance first)."""
    call = await _transferred_call()
    router = HandoffRouter()
    _register_route(router, call)
    token = call.token(action="hold", epoch=call.epoch())
    gate = asyncio.Event()
    holder = asyncio.ensure_future(_hold_lock(call.sup, gate))
    await settle()
    route = asyncio.ensure_future(
        router.call_action(token, now=float(WALL), key=call.key, timeout=5)
    )
    await settle()
    await call.sup.aclose()
    with mock.patch.object(call.sup, "_advance_timers", wraps=call.sup._advance_timers) as advance:
        gate.set()
        await holder
        assert await route == (409, "call_ended")
    advance.assert_not_called()


async def test_4b_a_shutdown_flag_set_while_queued_runs_no_timer_step() -> None:
    """The first closed check of the queued input, alone: the shutdown flag lands while the input
    waits, before aclose cancels the step, so the step runs no timer advance (removing the check
    runs one)."""
    call = await _transferred_call()
    router = HandoffRouter()
    _register_route(router, call)
    token = call.token(action="hold", epoch=call.epoch())
    gate = asyncio.Event()
    holder = asyncio.ensure_future(_hold_lock(call.sup, gate))
    await settle()
    route = asyncio.ensure_future(
        router.call_action(token, now=float(WALL), key=call.key, timeout=5)
    )
    await settle()
    call.sup._closed = True  # the flag only; no cancel, so the queued step still runs
    with mock.patch.object(call.sup, "_advance_timers", wraps=call.sup._advance_timers) as advance:
        gate.set()
        await holder
        assert await route == (409, "call_ended")
    advance.assert_not_called()
    call.sup._closed = False
    await call.sup.aclose()


async def test_4b_a_declined_step_rearms_the_timer() -> None:
    """The route abandons the claim while the lock is held; the step then declines. The decline
    re-arms the timer before it returns (removing that re-arm leaves no timer)."""
    call = await _transferred_call()
    router = HandoffRouter()
    _register_route(router, call)
    token = call.token(action="hold", epoch=call.epoch())
    gate = asyncio.Event()
    holder = asyncio.ensure_future(_hold_lock(call.sup, gate))
    await settle()
    assert await router.call_action(token, now=float(WALL), key=call.key, timeout=0.05) == (
        503,
        "unavailable",
    )
    assert call.sup.machine.next_deadline() is not None
    if call.sup._timer is not None:
        call.sup._timer.cancel()
    call.sup._timer = None  # only the decline's re-arm can arm it now
    gate.set()
    await holder
    await settle()
    assert call.sup._timer is not None
    await call.sup.aclose()


async def test_4b_rearm_of_a_closed_call_arms_no_timer() -> None:
    """The _closed guard in _rearm: a shut-down call with a next deadline arms no timer."""
    call = await _transferred_call()
    assert call.sup.machine.next_deadline() is not None
    await call.sup.aclose()
    call.sup._rearm()
    assert call.sup._timer is None


async def test_t06_a_budget_stop_while_connecting_revokes_and_answers_409() -> None:
    """T06: the budget stop arrives while the call is still connecting; every capability is then
    revoked and answered call_ended."""
    ports = FakePorts()
    clock = [float(WALL)]
    sup = CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping({}),
        wall_clock=lambda: clock[0],
    )
    assert sup.machine.state == cc.STATE_CONNECTING
    await sup.submit(Event(cc.EVENT_SPEND_STOP, 1_000))
    assert sup.machine.ended and sup.revocation_instant == WALL
    call = _Call(sup, ports, clock)
    assert await call.cap(call.token(action="hold", epoch=call.epoch())) == (409, "call_ended")
    await sup.aclose()


# --- helpers for the two-loop tests -----------------------------------------------------------


def _start_loop() -> tuple[asyncio.AbstractEventLoop, threading.Thread]:
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    return loop, thread


def _stop_loop(loop: asyncio.AbstractEventLoop) -> None:
    loop.call_soon_threadsafe(loop.stop)


def _run_on(loop: asyncio.AbstractEventLoop, coro: Awaitable[Any]) -> Any:
    return asyncio.run_coroutine_threadsafe(_as_coro(coro), loop).result(timeout=10)


async def _as_coro(awaitable: Awaitable[Any]) -> Any:
    return await awaitable


def _make_gate(loop: asyncio.AbstractEventLoop) -> asyncio.Event:
    async def make() -> asyncio.Event:
        return asyncio.Event()

    gate: asyncio.Event = _run_on(loop, make())
    return gate


def _wait_locked(loop: asyncio.AbstractEventLoop, sup: CallSupervisor) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if _run_on(loop, _locked(sup)):
            return
        time.sleep(0.005)
    raise AssertionError("the lock was never taken")


async def _locked(sup: CallSupervisor) -> bool:
    return sup._lock.locked()


def _state(loop: asyncio.AbstractEventLoop, call: _Call) -> str:
    async def read() -> str:
        return call.sup.machine.state

    state: str = _run_on(loop, read())
    return state


async def _register_on_loop(router: HandoffRouter, call: _Call) -> None:
    _register_route(router, call)


def _register_route(router: HandoffRouter, call: _Call) -> None:
    async def action(token: str, now: float, key: Any, claim: StepClaim) -> tuple[int, str | None]:
        return await call.sup.capability_token(
            token, key=key, now=now, live_of=call.live, claim=claim
        )

    router.register(_Stub(), room=CALL_KEY, capability=action)  # type: ignore[arg-type]


# --- c3/c5, the step as the call's own task: aclose during Hang up and Return to AI -----------


class _SlowSession:
    def silence(self) -> None:
        return None

    async def aclose(self) -> None:
        await asyncio.sleep(10)


# The effect each action holds in progress (the step is then inside its effects, after the commit).
C5_HELD_EFFECT = {"return_to_ai": "lk.revoke_publish:staff", "hang_up": "ai.session_close"}


@pytest.mark.parametrize("action", ["hang_up", "return_to_ai"])
async def test_c5_aclose_during_the_effects_leaves_nothing_running_and_the_200(action: str) -> None:
    """The answer is 200 at the commit; the step is then held inside one of its effects. aclose
    cancels the owned step: no step is left running, and nothing runs after it."""
    call = await _prepared(action)
    call.sup.attach_ai_session(_SlowSession())
    gate, reached = asyncio.Event(), asyncio.Event()
    _gate_effects(call.sup, C5_HELD_EFFECT[action], gate, reached)
    router = HandoffRouter()
    _register_route(router, call)
    answer = await router.call_action(
        call.token(action=action, epoch=call.epoch()), now=float(WALL), key=call.key, timeout=5
    )
    assert answer == (200, None)
    await asyncio.wait_for(reached.wait(), 2)  # the step is inside the held effect
    steps = set(call.sup._tasks)
    assert steps  # the owned step is among the tasks while its effects run
    await asyncio.wait_for(call.sup.aclose(), 10)  # no deadlock: the step is cancelled
    assert all(task.done() for task in steps)  # no step left running after aclose
    seen = len(call.ports.effects)
    await asyncio.sleep(0.2)
    assert len(call.ports.effects) == seen  # nothing runs after aclose


async def test_c5_aclose_called_from_inside_a_step_does_not_deadlock() -> None:
    call = await _transferred_call()
    done = asyncio.Event()

    async def hook() -> None:
        await call.sup.aclose()  # from inside the step's own effect
        done.set()

    original = call.sup._run_effect

    async def hooked(effect: str) -> None:
        if effect.startswith("lk.revoke_publish:staff"):
            await hook()
        await original(effect)

    call.sup._run_effect = hooked  # type: ignore[method-assign]
    router = HandoffRouter()
    _register_route(router, call)
    assert await asyncio.wait_for(
        router.call_action(
            call.token(action="hold", epoch=call.epoch()), now=float(WALL), key=call.key, timeout=5
        ),
        5,
    ) == (200, None)
    await asyncio.wait_for(done.wait(), 5)


async def test_c5_aclose_through_the_real_call_shutdown_ends_the_call_once() -> None:
    """Hang up accepted, the shutdown during its effects, through the real CallShutdown: the session
    is closed once (runtime.close) and the usage is settled once; nothing runs afterwards."""
    call = await _prepared("hang_up")
    call.sup.attach_ai_session(_SlowSession())
    gate, reached = asyncio.Event(), asyncio.Event()
    _gate_effects(call.sup, C5_HELD_EFFECT["hang_up"], gate, reached)
    router = HandoffRouter()
    _register_route(router, call)
    answer = await router.call_action(
        call.token(action="hang_up", epoch=call.epoch()), now=float(WALL), key=call.key, timeout=5
    )
    assert answer == (200, None)
    await asyncio.wait_for(reached.wait(), 2)  # the effects are under way, held
    runtime = mock.AsyncMock()
    usage = mock.MagicMock()
    usage.settle = mock.AsyncMock()
    shutdown = CallShutdown(
        supervisor=call.sup,
        usage_ledger=usage,
        binder=None,
        binding=mock.Mock(reservation_id="res"),
        lifecycle=mock.AsyncMock(),
        runtime=runtime,
        closing_watch=mock.Mock(disconnected=False),
        trusted=mock.AsyncMock(),
        frappe=mock.AsyncMock(),
        handoff=lambda: None,
        endpoint=lambda: None,
        silence=mock.AsyncMock(),
        transcript=mock.AsyncMock(),
        call_log=mock.AsyncMock(),
    )
    await asyncio.wait_for(shutdown(), 15)
    assert runtime.close.await_count == 1  # end_session: once
    assert usage.settle.await_count == 1  # settlement: once
    seen = len(call.ports.effects)
    await asyncio.sleep(0.2)
    assert len(call.ports.effects) == seen  # nothing runs after the shutdown


# --- A: the route's wait after the claim is bounded --------------------------------------------


async def test_a_loop_that_stops_after_the_claim_answers_503_within_the_settle_limit(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The step takes the claim, then its loop stops: nothing settles the answer. The route answers
    503 within the settle limit, logs one error with no details, and says nothing about applied."""
    monkeypatch.setattr(handoff_endpoint, "CLAIM_SETTLE_LIMIT", 0.2)
    call = await _transferred_call()
    loop_b, _thread = _start_loop()
    claimed = threading.Event()

    async def stalls(token: str, now: float, key: Any, claim: StepClaim) -> tuple[int, str | None]:
        assert claim.start()  # the step takes the claim, then its loop stops
        claimed.set()
        await asyncio.Event().wait()  # never settles
        return 200, None

    router = HandoffRouter()
    _run_on(loop_b, _register_capability(router, call, stalls))
    token = call.token(action="hold", epoch=call.epoch())
    started = time.monotonic()
    route = asyncio.ensure_future(
        router.call_action(token, now=float(WALL), key=call.key, timeout=0.3)
    )
    assert await asyncio.to_thread(claimed.wait, 2)
    _stop_loop(loop_b)  # the call's loop stops after the claim
    assert await asyncio.wait_for(route, 3) == (503, "unavailable")
    assert time.monotonic() - started < 2
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert [r.getMessage() for r in errors] == ["call action unanswered after its claim"]
    await call.sup.aclose()


async def _register_capability(router: HandoffRouter, call: _Call, action: Any) -> None:
    router.register(_Stub(), room=CALL_KEY, capability=action)  # type: ignore[arg-type]


# --- round 4, P3: the deadline check in StepClaim.start ----------------------------------------------


def test_p3_a_claim_whose_deadline_has_passed_is_not_started_and_is_abandoned() -> None:
    """The step must not start past the deadline. Removing the check in StepClaim.start starts it."""
    claim = StepClaim(deadline=time.monotonic() - 1)
    assert claim.start() is False
    assert claim.started is False
    assert claim.abandon() is False  # the deadline check already abandoned it
