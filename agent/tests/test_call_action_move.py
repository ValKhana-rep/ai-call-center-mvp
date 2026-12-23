"""S1-4c PR D on F1's final head: the combinations the move must keep.

A held-back stop (F1 round 5: no AI stop ends a staff call while staff have it) meets the staff's
own actions. Return to AI must end the call once with max_duration, start no session, and its press
answers 200 (it was applied). Hang up ends the call once and starts nothing. The close paths keep
D's revocation and answer when a close raises.
"""

from __future__ import annotations

import asyncio

import pytest

from receptionist import call_contract as cc
from receptionist.handoff_endpoint import HandoffRouter
from receptionist.supervisor import _reply_of
from tests.test_call_action_route import WALL, _register, _transferred_call
from tests.test_s14c_f1_round4 import Call, Sdk, _low, _until, sdk  # noqa: F401 - the fixture
from tests.test_s14c_f1_round5 import (
    _ends_once_for_the_budget,
    _fire,
    _goes_on,
    _staff_call,
)
from tests.test_supervisor import SECOND, settle

__all__ = ["sdk"]


@pytest.mark.parametrize("state", ["transferred", "staff_hold"])
async def test_return_to_ai_after_a_held_back_stop_ends_once_answers_200_and_starts_nothing(
    sdk: Sdk, state: str
) -> None:
    call = Call(sdk, **_low())
    old = await _staff_call(call, state)
    _fire(call, old, "spend-ceiling")
    await settle()
    _goes_on(call, state)
    call.ports.now += 8 * SECOND
    press = await call.sup.capability(cc.EVENT_CAP_RETURN_TO_AI, epoch=call.sup.machine.ctx.epoch)
    assert _reply_of(press) == (200, None)  # the press was applied
    assert call.sup.revocation_instant is not None  # recorded before the effects, as always
    await settle()
    await _ends_once_for_the_budget(call)


@pytest.mark.parametrize("state", ["transferred", "staff_hold"])
async def test_hang_up_after_a_held_back_stop_ends_once_and_starts_nothing(
    sdk: Sdk, state: str
) -> None:
    call = Call(sdk, **_low())
    old = await _staff_call(call, state)
    _fire(call, old, "spend-ceiling")
    await settle()
    _goes_on(call, state)
    press = await call.sup.capability(cc.EVENT_CAP_HANG_UP, epoch=call.sup.machine.ctx.epoch)
    assert _reply_of(press) == (200, None)
    await _until(lambda: bool(call.binder.settled))
    await settle()
    assert call.sup.machine.ended
    assert len(call.ends) == 1  # one end: the staff's hang-up, not a second from the stop
    assert call.ports.effects.count("frappe.end_session") == 1
    assert len(call.sdk.started) == 1  # no AI session started
    assert call.shutdowns == []


class _RaisingSession:
    """An AI session whose close raises: not a finished close, and not a hang."""

    def silence(self) -> None:
        return None

    async def aclose(self) -> None:
        raise RuntimeError("the close raised")


async def test_a_raised_close_keeps_the_revocation_the_timer_and_the_answer() -> None:
    """Hang up accepted while its AI close raises: the press is answered 200, and the shutdown that
    follows still records the revocation and leaves no timer armed (a raised close skips nothing)."""
    call = await _transferred_call()
    call.sup.attach_ai_session(_RaisingSession())  # type: ignore[arg-type]
    router = HandoffRouter()
    _register(router, call)
    answer = await router.call_action(
        call.token(action="hang_up", epoch=call.epoch()), now=float(WALL), key=call.key, timeout=5
    )
    assert answer == (200, None)
    await settle()
    await call.sup.aclose()
    assert call.sup.revocation_instant == WALL
    assert call.sup._timer is None
    assert call.sup.machine.ended


async def test_the_revocation_is_recorded_before_the_effects_of_a_hang_up_run() -> None:
    """_revoke() stays before the effects: while a held effect of the hang-up runs, the instant is
    already recorded (a mutation that records it after the effects fails here)."""
    from tests.test_call_action_claim import _gate_effects  # the held-effect helper

    call = await _transferred_call()
    gate, reached = asyncio.Event(), asyncio.Event()
    _gate_effects(call.sup, "lk.remove_participant:staff", gate, reached)
    router = HandoffRouter()
    _register(router, call)
    answer = asyncio.ensure_future(
        router.call_action(
            call.token(action="hang_up", epoch=call.epoch()),
            now=float(WALL),
            key=call.key,
            timeout=5,
        )
    )
    await asyncio.wait_for(reached.wait(), 2)
    assert call.sup.revocation_instant == WALL
    assert await asyncio.wait_for(answer, 2) == (200, None)
    gate.set()
    await call.sup.aclose()
