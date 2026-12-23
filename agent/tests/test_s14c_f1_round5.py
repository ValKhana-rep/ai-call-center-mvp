"""S1-4c F1, fix round 5: while staff have the call (``transferred``, ``staff_hold``) no stop that
comes from an AI session ends it. The model is stopped and silenced at once, the stop is remembered,
and the start gate ends the call when it would go back to an AI. The duration limit is unaffected.

The harness of round 4 (real supervisor, trigger, guard, ledger, starter, factory and model
session; only the SDK session is fake).
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from receptionist import call_contract as cc
from tests.test_s14c_f1_round4 import (
    LIMIT_MS,
    Call,
    FakeAgent,
    Sdk,
    _low,
    _raise_close,
    _until,
    sdk,
)
from tests.test_spend_guard import usage_event
from tests.test_supervisor import SECOND, settle

__all__ = ["sdk"]  # the fixture

STAFF_STATES = ("transferred", "staff_hold")
FOUR = ("spend-ceiling", "max-turns", "usage-missing", "context-breach")
SETTINGS: dict[str, Any] = {
    "spend-ceiling": _low(),
    "max-turns": {"max_model_turns": 1},
    "usage-missing": {},
    "context-breach": {},
}


def _usage(call: Call, prompt: int = 10) -> None:
    call.guard.observe(usage_event(prompt, 10))


def _generation(session: FakeAgent) -> None:
    session.realtime.emit("generation_created", None)


def _fire(call: Call, old: FakeAgent, reason: str, event: str = "usage") -> None:
    """The old session does what makes the guard stop for ``reason``."""
    if reason == "usage-missing":
        _generation(old)
        call.timers.run_last()  # its usage watchdog deadline
    elif reason == "context-breach":
        _usage(call, prompt=20_000)
    elif event == "usage":
        _usage(call)
    else:
        _generation(old)


async def _staff_call(
    call: Call, state: str, close: str = "hung", charge: bool = True
) -> FakeAgent:
    """Staff have the call; the old AI session's close is still open, or has raised."""
    old = await call.reach("staff_admitting")
    old.close_gate.clear()
    raising = asyncio.ensure_future(_raise_close(old, "early")) if close == "raised" else None
    await call.transfer()
    if raising is not None:
        await raising
    elif charge:
        await asyncio.sleep(LIMIT_MS / 1000 + 0.05)  # past the limit: charged as missing
    await settle()
    if state == "staff_hold":
        call.ports.now = 60 * SECOND
        await call.sup.capability(cc.EVENT_CAP_HOLD, epoch=call.sup.machine.ctx.epoch)
    assert call.sup.machine.state == state
    return old


def _lines(caplog: pytest.LogCaptureFixture, reason: str) -> int:
    return sum(
        1
        for record in caplog.records
        if record.getMessage().startswith("call spend stop:")
        and f"reason={reason}" in record.getMessage()
    )


def _goes_on(call: Call, state: str) -> None:
    assert call.sup.machine.state == state and not call.ends
    assert call.stops == [] and call.shutdowns == []
    assert call.trigger.stopping is False


async def _ends_once_for_the_budget(call: Call) -> None:
    await _until(lambda: bool(call.binder.settled))
    await settle()
    assert call.ends == ["C16"] and call.sup.machine.ctx.end_reason == "max_duration"
    assert call.ports.effects.count("frappe.end_session") == 1
    assert len(call.sdk.started) == 1  # no AI session started, not even a short one
    assert call.ports.spoken == [] or call.ports.spoken == ["ai.say:transition"]
    assert call.shutdowns == []


# --- the staff call goes on --------------------------------------------------------------------


@pytest.mark.parametrize("state", STAFF_STATES)
@pytest.mark.parametrize("close", ["hung", "raised"])
@pytest.mark.parametrize("event", ["usage", "generation"])
async def test_a_charged_old_session_never_ends_the_staff_call(
    sdk: Sdk, caplog: pytest.LogCaptureFixture, state: str, close: str, event: str
) -> None:
    caplog.set_level(logging.WARNING, logger="receptionist.spend")
    call = Call(sdk, **_low())
    old = await _staff_call(call, state, close)
    assert call.charged == pytest.approx(call.reserve)
    old.input.enabled = old.output.enabled = True  # the guard itself must silence it
    before = call.charged
    _fire(call, old, "spend-ceiling", event)
    _fire(call, old, "spend-ceiling", event)
    await settle()
    _goes_on(call, state)
    assert old.silent
    assert _lines(caplog, "spend-ceiling") == 1
    if event == "usage":
        assert call.charged > before  # counted


async def test_the_default_ceiling_near_its_end_never_ends_the_staff_call(sdk: Sdk) -> None:
    call = Call(sdk)
    old = await _staff_call(call, "transferred", charge=False)
    call.guard._cum = 1.30
    await asyncio.sleep(LIMIT_MS / 1000 + 0.05)
    assert call.charged > 1.30
    _fire(call, old, "spend-ceiling")
    await settle()
    _goes_on(call, "transferred")


@pytest.mark.parametrize("state", STAFF_STATES)
@pytest.mark.parametrize("reason", FOUR)
async def test_no_stop_of_an_ai_session_ends_a_staff_call(
    sdk: Sdk, caplog: pytest.LogCaptureFixture, state: str, reason: str
) -> None:
    caplog.set_level(logging.WARNING, logger="receptionist.spend")
    call = Call(sdk, **SETTINGS[reason])
    old = await _staff_call(call, state)
    old.input.enabled = old.output.enabled = True
    _fire(call, old, reason)
    await settle()
    _goes_on(call, state)
    assert old.silent  # the model is stopped at once
    assert _lines(caplog, reason) == 1


async def test_a_third_open_generation_is_counted_and_never_ends_a_staff_call(sdk: Sdk) -> None:
    call = Call(sdk)
    old = await _staff_call(call, "transferred")
    for _ in range(3):
        _generation(old)
    await settle()
    _goes_on(call, "transferred")
    assert call.guard.summary()["unmetered_generations"] == 3


async def test_hold_and_resume_go_on_after_a_held_back_stop(sdk: Sdk) -> None:
    call = Call(sdk, **_low())
    old = await _staff_call(call, "transferred")
    _fire(call, old, "spend-ceiling")
    await settle()
    call.ports.now = 60 * SECOND
    await call.sup.capability(cc.EVENT_CAP_HOLD, epoch=call.sup.machine.ctx.epoch)
    assert call.sup.machine.state == "staff_hold"
    await settle()  # the staff are verified silent
    call.ports.now = 62 * SECOND
    await call.sup.capability(cc.EVENT_CAP_RESUME, epoch=call.sup.machine.ctx.epoch)
    await settle()
    _goes_on(call, "transferred")


async def test_a_lost_old_session_never_ends_the_staff_call(sdk: Sdk) -> None:
    call = Call(sdk, **_low())
    old = await _staff_call(call, "transferred")
    _fire(call, old, "spend-ceiling")
    call.voice_error = True
    call.wiring.on_close(SimpleNamespace(), old)
    await settle()
    _goes_on(call, "transferred")


# --- back to the AI: one end, and no session ---------------------------------------------------


async def _leave(call: Call, how: str) -> None:
    if how == "staff_leave":
        await call.staff_leave()
    elif how == "return_to_ai":
        call.ports.now += 8 * SECOND
        await call.sup.capability(cc.EVENT_CAP_RETURN_TO_AI, epoch=call.sup.machine.ctx.epoch)
    else:  # the hold limit
        call.ports.now += 301 * SECOND
        await call.sup.submit(None)
    await settle()


@pytest.mark.parametrize(
    ("state", "how"),
    [
        ("transferred", "staff_leave"),
        ("transferred", "return_to_ai"),
        ("staff_hold", "staff_leave"),
        ("staff_hold", "return_to_ai"),
        ("staff_hold", "hold_limit"),
    ],
)
@pytest.mark.parametrize("reason", FOUR)
async def test_going_back_to_the_ai_ends_the_call_once_and_starts_nothing(
    sdk: Sdk, state: str, how: str, reason: str
) -> None:
    call = Call(sdk, **SETTINGS[reason])
    old = await _staff_call(call, state)
    _fire(call, old, reason)
    await settle()
    _goes_on(call, state)
    await _leave(call, how)
    await _ends_once_for_the_budget(call)


async def test_a_standing_block_does_not_hide_a_remembered_stop(sdk: Sdk) -> None:
    call = Call(sdk, **_low())
    old = await call.reach("staff_admitting")
    old.input.error = True  # cannot be silenced
    old.close_gate.clear()
    await call.transfer()
    await asyncio.sleep(LIMIT_MS / 1000 + 0.05)
    _fire(call, old, "spend-ceiling")
    await settle()
    _goes_on(call, "transferred")
    await call.staff_leave()
    await _ends_once_for_the_budget(call)


@pytest.mark.parametrize("how", ["caller", "staff"])
async def test_a_normal_end_of_the_staff_part_keeps_its_reason(sdk: Sdk, how: str) -> None:
    call = Call(sdk, **_low())
    old = await _staff_call(call, "transferred")
    _fire(call, old, "spend-ceiling")
    await settle()
    call.ports.now = 60 * SECOND
    if how == "caller":
        await call.hang_up()
    else:
        await call.sup.capability(cc.EVENT_CAP_HANG_UP, epoch=call.sup.machine.ctx.epoch)
    await _until(lambda: bool(call.binder.settled))
    assert len(call.ends) == 1 and call.ends != ["C16"]
    assert call.sup.machine.ctx.end_reason != "max_duration"
    assert call.stops == [] and len(sdk.started) == 1


@pytest.mark.parametrize("state", STAFF_STATES)
@pytest.mark.parametrize("held_back", [False, True])
async def test_the_duration_limit_still_ends_the_staff_call(
    sdk: Sdk, state: str, held_back: bool
) -> None:
    call = Call(sdk, **_low())
    old = await _staff_call(call, state)
    if held_back:
        _fire(call, old, "spend-ceiling")
        await settle()
    call.timers.calls[0][1]()  # the guard's own 630 s line
    await settle()
    await _until(lambda: bool(call.binder.settled))
    assert call.stops == ["max-duration"] and call.ends == ["C16"]


async def test_the_call_limit_row_still_ends_the_staff_call(sdk: Sdk) -> None:
    call = Call(sdk, **_low())
    old = await _staff_call(call, "transferred")
    _fire(call, old, "spend-ceiling")
    call.ports.now = 901 * SECOND
    await call.sup.submit(None)
    await settle()
    assert call.ends == ["C14"] and call.sup.machine.ctx.end_reason == "max_duration"


# --- every other state stops at once -----------------------------------------------------------


@pytest.mark.parametrize("state", ["ai_active", "initial_hold", "staff_admitting", "ai_recovery"])
@pytest.mark.parametrize("reason", FOUR)
async def test_outside_the_staff_call_every_stop_acts_at_once(
    sdk: Sdk, state: str, reason: str
) -> None:
    call = Call(sdk, **SETTINGS[reason])
    if state == "ai_recovery":
        call.revoke_gate.clear()
    old = await call.reach(state)
    if reason == "spend-ceiling":
        call.guard._cum = call.reserve  # one more reserve ahead passes the ceiling
    _fire(call, old, reason)
    await settle()
    assert call.stops == [reason] and call.ends == ["C16"]
    call.revoke_gate.set()


# --- the moment between states -----------------------------------------------------------------


@pytest.mark.parametrize("fired_in", ["staff_admitting", "ai_active"])
async def test_a_stop_queued_before_the_admission_completes_is_held_back(
    sdk: Sdk, fired_in: str
) -> None:
    call = Call(sdk, **_low())
    old = await call.reach(fired_in)
    async with call.sup._lock:
        call.guard.stop("spend-ceiling")  # queued: the call is not staff's yet
        assert call.trigger.stopping
        queued = asyncio.ensure_future(_admit(call, fired_in))
        await settle()
    await queued
    await settle()
    if fired_in == "staff_admitting":
        _goes_on_after_the_request(call)
        await call.staff_leave()
        await _ends_once_for_the_budget(call)
    else:
        assert call.ends == ["C16"]  # processed first: every other state stops at once
    assert old is sdk.sessions[0]


async def _admit(call: Call, fired_in: str) -> None:
    if fired_in == "staff_admitting":
        await call.transfer()


def _goes_on_after_the_request(call: Call) -> None:
    assert call.sup.machine.state == "transferred" and not call.ends
    assert call.shutdowns == [] and call.trigger.stopping is False


async def test_the_backstop_never_fires_for_a_held_back_stop(sdk: Sdk) -> None:
    call = Call(sdk, **_low())
    old = await call.reach("staff_admitting")
    call.trigger._backstop_ms = 30  # shorter than the silence window the T41 close waits
    old.close_gate.clear()
    call.guard.stop("spend-ceiling")
    events = call.guard.summary()["events"]

    async def late_usage() -> None:
        await asyncio.sleep(0.08)
        assert call.sup.machine.state == "transferred"
        _usage(call)

    late = asyncio.ensure_future(late_usage())
    await call.transfer()
    await late
    await settle()
    await asyncio.sleep(0.05)
    _goes_on_after_the_request(call)
    assert "end.backstop_queued" not in call.ports.audits
    assert call.guard.summary()["events"] == events + 1  # counted while the stop was queued
    old.close_gate.set()
    await call.staff_leave()
    await _ends_once_for_the_budget(call)


async def test_usage_is_counted_while_a_queued_stop_is_not_yet_taken(sdk: Sdk) -> None:
    call = Call(sdk, **_low())
    old = await call.reach("staff_admitting")
    old.close_gate.clear()
    call.guard.stop("spend-ceiling")
    events = call.guard.summary()["events"]
    admit = asyncio.ensure_future(call.transfer())
    await asyncio.sleep(0.05)  # the T41 close holds the lock: the stop is still queued
    assert call.sup.machine.state == "transferred" and call.trigger.stopping
    _usage(call)
    assert call.guard.summary()["events"] == events + 1
    await admit
    await settle()
    _goes_on_after_the_request(call)


async def test_staff_leaving_right_behind_a_held_back_stop_ends_the_call(sdk: Sdk) -> None:
    call = Call(sdk, **_low())
    await call.reach("staff_admitting")
    async with call.sup._lock:
        admit = asyncio.ensure_future(call.transfer())
        await settle()
        call.guard.stop("spend-ceiling")
        await settle()
        leave = asyncio.ensure_future(call.staff_leave())
        await settle()
    await admit
    await leave
    await settle()
    await _ends_once_for_the_budget(call)


async def test_a_stop_fired_while_the_staff_leave_waits_is_not_lost(sdk: Sdk) -> None:
    call = Call(sdk, **_low())
    old = await _staff_call(call, "transferred")
    async with call.sup._lock:
        leave = asyncio.ensure_future(call.staff_leave())
        await settle()
        _fire(call, old, "spend-ceiling")  # read before the leave is applied
        assert call.stops == [] and not call.ends
    await leave
    await settle()
    await _ends_once_for_the_budget(call)


async def test_a_stop_just_after_the_staff_left_acts_at_once(sdk: Sdk) -> None:
    call = Call(sdk, **_low())
    old = await _staff_call(call, "transferred")
    call.revoke_gate.clear()
    await call.staff_leave()
    _fire(call, old, "spend-ceiling")
    await settle()
    assert call.stops == ["spend-ceiling"] and call.ends == ["C16"]
    call.revoke_gate.set()
    await _ends_once_for_the_budget(call)
