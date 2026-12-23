"""S1-4c F1, review round 1, the polish items with a test of their own (real objects throughout):

- P1: a late recovery session that is discarded after its start closes through the bounded close.
- P3: the guard's stop interrupts the model with force, and switches the caller's input off.
- P4: a line that waits for the callback record checks the stop again right before it speaks.
- P5: silencing a model session switches input and output separately; the first error is raised
  after both.
- P7: session.failed queued behind the connect (the state has moved on) is a provider error.
- P9: close_timed_out marks the usage ledger and charges the guard once.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from receptionist import call_contract as cc
from receptionist.call_state import Event
from receptionist.model_session import ModelSession
from receptionist.say_lines import LINE_RECOVERY, LineSpeaker
from receptionist.spend import CallSpendGuard
from tests.test_s14c_f1_endings import (
    LogSession,
    Model,
    Ports,
    _supervisor,
    reach,
)
from tests.test_spend_guard import spend_settings
from tests.test_supervisor import SECOND, STAFF, settle


class _IO:
    def __init__(self, log: list[str], name: str, *, fail: bool = False) -> None:
        self._log = log
        self._name = name
        self._fail = fail

    def set_audio_enabled(self, enabled: bool) -> None:
        self._log.append(f"{self._name}:{enabled}")
        if self._fail:
            raise RuntimeError("synthetic switch failure")


class _GuardSession:
    """The AgentSession stand-in the guard attaches to: interrupt, and the input and output."""

    def __init__(self, log: list[str]) -> None:
        self.log = log
        self.input = _IO(log, "input")
        self.output = _IO(log, "output")

    def on(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def interrupt(self, *, force: bool = False) -> None:
        self.log.append(f"interrupt:{force}")


def test_a_stop_interrupts_with_force_and_switches_the_caller_input_off() -> None:
    log: list[str] = []
    session = _GuardSession(log)
    guard = CallSpendGuard(
        spend_settings(),
        "room-1",
        end_call=lambda _reason: None,
        clock=lambda: 0.0,
        schedule=lambda _delay, _fn: None,
    )
    guard.attach(session)
    guard.stop("max-turns")
    assert "interrupt:True" in log  # forced: a speech that is not interruptible still stops
    assert (
        "input:False" in log
    )  # the caller's input is off: no new turn opens while the lock is busy
    assert log.index("interrupt:True") < log.index("input:False")


def test_silencing_switches_input_and_output_and_raises_the_first_error_after_both() -> None:
    log: list[str] = []
    session = SimpleNamespace(input=_IO(log, "input", fail=True), output=_IO(log, "output"))
    model = ModelSession(session, lambda _usage, _token=None: None)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError):
        model.silence()
    assert log == ["input:False", "output:False"]  # both switched off, the error raised after


def _holding(sup: Any) -> Callable[[], Any]:
    """The supervisor supplier of a trigger (read on each request, so the test holds one)."""
    return lambda: sup


async def test_a_line_waiting_for_the_callback_record_is_not_spoken_once_the_call_stops() -> None:
    release = asyncio.Event()
    audits: list[str] = []
    stopping = {"value": False}

    async def promise() -> bool:
        await release.wait()
        return True

    speaker = LineSpeaker(
        current_ai=lambda: None,  # a speaking session would record say.no_session otherwise
        submit_line_done=lambda: asyncio.sleep(0),
        reason_of=lambda: "unanswered",
        floor_is_ai=lambda: True,
        audit=audits.append,
        promise=promise,
        stopping=lambda: stopping["value"],
    )
    await speaker(f"ai.say:{LINE_RECOVERY}")  # the line waits for the callback record
    stopping["value"] = True  # the call stops while the line waits
    release.set()
    await settle()
    await asyncio.sleep(0.01)
    assert "say.skipped_stopping" in audits
    assert "say.no_session" not in audits  # nothing was started


async def test_a_session_failed_queued_behind_the_connect_is_a_provider_error_of_the_session() -> (
    None
):
    from receptionist.call_wiring import CallEndTrigger, provider_error_ends_call

    ports = Ports()
    sup = _supervisor(ports)
    model = Model(LogSession(ports.log))
    await reach(sup, ports, "ai_active", model)  # the connect was applied first
    shutdowns: list[str] = []
    trigger = CallEndTrigger(
        supervisor=lambda: sup,
        shutdown=shutdowns.append,
        tasks=set(),
        audit=lambda _name: None,
        backstop_ms=50,
    )
    trigger.request_session_failed(
        lambda: provider_error_ends_call(sup.machine.state, sup.ai_session, model.session)
    )
    await settle()
    await asyncio.sleep(0.2)
    assert sup.machine.ended and sup.machine.ctx.end_reason == "provider_error"
    assert shutdowns == []


async def test_a_late_recovery_session_is_closed_through_the_bounded_close() -> None:
    ports = Ports()
    sup = _supervisor(ports, close_limit_ms=30)
    start_done = asyncio.Event()
    hang = asyncio.Event()

    async def slow_start() -> Any:
        await start_done.wait()
        ports.log.append("start")
        return LogSession(ports.log, hang=hang)  # the late session's close does not finish

    ports.start_ai_session = slow_start  # type: ignore[method-assign]
    await reach(sup, ports, "ai_recovery", Model(LogSession(ports.log)))
    await settle()  # the floor is verified: the recovery session is being started
    from receptionist.call_wiring import CallEndTrigger

    CallEndTrigger(
        supervisor=lambda: sup,
        shutdown=lambda _reason: None,
        tasks=set(),
        audit=lambda _name: None,
        backstop_ms=5_000,
    ).request(cc.EVENT_SPEND_STOP)
    await settle()
    assert sup.machine.ended
    start_done.set()  # the start finishes after the call ended: it is discarded
    await asyncio.sleep(0.2)
    assert "ai.close_timeout" in ports.audits  # closed through the bounded close, as any close
    assert "recovery.late_session_closed" in ports.audits
    hang.set()


def test_a_timed_out_session_is_marked_in_the_ledger_and_charged_once() -> None:
    from receptionist.call_wiring import close_timed_out

    charged: list[object] = []
    marked: list[object] = []

    class Guard:
        def charge_unfinished(self, session: object) -> None:
            charged.append(session)

    class Ledger:
        def expect(self, token: object) -> None:
            marked.append(token)

    session = SimpleNamespace(session="agent-session")
    close_timed_out(session, Guard(), Ledger())
    assert marked == [session] and charged == ["agent-session"]
    close_timed_out(session, None, Ledger())  # no guard (no spend guard): still marked
    assert marked == [session, session]


async def test_a_stop_in_escalation_requested_and_in_returned_to_ai_ends_each_once() -> None:
    for state in ("escalation_requested", "returned_to_ai"):
        ports = Ports()
        sup = _supervisor(ports)
        model = Model(LogSession(ports.log))
        await reach(sup, ports, state, model)
        from receptionist.call_wiring import CallEndTrigger

        CallEndTrigger(
            supervisor=_holding(sup),
            shutdown=lambda _reason: None,
            tasks=set(),
            audit=lambda _name: None,
            backstop_ms=5_000,
        ).request(cc.EVENT_SPEND_STOP)
        await settle()
        assert sup.machine.ended and sup.machine.ctx.end_reason == "max_duration", state
        assert [e for e in ports.effects if e == "frappe.end_session"] == ["frappe.end_session"]
        ports.now += SECOND


async def test_a_failed_silencing_ends_the_recovery_as_recovery_failed() -> None:
    ports = Ports()
    sup = _supervisor(ports, close_limit_ms=30)
    hang = asyncio.Event()
    model = Model(LogSession(ports.log, hang=hang, silence_error=True))
    await reach(sup, ports, "staff_admitting", model)
    await settle()
    ports.now = 22 * SECOND
    await sup.submit(Event(cc.EVENT_ADMISSION_COMPLETED, ports.now))  # the close hangs, unsilenced
    assert "ai.silence_failed" in ports.audits
    ports.now = 30 * SECOND
    await sup.staff_left(STAFF, "s1", "CLIENT_INITIATED")
    await settle()
    for _ in range(6):  # the recovery start is refused; each retry waits its own start timer
        if sup.machine.ended:
            break
        ports.now += 10 * SECOND
        await sup.submit(None)
        await settle()
    assert sup.machine.ended
    assert sup.machine.ctx.end_reason == "recovery_failed"
    assert "start" not in ports.log  # no second AI session was started
    hang.set()
