"""S1-10 worker client for the call lifecycle events (receptionist/call_events.py; events.md §3).

Synthetic data only. The transport is a scripted fake; the clock moves only through injected sleep.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from receptionist.call_events import RECORD_METHOD, RETRY_WINDOW, CallEventRecorder
from receptionist.contract import CallOutcome, EnvelopeStatus

START = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


def ok() -> CallOutcome:
    return CallOutcome(method=RECORD_METHOD, status="committed", data={"recorded": True})


def refused(code: str, status: EnvelopeStatus = "rejected", retryable: bool = False) -> CallOutcome:
    return CallOutcome(method=RECORD_METHOD, status=status, code=code, retryable=retryable)


def uncertain() -> CallOutcome:
    return CallOutcome(method=RECORD_METHOD, status="unknown", code=None)


class Script:
    """Answers each send from a queue of outcomes (the last one repeats) and keeps every request."""

    def __init__(self, *answers: CallOutcome | BaseException) -> None:
        self.answers = list(answers)
        self.requests: list[dict[str, Any]] = []

    async def __call__(self, params: Any) -> CallOutcome:
        self.requests.append(dict(params))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer


def recorder(script: Script, clock: FakeClock) -> CallEventRecorder:
    return CallEventRecorder(script, clock=clock, sleep=clock.sleep, retry_delay=2.0)


async def test_sequence_numbers_are_per_call_and_flush_sends_in_order() -> None:
    clock = FakeClock()
    script = Script(ok())
    events = recorder(script, clock)
    requested = {"admission_kind": "protocol", "max_call_s": 600}
    assert events.record("call.requested", requested, at=START) == 1
    assert events.record("call.connected", {}, at=START) == 2
    assert events.record("call.ended", {"reason": "guest_hangup", "by": "guest"}, at=START) == 3
    assert events.pending == 3
    assert await events.flush() == []
    assert [r["seq"] for r in script.requests] == [1, 2, 3]
    names = [r["event"] for r in script.requests]
    assert names == ["call.requested", "call.connected", "call.ended"]
    assert events.pending == 0 and events.lost == []


async def test_a_retry_reuses_the_same_seq_and_timestamp() -> None:
    clock = FakeClock()
    script = Script(uncertain(), refused("internal_error", "failed", retryable=True), ok())
    events = recorder(script, clock)
    events.record("call.connected", {}, at=START)
    assert await events.flush() == []
    assert [r["seq"] for r in script.requests] == [1, 1, 1]
    assert {r["at"] for r in script.requests} == {START.isoformat()}
    assert {r["event"] for r in script.requests} == {"call.connected"}


async def test_a_definitive_refusal_is_not_retried_and_is_logged_by_name() -> None:
    clock = FakeClock()
    script = Script(refused("unknown_event", "rejected", retryable=False), ok())
    events = recorder(script, clock)
    events.record("staff.joined", {"n": 1, "wait_ms": 5, "attempt": 1})
    assert await events.flush() == ["staff.joined"]
    assert len(script.requests) == 1  # no retry for a definitive refusal
    assert events.lost == ["staff.joined"]


async def test_session_expiry_is_terminal_and_no_later_event_is_sent() -> None:
    clock = FakeClock()
    script = Script(refused("session_expired", "rejected", retryable=False), ok())
    events = recorder(script, clock)
    events.record("call.connected", {})
    events.record("hold.started", {"kind": "initial"})
    events.record("call.ended", {"reason": "guest_hangup", "by": "guest"})
    assert await events.flush() == ["call.connected", "hold.started", "call.ended"]
    assert len(script.requests) == 1  # the expired session refuses all later events
    assert events.lost == ["call.connected", "hold.started", "call.ended"]


async def test_an_uncertain_outcome_is_retried_until_the_ten_minute_window_closes() -> None:
    clock = FakeClock()
    script = Script(uncertain())
    events = recorder(script, clock)
    events.record("call.ended", {"reason": "guest_hangup", "by": "guest"})
    assert await events.flush() == ["call.ended"]
    assert clock.now - START >= RETRY_WINDOW
    assert len(script.requests) > 1
    assert {r["seq"] for r in script.requests} == {1}


async def test_a_transport_fault_counts_as_uncertain_and_is_retried() -> None:
    clock = FakeClock()
    script = Script(RuntimeError("connection reset"), ok())
    events = recorder(script, clock)
    events.record("call.connected", {})
    assert await events.flush() == []
    assert [r["seq"] for r in script.requests] == [1, 1]


async def test_the_lost_list_holds_names_only_never_payload_values() -> None:
    clock = FakeClock()
    script = Script(refused("unknown_event", "rejected"))
    events = recorder(script, clock)
    events.record("hold.ended", {"kind": "staff", "how": "resume", "duration_ms": 4321})
    await events.flush()
    assert events.lost == ["hold.ended"]
    assert all(isinstance(name, str) and "4321" not in name for name in events.lost)


async def test_the_retry_window_is_shared_by_every_event_of_the_call() -> None:
    clock = FakeClock()
    script = Script(uncertain())
    events = recorder(script, clock)
    events.record("call.requested", {"admission_kind": "protocol", "max_call_s": 600})
    events.record("call.connected", {})
    events.record("call.ended", {"reason": "guest_hangup", "by": "guest"})
    assert await events.flush() == ["call.requested", "call.connected", "call.ended"]
    assert events.lost == ["call.requested", "call.connected", "call.ended"]
    assert clock.now - START <= RETRY_WINDOW + timedelta(seconds=2.0)
    assert {r["seq"] for r in script.requests} == {1}  # the later events were never sent
