"""S1-4c F1, review round 1, blocker B1: the worker's end requests (``spend.stop`` and
``session.lost``) through the real :class:`CallEndTrigger`, :class:`CallSupervisor` and spend guard.

B1a: a provider error that is queued behind the transfer is ignored. The call goes on, nothing is
shut down, and the trigger is no longer "stopping" (so the AI may speak again where it still does).
B1b: a spend stop is stamped when it gets the supervisor's lock, not when it was requested, so a
stop queued behind an event that moved the call's clock on is applied, not refused.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from receptionist import call_contract as cc
from receptionist.call_state import Event
from receptionist.call_wiring import CallEndTrigger, provider_error_ends_call
from tests.test_s14c_f1_endings import (
    NO_SESSION_STATES,
    OPEN_SESSION_STATES,
    LogSession,
    Model,
    Ports,
    _count,
    _supervisor,
    reach,
)
from tests.test_supervisor import SECOND, settle


def _trigger(sup: Any, shutdowns: list[str], audits: list[str]) -> CallEndTrigger:
    return CallEndTrigger(
        supervisor=lambda: sup,
        shutdown=shutdowns.append,
        tasks=set(),
        audit=audits.append,
        backstop_ms=50,
    )


def _lost_when(sup, model: Model):  # type: ignore[no-untyped-def]
    """The predicate the worker's close handler gives for a provider error of ``model``."""
    return lambda: provider_error_ends_call(sup.machine.state, sup.ai_session, model.session)


async def _quiet(seconds: float = 0.2) -> None:
    await asyncio.sleep(seconds)  # longer than the backstop window of these tests


async def test_a_provider_error_queued_behind_the_transfer_is_ignored() -> None:
    ports = Ports()
    sup = _supervisor(ports)
    model = Model(LogSession(ports.log))
    await reach(sup, ports, "staff_admitting", model)
    # T40: the grant of the microphone holds the supervisor's lock until it is released.
    release = asyncio.Event()
    real_set_permission = ports.floor.set_permission

    async def held_set_permission(identity: str, permission: object) -> None:
        await release.wait()
        await real_set_permission(identity, permission)  # type: ignore[arg-type]

    ports.floor.set_permission = held_set_permission  # type: ignore[method-assign]
    await settle()
    shutdowns: list[str] = []
    trigger = _trigger(sup, shutdowns, [])
    # The transfer (T41) is queued first, then the provider error of the held session.
    admission = asyncio.ensure_future(sup.submit(Event(cc.EVENT_ADMISSION_COMPLETED, ports.now)))
    await settle()
    trigger.request(cc.EVENT_SESSION_LOST, when=_lost_when(sup, model))
    await settle()
    release.set()
    await admission
    await settle()
    await _quiet()
    assert sup.machine.state == cc.STATE_TRANSFERRED
    assert not sup.machine.ended
    assert shutdowns == []  # the backstop did not end the healthy staff call
    assert trigger.stopping is False  # nothing is pending: the AI may speak again


async def test_a_spend_stop_is_stamped_when_it_gets_the_lock_and_is_applied() -> None:
    ports = Ports()
    sup = _supervisor(ports)
    await reach(sup, ports, "ai_active", Model(LogSession(ports.log)))
    # An escalation holds the lock (its live activation hangs), stamped at ten seconds.
    ports.hang_effect = "frappe.call_live_set"
    ports.now = 10 * SECOND
    holder = asyncio.ensure_future(sup.escalate(live=True, recipients=2))
    await settle()  # the holder starts at ten seconds and holds the lock (its effect hangs)
    shutdowns: list[str] = []
    audits: list[str] = []
    trigger = _trigger(sup, shutdowns, audits)
    ports.now = 5 * SECOND  # the spend stop is requested (and its task starts) at five seconds
    trigger.request(cc.EVENT_SPEND_STOP)
    await settle()  # queued behind the holder; a stamp taken here would be five seconds
    ports.now = 10 * SECOND  # the clock moves on while the lock is still held
    ports.hang.set()  # the holder finishes: the spend stop gets the lock at ten seconds
    await holder
    await settle()
    await _quiet()
    assert sup.machine.ended and sup.machine.ctx.end_reason == "max_duration"
    assert shutdowns == []
    assert "end.backstop" not in audits


@pytest.mark.parametrize("order", ["stop_first", "lost_first"])
async def test_a_stop_and_a_provider_error_in_flight_together_end_the_call_once(order: str) -> None:
    ports = Ports()
    sup = _supervisor(ports)
    model = Model(LogSession(ports.log))
    await reach(sup, ports, "ai_active", model)
    shutdowns: list[str] = []
    trigger = _trigger(sup, shutdowns, [])
    if order == "stop_first":
        trigger.request(cc.EVENT_SPEND_STOP)
        trigger.request(cc.EVENT_SESSION_LOST, when=_lost_when(sup, model))
        expected = "max_duration"
    else:
        trigger.request(cc.EVENT_SESSION_LOST, when=_lost_when(sup, model))
        trigger.request(cc.EVENT_SPEND_STOP)
        expected = "provider_error"
    await settle()
    await _quiet()
    assert sup.machine.ended and sup.machine.ctx.end_reason == expected
    assert _count(ports.effects, "frappe.call_log_end") == 1
    assert _count(ports.effects, "frappe.end_session") == 1
    assert shutdowns == []
    assert trigger.stopping  # the call ended: no speech after the end either


@pytest.mark.parametrize("state", OPEN_SESSION_STATES)
async def test_a_provider_error_ends_the_call_once_in_every_open_session_state(state: str) -> None:
    ports = Ports()
    sup = _supervisor(ports)
    model = Model(LogSession(ports.log))
    await reach(sup, ports, state, model)
    model = Model(LogSession(ports.log))  # the open session of the state (the transfer closed one)
    sup.attach_ai_session(model)
    shutdowns: list[str] = []
    trigger = _trigger(sup, shutdowns, [])
    trigger.request(cc.EVENT_SESSION_LOST, when=_lost_when(sup, model))
    await settle()
    await _quiet()
    assert sup.machine.ended and sup.machine.ctx.end_reason == "provider_error"
    assert shutdowns == []


@pytest.mark.parametrize("state", NO_SESSION_STATES)
async def test_a_provider_error_in_a_state_without_a_session_is_dropped_and_speech_resumes(
    state: str,
) -> None:
    ports = Ports()
    sup = _supervisor(ports)
    model = Model(LogSession(ports.log))
    await reach(sup, ports, state, model)  # the transfer closed the session
    shutdowns: list[str] = []
    trigger = _trigger(sup, shutdowns, [])
    speech: list[str] = []

    async def record(name: str) -> None:
        speech.append(name)

    ports.speak = trigger.gate_speech(record)
    trigger.request(cc.EVENT_SESSION_LOST, when=_lost_when(sup, model))
    await settle()
    await _quiet()
    assert sup.machine.state == state and not sup.machine.ended
    assert shutdowns == []
    assert trigger.stopping is False
    await ports.speak("ai.say:transition")
    assert speech == ["ai.say:transition"]  # no pending stop: the line is spoken


async def test_the_ai_speaks_again_after_a_session_lost_for_an_old_session_is_ignored() -> None:
    ports = Ports()
    sup = _supervisor(ports)
    current = Model(LogSession(ports.log))
    await reach(sup, ports, "ai_active", current)
    old = Model(LogSession(ports.log))  # a session that is not the call's current one
    shutdowns: list[str] = []
    trigger = _trigger(sup, shutdowns, [])
    speech: list[str] = []

    async def record(name: str) -> None:
        speech.append(name)

    ports.speak = trigger.gate_speech(record)
    trigger.request(cc.EVENT_SESSION_LOST, when=_lost_when(sup, old))
    await settle()
    await _quiet()
    assert sup.machine.state == cc.STATE_AI_ACTIVE and not sup.machine.ended
    assert shutdowns == [] and trigger.stopping is False
    await ports.speak("ai.say:transition")
    assert speech == ["ai.say:transition"]


async def test_a_provider_error_is_not_applied_after_the_window_when_staff_took_the_call() -> None:
    # Review round 2, P1: the lock is held longer than the backstop window, and staff take the
    # call during the hold (the predicate is false). The backstop must re-read the condition first.
    ports = Ports()
    sup = _supervisor(ports)
    model = Model(LogSession(ports.log))
    await reach(sup, ports, "ai_active", model)
    shutdowns: list[str] = []
    trigger = _trigger(sup, shutdowns, [])
    applies = {"on": True}
    async with sup._lock:  # a transition holds the lock past the backstop window (50 ms here)
        trigger.request(
            cc.EVENT_SESSION_LOST,
            when=lambda: applies["on"] and _lost_when(sup, model)(),
        )
        applies["on"] = False  # the staff take the call while the lock is held
        await _quiet(0.2)
    await _quiet(0.1)
    assert shutdowns == []


async def test_a_provider_error_still_ends_the_call_when_the_lock_is_held_and_it_still_applies() -> (
    None
):
    ports = Ports()
    sup = _supervisor(ports)
    model = Model(LogSession(ports.log))
    await reach(sup, ports, "ai_active", model)
    shutdowns: list[str] = []
    trigger = _trigger(sup, shutdowns, [])
    async with sup._lock:
        trigger.request(
            cc.EVENT_SESSION_LOST,
            when=lambda: _lost_when(sup, model)(),
        )
        await _quiet(0.2)  # still held past the window, the error still applies: the backstop
    await _quiet(0.1)
    assert len(shutdowns) == 1
