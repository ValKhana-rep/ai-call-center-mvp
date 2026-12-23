"""S1-4c PR D on top of S1-4c F1: the staff call actions with F1's ends and F1's bounded close.

The real supervisor (fake ports and a fake clock), the real router and the real F1 end rows.
Nothing opens a socket. Every key is generated at run time.
"""

from __future__ import annotations

import asyncio
from typing import Any

from receptionist import call_contract as cc
from receptionist.call_state import CallStateSettings, Event
from receptionist.handoff_endpoint import CALL_ACTION_TIMEOUT, HandoffRouter
from receptionist.supervisor import AI_SILENCE_AFTER_MS, CallSupervisor
from tests.test_call_action_route import WALL, _Call, _register, _transferred_call
from tests.test_supervisor import CALL_KEY, GUEST, FakePorts, _connected, settle

ACTIONS = ("hold", "resume", "return_to_ai", "hang_up")


async def _ai_active_call() -> _Call:
    ports = FakePorts()
    clock = [float(WALL)]
    sup = CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping({}),
        wall_clock=lambda: clock[0],
    )
    await _connected(sup, ports)
    assert sup.machine.state == cc.STATE_AI_ACTIVE
    return _Call(sup, ports, clock)


async def _every_action_is_call_ended(call: _Call) -> None:
    assert call.sup.machine.ended
    assert call.sup.revocation_instant == WALL  # an end revokes what was issued before it
    for action in ACTIONS:
        token = call.token(action=action, epoch=call.epoch())
        assert await call.cap(token) == (409, "call_ended")
    assert call.sup.machine.state == cc.TERMINAL_STATE


async def test_f1_a_budget_stop_ends_the_call_and_every_later_action_is_409_call_ended() -> None:
    call = await _transferred_call()
    await call.sup.submit(Event(cc.EVENT_SPEND_STOP, call.ports.now))
    await _every_action_is_call_ended(call)
    await call.sup.aclose()


async def test_f1_a_provider_error_ends_the_call_and_every_later_action_is_409_call_ended() -> None:
    call = await _ai_active_call()
    await call.sup.submit(Event(cc.EVENT_SESSION_LOST, call.ports.now))
    await _every_action_is_call_ended(call)
    await call.sup.aclose()


class _SlowSession:
    """An AI session whose close outlives F1's silence window (3 s): the close holds the lock for
    that window, then the state machine goes on while the close runs in its own task."""

    def silence(self) -> None:
        return None

    async def aclose(self) -> None:
        await asyncio.sleep(10)


async def test_f1_a_queued_staff_action_behind_the_ai_close_is_answered_within_the_route_wait() -> (
    None
):
    call = await _transferred_call()
    call.sup.attach_ai_session(_SlowSession())
    router = HandoffRouter()
    _register(router, call)
    loop = asyncio.get_running_loop()
    hang_up = call.token(action="hang_up", epoch=call.epoch())
    late = call.token(action="return_to_ai", epoch=call.epoch())
    async with call.sup._lock:  # both actions arrive and queue behind a serial step
        first = asyncio.ensure_future(
            router.call_action(hang_up, now=float(WALL), key=call.key, timeout=CALL_ACTION_TIMEOUT)
        )
        await settle()
        second = asyncio.ensure_future(
            router.call_action(late, now=float(WALL), key=call.key, timeout=CALL_ACTION_TIMEOUT)
        )
        await settle()
        released = loop.time()
    assert await first == (200, None)  # hang up: its close holds the lock for the silence window
    answer: Any = await second
    assert answer == (409, "call_ended")  # the queued action gets its answer, not a 503
    assert loop.time() - released < CALL_ACTION_TIMEOUT
    await call.sup.aclose()


def test_f1_the_silence_window_is_below_the_route_wait() -> None:
    """The usual lock wait for an AI session close (F1's silence window) stays below the route's
    wait, so a queued staff action is usually answered rather than timed out. This is not a bound:
    unpublish_track, LiveKit API calls (10 s per attempt) and ledger.settle can all take longer. A
    wait that passes ends as "not applied" (the claim), so the 503 stays safe either way."""
    assert AI_SILENCE_AFTER_MS < CALL_ACTION_TIMEOUT * 1000
