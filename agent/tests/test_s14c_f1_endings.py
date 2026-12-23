"""S1-4c F1: the clean endings. A spend stop (``spend.stop``, the guard's five reasons, end reason
``max_duration``, no goodbye) and a voice provider error with an open AI session (``session.lost``,
end reason ``provider_error``) end the call through the state machine; the job's shutdown is only
the backstop. The close of an AI session has a time limit (P-309).

The real ``CallSupervisor`` and the real ``CallSpendGuard`` run here, with the fake ports of
``test_supervisor`` and a fake clock. The waits for real time (the backstop and the close limit)
use 30 ms and 50 ms limits, so the suite stays fast.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from receptionist import call_contract as cc
from receptionist.call_log import COMPLETED_REASONS
from receptionist.call_state import CallStateSettings, Event, Refused
from receptionist.call_wiring import (
    END_BACKSTOP_MS,
    END_REASONS,
    CallEndTrigger,
    provider_error_ends_call,
)
from receptionist.spend import CallSpendGuard
from receptionist.supervisor import AI_CLOSE_LIMIT_MS, CallSupervisor
from tests.test_s14c_pr_b_fix2_recovery import TICKET, Rig
from tests.test_s14c_pr_b_round1 import committed
from tests.test_spend_guard import spend_settings
from tests.test_supervisor import (
    CALL_KEY,
    GUEST,
    SECOND,
    STAFF,
    FakePorts,
    _connected,
    _staff_joins,
    settle,
)

FIVE_REASONS = ("max-duration", "max-turns", "spend-ceiling", "context-breach", "usage-missing")
# The states of the spend-stop matrix; ai_recovery_pre is a recovery before the transfer (T31).
STOP_STATES = (
    "ai_active",
    "initial_hold",
    "staff_admitting",
    "ai_recovery_pre",
    "transferred",
    "staff_hold",
    "ai_recovery",
)
# The states with an open AI session (the rows C15 cover these).
OPEN_SESSION_STATES = (
    "ai_active",
    "escalation_requested",
    "initial_hold",
    "staff_admitting",
    "ai_recovery_pre",
    "ai_recovery",
    "returned_to_ai",
)
# The states where the transfer closed the AI session: a late error of it never ends the call.
NO_SESSION_STATES = ("transferred", "staff_hold")
RECOVERY = "ai_recovery"


class LogSession:
    """The AgentSession stand-in on the call's log: ``interrupt`` (the guard), ``silence``,
    ``aclose`` (it may hang, for the close limit)."""

    def __init__(
        self,
        log: list[str],
        *,
        hang: asyncio.Event | None = None,
        silence_error: bool = False,
    ) -> None:
        self._log = log
        self._hang = hang
        self._silence_error = silence_error

    def on(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def interrupt(self, *, force: bool = False) -> None:
        del force  # the guard forces the interrupt; the log names the interrupt only
        self._log.append("interrupt")

    def silence(self) -> None:
        self._log.append("silence")
        if self._silence_error:
            raise RuntimeError("no audio switch")

    async def aclose(self) -> None:
        if self._hang is not None:
            await self._hang.wait()
        self._log.append("session.close")


class Model:
    """A started model session as the worker holds it (``ModelSession``): ``session`` is the
    AgentSession, ``closed`` is set when the worker closes it itself."""

    def __init__(self, session: LogSession) -> None:
        self.session = session
        self.closed = False

    def silence(self) -> None:
        self.session.silence()

    async def aclose(self) -> None:
        if self.closed:
            return
        self.closed = True
        await self.session.aclose()


class Ports(FakePorts):
    """The fake ports. ``ai.say`` effects go to ``speak`` (the worker's speaker, which a test wraps
    in the trigger's gate) and what was spoken lands in ``spoken``. One effect can be made to hang
    (the final write of a test)."""

    def __init__(self) -> None:
        super().__init__()
        self.hang_effect: str | None = None
        self.hang = asyncio.Event()
        self.spoken: list[str] = []
        self.speak: Callable[[str], Awaitable[None]] = self._record

    async def _record(self, name: str) -> None:
        self.spoken.append(name)

    async def effect(self, name: str) -> None:
        if name.startswith("ai.say"):
            await self.speak(name)
            return
        if name == self.hang_effect:
            await self.hang.wait()
        await super().effect(name)


def _supervisor(ports: Ports, **kw: Any) -> CallSupervisor:
    limit = kw.pop("close_limit_ms", AI_CLOSE_LIMIT_MS)
    return CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping({}),
        close_limit_ms=limit,
        **kw,
    )


async def reach(sup: CallSupervisor, ports: Ports, state: str, model: Model) -> None:
    """Drive the call to ``state`` with the inputs the contract vectors use. A transient state is
    left with its floor check pending, so the state stays the one asked for."""
    sup.attach_ai_session(model)
    await _connected(sup, ports)
    if state == "ai_active":
        return
    ports.now = 10 * SECOND
    await sup.escalate(live=True, recipients=2)
    if state == "escalation_requested":
        return
    ports.now = 13 * SECOND
    await sup.submit(Event(cc.EVENT_AI_LINE_DONE, 13 * SECOND))
    if state == "initial_hold":
        return
    if state == "ai_recovery_pre":
        ports.now = 130 * SECOND  # the initial hold maximum: T31 releases the held session
        await sup.submit(None)
        assert sup.machine.state == RECOVERY
        return
    ports.now = 20 * SECOND
    await _staff_joins(sup)  # T32: staff admitting; the floor check is pending
    if state == "staff_admitting":
        return
    await settle()  # the AI is verified silent: the floor is staff's
    ports.now = 22 * SECOND
    await sup.submit(Event(cc.EVENT_ADMISSION_COMPLETED, 22 * SECOND))  # T41: transferred
    assert sup.machine.state == cc.STATE_TRANSFERRED
    if state == "transferred":
        return
    if state == "staff_hold":
        ports.now = 60 * SECOND
        await sup.capability(cc.EVENT_CAP_HOLD, epoch=sup.machine.ctx.epoch)  # T50
        assert sup.machine.state == "staff_hold"
        return
    if state == RECOVERY:
        ports.now = 30 * SECOND
        await sup.staff_left(STAFF, "s1", "CLIENT_INITIATED")  # T54: staff left
        assert sup.machine.state == RECOVERY
        return
    if state == "returned_to_ai":
        ports.now = 30 * SECOND
        await sup.capability(cc.EVENT_CAP_RETURN_TO_AI, epoch=sup.machine.ctx.epoch)  # T52
        assert sup.machine.state == "returned_to_ai"
        return
    raise AssertionError(state)


def _trigger(sup: Any, shutdowns: list[str], audits: list[str]) -> CallEndTrigger:
    return CallEndTrigger(
        supervisor=lambda: sup,
        shutdown=shutdowns.append,
        tasks=set(),
        audit=audits.append,
    )


def _guard(trigger: CallEndTrigger) -> CallSpendGuard:
    """The worker's guard: its end call is the spend.stop request of the trigger."""
    return CallSpendGuard(
        spend_settings(),
        "room-1",
        end_call=lambda _reason: trigger.request(cc.EVENT_SPEND_STOP),
        clock=lambda: 0.0,
        schedule=lambda _delay, _fn: None,
    )


def _count(effects: list[str], name: str) -> int:
    return sum(1 for effect in effects if effect == name)


async def _until(predicate: Callable[[], bool], tries: int = 400) -> None:
    for _ in range(tries):
        if predicate():
            return
        await asyncio.sleep(0.002)
    raise AssertionError("condition not reached")


# --- the spend stop: the five guard reasons in each state -----------------------------------


@pytest.mark.parametrize("reason", FIVE_REASONS)
@pytest.mark.parametrize("state", STOP_STATES)
async def test_each_guard_reason_ends_each_state_once_through_the_state_machine(
    state: str, reason: str
) -> None:
    ports = Ports()
    sup = _supervisor(ports)
    model = Model(LogSession(ports.log))
    await reach(sup, ports, state, model)
    shutdowns: list[str] = []
    trigger = _trigger(sup, shutdowns, [])
    ports.speak = trigger.gate_speech(ports._record)
    guard = _guard(trigger)
    guard.attach(model.session)
    before, effects_before, spoken_before = len(ports.log), len(ports.effects), len(ports.spoken)
    guard.stop(reason)  # the guard interrupts the model first, then asks for the end
    assert ports.log[before] == "interrupt"
    await settle()
    new, after = ports.log[before:], ports.effects[effects_before:]
    if "session.close" in new:
        assert new.index("interrupt") < new.index("session.close")
    assert sup.machine.ended and sup.machine.ctx.end_reason == "max_duration"
    assert sup.machine.ctx.end_by == "system"
    assert _count(after, "frappe.end_session") == 1
    assert _count(after, "frappe.call_log_end") == 1
    assert after[-1] == "frappe.end_session"
    assert ports.spoken[spoken_before:] == []  # no goodbye line, no queued line after the stop
    assert shutdowns == []  # the backstop did not run: the state machine ended the call
    assert "call.ended" in ports.audits


async def test_a_spend_stop_while_connecting_ends_like_t03_and_closes_only_a_started_session() -> (
    None
):
    ports = Ports()
    sup = _supervisor(ports)
    shutdowns: list[str] = []
    _trigger(sup, shutdowns, []).request(cc.EVENT_SPEND_STOP)
    await settle()
    assert sup.machine.state == cc.TERMINAL_STATE
    assert sup.machine.ctx.end_reason == "max_duration"
    assert "frappe.end_session_if_started" in ports.effects
    assert "frappe.call_log_end" not in ports.effects
    assert "frappe.store_transcript" not in ports.effects
    assert shutdowns == []


async def test_a_queued_line_and_status_note_are_dropped_once_the_call_is_stopping() -> None:
    ports = Ports()
    sup = _supervisor(ports)
    trigger = _trigger(sup, [], [])
    spoken: list[str] = []
    notes: list[str] = []

    async def speak(name: str) -> None:
        spoken.append(name)

    speech = trigger.gate_speech(speak)
    status = trigger.gate_status(notes.append)
    await speech("ai.say:transition")
    status("a note")
    assert spoken == ["ai.say:transition"] and notes == ["a note"]
    trigger.request(cc.EVENT_SPEND_STOP)
    assert trigger.stopping  # set at once, before the submit runs
    await speech("ai.say:recovery")
    status("a later note")
    assert spoken == ["ai.say:transition"] and notes == ["a note"]
    await settle()
    assert sup.machine.ended


async def test_a_recovery_session_that_finishes_starting_after_the_stop_never_speaks() -> None:
    ports = Ports()
    sup = _supervisor(ports)
    start_done = asyncio.Event()
    starts: list[str] = []
    real_start = ports.start_ai_session

    async def slow_start() -> Any:
        starts.append("start")
        await start_done.wait()
        return await real_start()

    ports.start_ai_session = slow_start  # type: ignore[method-assign]
    model = Model(LogSession(ports.log))
    await reach(sup, ports, RECOVERY, model)
    await settle()  # the floor is verified: the recovery session starts and waits
    assert starts == ["start"] and sup.machine.state == RECOVERY
    trigger = _trigger(sup, [], [])
    ports.speak = trigger.gate_speech(ports._record)
    spoken_before = len(ports.spoken)
    trigger.request(cc.EVENT_SPEND_STOP)
    await settle()
    assert sup.machine.ended
    start_done.set()  # the start finishes after the call ended: it is closed, never speaks
    await settle()
    assert "recovery.late_session_closed" in ports.audits
    assert "ai.recovered" not in ports.audits
    assert ports.spoken[spoken_before:] == []


# --- the provider error: every state with an open AI session --------------------------------


@pytest.mark.parametrize("state", OPEN_SESSION_STATES)
async def test_a_provider_error_ends_the_call_in_every_state_with_an_open_session(
    state: str,
) -> None:
    ports = Ports()
    sup = _supervisor(ports)
    model = Model(LogSession(ports.log))
    await reach(sup, ports, state, model)
    # The open session of the state: a fresh one (a transfer closed the first one).
    open_model = Model(LogSession(ports.log))
    sup.attach_ai_session(open_model)
    assert provider_error_ends_call(sup.machine.state, open_model, open_model.session)
    trigger = _trigger(sup, [], [])
    ports.speak = trigger.gate_speech(ports._record)
    before, effects_before, spoken_before = len(ports.log), len(ports.effects), len(ports.spoken)
    trigger.request(cc.EVENT_SESSION_LOST)
    await settle()
    after = ports.effects[effects_before:]
    assert sup.machine.ended
    assert sup.machine.ctx.end_reason == "provider_error"
    assert sup.machine.ctx.notice == "provider_error"
    # The open session is closed by the end, and nothing else closes it: the only entry after the
    # forced interrupt of the stop (which precedes the close, polish 3) is the one close. In a
    # recovery state the recovery start (revoke, then start) opens a second session, which the end
    # closes too: that session is the one this check cannot otherwise account for.
    expected = ["session.close"]
    if state in cc.RECOVERY_STATES:
        expected = ["revoke", "start", "session.close", "session.close"]
    assert [e for e in ports.log[before:] if e != "interrupt"] == expected
    assert _count(after, "frappe.end_session") == 1
    assert _count(after, "frappe.call_log_end") == 1
    assert after[-1] == "frappe.end_session"
    assert ports.spoken[spoken_before:] == []


@pytest.mark.parametrize("state", NO_SESSION_STATES)
async def test_a_late_close_or_error_of_the_old_session_never_ends_the_staff_call(
    state: str,
) -> None:
    ports = Ports()
    sup = _supervisor(ports)
    model = Model(LogSession(ports.log))
    await reach(sup, ports, state, model)
    # The transfer closed the AI session (T41): no session is current, and the old one is closed.
    assert sup.ai_session is None and model.closed
    assert not provider_error_ends_call(sup.machine.state, None, model.session)
    assert not provider_error_ends_call(sup.machine.state, model, model.session)
    result = await sup.submit(Event(cc.EVENT_SESSION_LOST, ports.now))
    assert not isinstance(result, Refused) and result is not None
    assert result.row_id == "Z01" and result.audit == ("event.ignored",)  # no row: ignored
    assert sup.machine.state == state and not sup.machine.ended
    assert "call.ended" not in ports.audits


async def test_a_provider_error_in_connecting_is_not_a_provider_end() -> None:
    ports = Ports()
    sup = _supervisor(ports)
    model = Model(LogSession(ports.log))
    sup.attach_ai_session(model)
    assert not provider_error_ends_call(sup.machine.state, model, model.session)
    assert sup.machine.state == cc.STATE_CONNECTING


async def test_an_error_of_a_session_the_worker_closed_or_an_old_session_is_ignored() -> None:
    ports = Ports()
    sup = _supervisor(ports)
    model = Model(LogSession(ports.log))
    await reach(sup, ports, "ai_active", model)
    # Our own close: the worker marked the session closed before its close event ran.
    model.closed = True
    assert not provider_error_ends_call(sup.machine.state, model, model.session)
    # An old session's error while another session is the current one: ignored.
    model.closed = False
    other = Model(LogSession(ports.log))
    assert not provider_error_ends_call(sup.machine.state, other, model.session)


async def test_two_provider_errors_are_one_end() -> None:
    ports = Ports()
    sup = _supervisor(ports)
    model = Model(LogSession(ports.log))
    await reach(sup, ports, "ai_active", model)
    trigger = _trigger(sup, [], [])
    trigger.request(cc.EVENT_SESSION_LOST)
    trigger.request(cc.EVENT_SESSION_LOST)
    await settle()
    assert _count(ports.effects, "frappe.call_log_end") == 1
    assert _count(ports.effects, "frappe.end_session") == 1
    assert sup.machine.ctx.end_reason == "provider_error"
    assert "late_event.ignored" in ports.audits


@pytest.mark.parametrize(
    ("order", "expected"),
    [
        # Both inputs are in flight: the hang-up reaches the serial queue first (the trigger's
        # submit is a task that has not started yet).
        ("both_in_flight", "guest_hangup"),
        ("stop_processed_first", "max_duration"),
        ("hangup_processed_first", "guest_hangup"),
    ],
)
async def test_a_stop_and_a_hang_up_at_the_same_moment_are_one_end(
    order: str, expected: str
) -> None:
    ports = Ports()
    sup = _supervisor(ports)
    model = Model(LogSession(ports.log))
    await reach(sup, ports, "ai_active", model)
    trigger = _trigger(sup, [], [])
    if order == "both_in_flight":
        trigger.request(cc.EVENT_SPEND_STOP)
        await sup.guest_left("g1", "CLIENT_INITIATED")
    elif order == "stop_processed_first":
        trigger.request(cc.EVENT_SPEND_STOP)
        await settle()
        await sup.guest_left("g1", "CLIENT_INITIATED")
    else:
        await sup.guest_left("g1", "CLIENT_INITIATED")
        trigger.request(cc.EVENT_SPEND_STOP)
    await settle()
    assert sup.machine.ctx.end_reason == expected
    assert _count(ports.effects, "frappe.call_log_end") == 1
    assert _count(ports.effects, "frappe.end_session") == 1
    assert "late_event.ignored" in ports.audits


# --- the backstop -----------------------------------------------------------------------------


class _Machine:
    def __init__(self) -> None:
        self.ended = False


class _FakeSupervisor:
    """A supervisor whose submit does what a test says: raise, block, refuse or end."""

    def __init__(self, behaviour: Callable[[_FakeSupervisor], Any]) -> None:
        self.machine = _Machine()
        self._behaviour = behaviour

    def event(self, name: str) -> str:
        return name

    async def submit(self, event: str, when: Callable[[], bool] | None = None) -> None:
        del when  # the fake applies every input
        await self._behaviour(self)


async def _raises(sup: _FakeSupervisor) -> None:
    raise RuntimeError("synthetic submit failure")


async def _blocks(sup: _FakeSupervisor) -> None:
    await asyncio.Event().wait()


async def _refuses(sup: _FakeSupervisor) -> None:
    return None


async def _ends_in_time(sup: _FakeSupervisor) -> None:
    await asyncio.sleep(0.01)
    sup.machine.ended = True


async def _ends_then_raises(sup: _FakeSupervisor) -> None:
    sup.machine.ended = True
    raise RuntimeError("synthetic failure after the end")


def _fake_trigger(sup: _FakeSupervisor, shutdowns: list[str], window_ms: int) -> CallEndTrigger:
    return CallEndTrigger(
        supervisor=lambda: sup,
        shutdown=shutdowns.append,
        tasks=set(),
        audit=lambda _name: None,
        backstop_ms=window_ms,
    )


def test_the_backstop_window_is_ten_seconds() -> None:
    assert END_BACKSTOP_MS == 10_000


async def test_a_submit_that_raises_shuts_the_job_down_when_the_call_has_not_ended() -> None:
    shutdowns: list[str] = []
    audits: list[str] = []
    sup = _FakeSupervisor(_raises)
    trigger = CallEndTrigger(
        supervisor=lambda: sup,
        shutdown=shutdowns.append,
        tasks=set(),
        audit=audits.append,
        backstop_ms=5_000,
    )
    trigger.request(cc.EVENT_SPEND_STOP)
    await _until(lambda: bool(shutdowns))
    assert len(shutdowns) == 1
    assert "end.submit_failed" in audits and "end.backstop" in audits


async def test_a_submit_that_never_returns_shuts_the_job_down_after_the_window() -> None:
    shutdowns: list[str] = []
    sup = _FakeSupervisor(_blocks)
    _fake_trigger(sup, shutdowns, 50).request(cc.EVENT_SESSION_LOST)
    await asyncio.sleep(0.01)
    assert shutdowns == []  # inside the window the backstop waits
    await _until(lambda: bool(shutdowns))
    assert len(shutdowns) == 1


async def test_a_submit_that_is_refused_is_backstopped_after_the_window() -> None:
    shutdowns: list[str] = []
    sup = _FakeSupervisor(_refuses)
    _fake_trigger(sup, shutdowns, 50).request(cc.EVENT_SPEND_STOP)
    await _until(lambda: bool(shutdowns))
    assert len(shutdowns) == 1


async def test_a_call_that_ends_in_time_is_never_shut_down_by_the_backstop() -> None:
    shutdowns: list[str] = []
    sup = _FakeSupervisor(_ends_in_time)
    _fake_trigger(sup, shutdowns, 200).request(cc.EVENT_SPEND_STOP)
    await asyncio.sleep(0.3)
    assert sup.machine.ended and shutdowns == []


async def test_an_error_after_the_end_is_never_a_shutdown() -> None:
    shutdowns: list[str] = []
    sup = _FakeSupervisor(_ends_then_raises)
    _fake_trigger(sup, shutdowns, 50).request(cc.EVENT_SPEND_STOP)
    await asyncio.sleep(0.1)
    assert shutdowns == []


async def test_a_finalization_that_runs_past_the_window_is_never_cut_off() -> None:
    ports = Ports()
    ports.hang_effect = "frappe.end_session"  # the final write does not return
    sup = _supervisor(ports)
    await reach(sup, ports, "ai_active", Model(LogSession(ports.log)))
    shutdowns: list[str] = []
    trigger = CallEndTrigger(
        supervisor=lambda: sup,
        shutdown=shutdowns.append,
        tasks=set(),
        audit=lambda _name: None,
        backstop_ms=50,
    )
    trigger.request(cc.EVENT_SPEND_STOP)
    await asyncio.sleep(0.2)
    assert sup.machine.ended and shutdowns == []
    ports.hang.set()


# --- the reset in flight (P-306) -------------------------------------------------------------

RESET = "handoff.reset_after_recovery"
RESET_HEAD = "frappe.reset_after_recovery"


@pytest.mark.parametrize(
    "event", [cc.EVENT_SPEND_STOP, cc.EVENT_SESSION_LOST], ids=["spend_stop", "provider_error"]
)
async def test_a_reset_in_flight_commits_before_end_session_for_both_new_endings(
    event: str,
) -> None:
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
    await rig.connect()
    await rig.warm(TICKET, 1)
    await rig.handlers[RESET_HEAD](f"{RESET_HEAD}:unanswered")  # the reset is in flight
    shutdowns: list[str] = []
    trigger = CallEndTrigger(
        supervisor=lambda: rig.sup,
        shutdown=shutdowns.append,
        tasks=set(),
        audit=rig.audits.append,
    )
    trigger.request(event)
    await _until(lambda: "frappe.store_transcript" in rig.ports.effects)
    await settle()
    assert "frappe.end_session" not in rig.ports.effects  # the reset is still in flight
    release.set()  # Frappe answers inside the window
    await _until(lambda: "frappe.end_session" in rig.ports.effects)
    assert rig.order.index(RESET) < rig.order.index("frappe.end_session")
    assert rig.audits.count("reset.unconfirmed") == 0
    assert shutdowns == []


# --- the close limit (P-309) -----------------------------------------------------------------


async def test_a_normal_close_is_inside_the_limit_and_is_never_silenced() -> None:
    ports = Ports()
    charged: list[Any] = []
    sup = _supervisor(ports, on_close_timeout=charged.append)
    model = Model(LogSession(ports.log))
    await reach(sup, ports, "ai_active", model)
    await sup.submit(
        Event(cc.EVENT_GUEST_DISCONNECTED, ports.now, sid="g1", reason=cc.REASON_CLIENT_INITIATED)
    )
    await settle()
    assert sup.machine.ended
    assert "session.close" in ports.log
    assert "silence" not in ports.log and "ai.close_timeout" not in ports.audits
    assert charged == []


async def test_a_close_past_the_limit_is_silenced_before_the_machine_goes_on() -> None:
    ports = Ports()
    hang = asyncio.Event()
    charged: list[Any] = []
    sup = _supervisor(ports, close_limit_ms=30, on_close_timeout=charged.append)
    model = Model(LogSession(ports.log, hang=hang))
    await reach(sup, ports, "ai_active", model)
    await sup.submit(
        Event(cc.EVENT_GUEST_DISCONNECTED, ports.now, sid="g1", reason=cc.REASON_CLIENT_INITIATED)
    )
    # The machine went on past the close: the session is silent, and the end's writes ran.
    assert sup.machine.ended
    assert "silence" in ports.log and "session.close" not in ports.log  # still closing
    await settle()  # the limit (here the silence window itself) is counted by the watcher
    assert "ai.close_timeout" in ports.audits
    assert charged == [model]  # charged by the worker's hook, once
    assert ports.unpublished >= 1  # the audio track is unpublished
    await settle()
    assert "frappe.end_session" in ports.effects
    hang.set()  # the close goes on in its tracked task and finishes
    await _until(lambda: "session.close" in ports.log)
    await settle()
    assert charged == [model]  # the late close is not charged a second time


async def test_a_hanging_close_does_not_block_the_transfer_or_the_guest() -> None:
    ports = Ports()
    hang = asyncio.Event()
    sup = _supervisor(ports, close_limit_ms=30)
    model = Model(LogSession(ports.log, hang=hang))
    await reach(sup, ports, "staff_admitting", model)
    await settle()  # the AI is verified silent: the floor is staff's
    ports.now = 22 * SECOND
    # T41 closes the AI session, which hangs: the input returns once the limit has passed.
    await asyncio.wait_for(sup.submit(Event(cc.EVENT_ADMISSION_COMPLETED, 22 * SECOND)), timeout=2)
    assert sup.machine.state == cc.STATE_TRANSFERRED
    assert "silence" in ports.log and "session.close" not in ports.log
    # The guest hangs up later: the call ends on time while the old session is still closing.
    await asyncio.wait_for(sup.guest_left("g1", "CLIENT_INITIATED"), timeout=2)
    assert sup.machine.ended
    hang.set()
    await _until(lambda: "session.close" in ports.log)


async def test_a_silencing_that_fails_too_starts_no_second_voice() -> None:
    ports = Ports()
    hang = asyncio.Event()
    sup = _supervisor(ports, close_limit_ms=30)
    model = Model(LogSession(ports.log, hang=hang, silence_error=True))
    await reach(sup, ports, "staff_admitting", model)
    await settle()
    ports.now = 22 * SECOND
    await sup.submit(Event(cc.EVENT_ADMISSION_COMPLETED, 22 * SECOND))  # the close hangs
    assert "ai.silence_failed" in ports.audits
    # The staff member leaves: the recovery would open a second AI session. It is refused.
    ports.now = 30 * SECOND
    await sup.staff_left(STAFF, "s1", "CLIENT_INITIATED")
    await settle()
    assert "recovery.refused_unsilenced" in ports.audits
    assert "start" not in ports.log
    hang.set()  # the old session finishes closing
    await _until(lambda: "session.close" in ports.log)
    await settle()


async def test_a_session_is_charged_once_at_the_worst_case_and_a_late_close_adds_nothing() -> None:
    guard = _guard(_trigger(object(), [], []))
    session = LogSession([])
    guard.attach(session)
    guard.charge_unfinished(session)
    once = guard.summary()["cum_usd"]
    assert once == round(guard.reserve_usd, 6) and once > 0
    guard.charge_unfinished(session)  # the same session again: no second charge
    guard.session_closed(session)  # its late close: nothing is charged again
    assert guard.summary()["cum_usd"] == once


# --- the reason lists -------------------------------------------------------------------------


def test_the_worker_end_reasons_cover_every_end_reason_of_the_contract() -> None:
    path = Path(__file__).resolve().parents[1] / "src" / "receptionist" / "call_state.json"
    table = json.loads(path.read_text(encoding="utf-8"))
    reasons = {row["end_reason"] for row in table["transitions"] if row.get("end_reason")}
    assert reasons <= set(END_REASONS)
    assert "provider_error" in END_REASONS


def test_a_stop_is_a_completed_call_and_a_provider_error_a_failed_one() -> None:
    assert "max_duration" in COMPLETED_REASONS
    assert "provider_error" not in COMPLETED_REASONS


def test_the_close_limit_covers_a_stuck_interruption_and_the_transcript_wait() -> None:
    # review round 1: the 5 s limit was reasoned from one SDK value
    assert AI_CLOSE_LIMIT_MS == 8_000
    interruption, transcript_wait = 5_000, 2_000  # speech_handle INTERRUPTION_TIMEOUT, SDK default
    assert interruption + transcript_wait <= AI_CLOSE_LIMIT_MS  # a normal close is inside the limit
    assert AI_CLOSE_LIMIT_MS < END_BACKSTOP_MS  # the limit fires before a spend stop's backstop
