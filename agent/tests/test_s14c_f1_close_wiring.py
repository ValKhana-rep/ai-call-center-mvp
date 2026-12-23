"""S1-4c F1 (review round 2, P3): the session-close hooks, tested in call_wiring with recording
fakes. The reviewer's mutations (the polish 6 condition, the polish 7 call, the close-timeout
callback) each fail one of these tests."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from receptionist import call_contract as cc
from receptionist.call_wiring import close_wiring


class _Trigger:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def request(self, name: str, when: Any = None) -> None:
        self.calls.append(("request", name, when))

    def request_session_failed(self, lost_when: Any) -> None:
        self.calls.append(("failed", lost_when))


class _Ledger:
    def __init__(self) -> None:
        self.expected: list[object] = []

    def expect(self, token: object) -> None:
        self.expected.append(token)


class _Guard:
    def __init__(self) -> None:
        self.charged: list[object] = []

    def charge_unfinished(self, session: object) -> None:
        self.charged.append(session)


class _Harness:
    """A call with a state, a current AI session (or none), and the hooks under test."""

    def __init__(self, state: str, current_session: object | None) -> None:
        self.state = state
        self.current = (
            None
            if current_session is None
            else SimpleNamespace(session=current_session, closed=False)
        )
        self.supervisor_ref = SimpleNamespace(
            session_closed_early=lambda _session: None,
            machine=SimpleNamespace(state=state),
            ai_session=self.current,
        )
        self.closing: list[object] = []
        self.silenced = 0
        self.audits: list[str] = []
        self.trigger = _Trigger()
        self.guard = _Guard()
        self.ledger = _Ledger()
        self.voice_failed = False

    def wiring(self) -> Any:
        return close_wiring(
            supervisor_ref=self.supervisor_ref,
            closing=self.closing.append,
            silence_stop=lambda: setattr(self, "silenced", self.silenced + 1),
            voice_error=lambda _event: self.voice_failed,
            trigger=self.trigger,
            audit=self.audits.append,
            guard=self.guard,
            ledger=self.ledger,
        )


def test_a_late_close_of_an_old_session_leaves_the_reason_and_the_keeper_alone() -> None:
    newer, older = object(), object()
    harness = _Harness(cc.STATE_AI_ACTIVE, newer)
    harness.wiring().on_close(SimpleNamespace(reason="x"), older)
    assert harness.closing == []  # the close reason of the newer session is not overwritten
    assert harness.silenced == 0  # the silence keeper of the held session keeps running


def test_a_late_error_of_an_old_session_is_ignored_and_does_not_end_the_call() -> None:
    newer, older = object(), object()
    harness = _Harness(cc.STATE_AI_ACTIVE, newer)
    harness.voice_failed = True
    harness.wiring().on_close(SimpleNamespace(reason="x"), older)
    assert harness.trigger.calls == []
    assert harness.audits == ["session.late_error_ignored"]


def test_our_own_close_with_no_current_session_is_recorded_and_silences_the_keeper() -> None:
    harness = _Harness(cc.STATE_AI_ACTIVE, None)
    event = SimpleNamespace(reason="worker")
    harness.wiring().on_close(event, object())
    assert harness.closing == [event]
    assert harness.silenced == 1


def test_the_current_session_closed_by_the_provider_after_connect_is_a_session_lost() -> None:
    current = object()
    harness = _Harness(cc.STATE_AI_ACTIVE, current)
    harness.voice_failed = True
    harness.wiring().on_close(SimpleNamespace(reason="error"), current)
    (call,) = harness.trigger.calls
    assert call[0] == "request"
    assert call[1] == cc.EVENT_SESSION_LOST  # not the session.failed of the connect (polish 7)
    assert call[2]() is True  # the condition holds for the current session


def test_a_provider_error_while_connecting_is_the_session_failed_of_the_connect() -> None:
    current = object()
    harness = _Harness(cc.STATE_CONNECTING, current)
    harness.voice_failed = True
    harness.wiring().on_close(SimpleNamespace(reason="error"), current)
    (call,) = harness.trigger.calls
    assert call[0] == "failed"


def test_a_close_past_the_limit_is_expected_and_charged_once_with_its_agent_session() -> None:
    agent_session = object()
    harness = _Harness(cc.STATE_AI_ACTIVE, object())
    session = SimpleNamespace(session=agent_session)
    harness.wiring().on_close_timeout(session)
    assert harness.ledger.expected == [session]
    assert harness.guard.charged == [agent_session]
