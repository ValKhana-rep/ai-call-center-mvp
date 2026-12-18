"""Timer and grace behaviour of the call state machine, on a fake clock (no asyncio).

Each test drives :class:`receptionist.call_state.CallStateMachine` directly with absolute times.
The production settings apply: re-notify 30 s, initial hold 120 s, staff hold soft 3 min and hard
min(5 min, remaining window), staff grace 15 s, guest grace 20 s, at most two escalations, and a
15-minute maximum call with a 60 s recovery reserve.
"""

from __future__ import annotations

from receptionist import call_contract as cc
from receptionist.call_state import CallStateMachine, Event, Refused, load_table

SECOND = 1_000


def _machine() -> CallStateMachine:
    return CallStateMachine(table=load_table())


def _ok(result: object) -> object:
    assert not isinstance(result, Refused), result
    return result


def _connected(machine: CallStateMachine, at: int = 0) -> None:
    _ok(machine.step(Event(cc.EVENT_CALL_CONNECTED, at, sid="g1")))


def _escalate(machine: CallStateMachine, at: int, recipients: int = 2) -> None:
    _ok(machine.step(Event(cc.EVENT_AI_ESCALATE, at, live=True, recipients=recipients)))


def _to_transferred(machine: CallStateMachine) -> None:
    _connected(machine, 0)
    _escalate(machine, 10 * SECOND)
    _ok(machine.step(Event(cc.EVENT_AI_LINE_DONE, 13 * SECOND)))
    _ok(machine.step(Event(cc.EVENT_STAFF_CLAIMED, 20 * SECOND, sid="s1", identity="staff-1")))
    _ok(machine.step(Event(cc.EVENT_FLOOR_VERIFIED, 20 * SECOND + 500, party="ai")))
    _ok(machine.step(Event(cc.EVENT_ADMISSION_COMPLETED, 22 * SECOND)))
    assert machine.state == cc.STATES[5]


def test_the_invite_is_renotified_once_at_thirty_seconds_and_not_again() -> None:
    machine = _machine()
    _connected(machine)
    _escalate(machine, 10 * SECOND)
    _ok(machine.step(Event(cc.EVENT_AI_LINE_DONE, 13 * SECOND)))  # the hold has started
    assert machine.ctx.timers[cc.TIMER_INVITE_RENOTIFY] == 40 * SECOND
    transition = _ok(machine.step(Event("timer.invite_renotify", 40 * SECOND)))
    assert transition.row_id == "T30" and machine.ctx.invite_attempt == 2
    assert "frappe.renotify" in transition.effects
    assert cc.TIMER_INVITE_RENOTIFY not in machine.ctx.timers
    assert machine.step(Event("timer.invite_renotify", 40 * SECOND)) == Refused("timer_not_armed")


def test_the_initial_hold_gives_up_at_120_seconds_into_unanswered_recovery() -> None:
    machine = _machine()
    _connected(machine)
    _escalate(machine, 10 * SECOND)
    _ok(machine.step(Event(cc.EVENT_AI_LINE_DONE, 13 * SECOND)))
    assert machine.ctx.timers[cc.TIMER_INITIAL_HOLD_MAX] == 130 * SECOND
    transition = _ok(machine.step(Event("timer.initial_hold_max", 130 * SECOND)))
    assert transition.row_id == "T31"
    assert machine.state == cc.STATES[7]
    assert machine.ctx.recovery_reason == "unanswered"
    assert "worker.refuse_admissions" in transition.effects
    assert cc.TIMER_INVITE_RENOTIFY not in machine.ctx.timers


def test_no_recipients_is_an_immediate_recovery_with_no_timer() -> None:
    machine = _machine()
    _connected(machine)
    transition = _ok(machine.step(Event(cc.EVENT_AI_ESCALATE, 5 * SECOND, live=True, recipients=0)))
    assert transition.row_id == "T11"
    assert machine.state == "ai_active" and machine.ctx.notice == "no_recipients"
    assert cc.TIMER_INITIAL_HOLD_MAX not in machine.ctx.timers


def test_staff_hold_soft_warning_is_armed_at_three_minutes_when_hard_limit_is_later() -> None:
    machine = _machine()
    _to_transferred(machine)
    _ok(machine.step(Event(cc.EVENT_CAP_HOLD, 60 * SECOND, epoch=machine.ctx.epoch)))
    assert machine.ctx.timers[cc.TIMER_STAFF_HOLD_SOFT] == 240 * SECOND
    assert machine.ctx.timers[cc.TIMER_STAFF_HOLD_HARD] == 360 * SECOND


def test_staff_hold_soft_is_not_armed_when_the_remaining_window_ends_first() -> None:
    machine = _machine()
    _to_transferred(machine)
    _ok(machine.step(Event(cc.EVENT_CAP_HOLD, 700 * SECOND, epoch=machine.ctx.epoch)))
    assert cc.TIMER_STAFF_HOLD_SOFT not in machine.ctx.timers
    assert machine.ctx.timers[cc.TIMER_STAFF_HOLD_HARD] == 840 * SECOND


def test_a_hold_requested_after_the_window_is_refused_without_change() -> None:
    machine = _machine()
    _to_transferred(machine)
    before = dict(machine.ctx.timers)
    transition = _ok(machine.step(Event(cc.EVENT_CAP_HOLD, 850 * SECOND, epoch=machine.ctx.epoch)))
    assert transition.row_id == "T51" and machine.state == "transferred"
    assert machine.ctx.timers == before


def test_staff_grace_is_fifteen_seconds_and_a_rejoin_cancels_it() -> None:
    machine = _machine()
    _to_transferred(machine)
    _ok(machine.step(Event(cc.EVENT_STAFF_DISCONNECTED, 50 * SECOND, sid="s1", reason="connection_timeout")))
    assert machine.ctx.timers[cc.TIMER_STAFF_GRACE] == 65 * SECOND
    _ok(machine.step(Event(cc.EVENT_STAFF_RECONNECTED, 55 * SECOND, sid="s2", identity="staff-1")))
    assert cc.TIMER_STAFF_GRACE not in machine.ctx.timers and machine.state == "transferred"


def test_an_unrejoined_staff_grace_moves_the_call_to_recovery() -> None:
    machine = _machine()
    _to_transferred(machine)
    _ok(machine.step(Event(cc.EVENT_STAFF_DISCONNECTED, 50 * SECOND, sid="s1", reason="signal_close")))
    transition = _ok(machine.step(Event("timer.staff_grace", 65 * SECOND)))
    assert transition.row_id == "T57" and machine.state == "ai_recovery"
    assert machine.ctx.recovery_reason == "staff_left"


def test_guest_grace_is_twenty_seconds_and_expires_into_guest_lost() -> None:
    machine = _machine()
    _connected(machine)
    _ok(machine.step(Event(cc.EVENT_GUEST_DISCONNECTED, 5 * SECOND, sid="g1", reason="signal_close")))
    assert machine.ctx.timers[cc.TIMER_GUEST_GRACE] == 25 * SECOND
    transition = _ok(machine.step(Event("timer.guest_grace", 25 * SECOND)))
    assert transition.row_id == "C13" and machine.ctx.end_reason == "guest_lost"


def test_a_guest_client_initiated_leave_ends_the_call_at_once() -> None:
    machine = _machine()
    _connected(machine)
    transition = _ok(
        machine.step(Event(cc.EVENT_GUEST_DISCONNECTED, 5 * SECOND, sid="g1", reason="client_initiated"))
    )
    assert transition.row_id == "C10" and machine.state == cc.TERMINAL_STATE
    assert machine.ctx.end_reason == "guest_hangup" and machine.ctx.end_by == "guest"
    assert cc.TIMER_END_FLUSH in machine.ctx.timers


def test_a_staff_client_initiated_leave_recovers_the_guest_instead_of_ending() -> None:
    machine = _machine()
    _to_transferred(machine)
    transition = _ok(
        machine.step(Event(cc.EVENT_STAFF_DISCONNECTED, 40 * SECOND, sid="s1", reason="client_initiated"))
    )
    assert transition.row_id == "T54" and machine.state == "ai_recovery"


def test_hang_up_ends_the_call_while_return_to_ai_keeps_it_alive() -> None:
    hang = _machine()
    _to_transferred(hang)
    ended = _ok(hang.step(Event(cc.EVENT_CAP_HANG_UP, 30 * SECOND, epoch=hang.ctx.epoch)))
    assert ended.row_id == "T53" and hang.ended
    assert hang.ctx.end_reason == "staff_hangup" and hang.ctx.end_by == "staff"

    back = _machine()
    _to_transferred(back)
    returned = _ok(back.step(Event(cc.EVENT_CAP_RETURN_TO_AI, 30 * SECOND, epoch=back.ctx.epoch)))
    assert returned.row_id == "T52" and back.state == "returned_to_ai"
    assert not back.ended and back.ctx.recovery_reason == "staff_return"


def test_a_third_escalation_is_refused_and_leaves_the_call_with_the_ai() -> None:
    machine = _machine()
    _connected(machine)
    # Escalations with no recipients count against the cap but leave the call with the AI.
    for at in (5, 6):
        _ok(machine.step(Event(cc.EVENT_AI_ESCALATE, at * SECOND, live=True, recipients=0)))
    assert machine.ctx.escalations == 2
    transition = _ok(machine.step(Event(cc.EVENT_AI_ESCALATE, 7 * SECOND, live=True, recipients=2)))
    assert transition.row_id == "T12" and machine.state == "ai_active"
    assert "ai.tool_refuse:escalation_cap" in transition.effects


def test_the_fifteen_minute_maximum_ends_the_call_and_the_end_flush_deletes_the_room() -> None:
    machine = _machine()
    _connected(machine, 1 * SECOND)
    assert machine.ctx.timers[cc.TIMER_MAX_CALL] == 901 * SECOND
    transition = _ok(machine.step(Event("timer.max_call", 901 * SECOND)))
    assert transition.row_id == "C14" and machine.ctx.end_reason == "max_duration"
    flush = _ok(machine.step(Event("timer.end_flush", 903 * SECOND)))
    assert flush.row_id == "E01" and "lk.delete_room" in flush.effects
