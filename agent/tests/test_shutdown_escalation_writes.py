"""Item 23: the shutdown sends the unanswered mark and the live-call clear itself, through the
real handlers and the real adapter's effect routing."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from receptionist import call_wiring
from receptionist.call_wiring import CallShutdown, EscalationMap
from receptionist.keepalive import SilenceKeepalive
from receptionist.room_adapter import LiveKitSupervisorPorts
from tests.test_call_live import until
from tests.test_s14c_pr_b_round1 import MARK, OFF, TICKET, Router, handlers
from tests.test_supervisor import CALL_KEY


class _Writes:
    """The shutdown's other collaborators: each step is only recorded."""

    def __init__(self, order: list[str]) -> None:
        self._order = order
        self.machine = SimpleNamespace(ctx=SimpleNamespace(end_reason=None))

    def __getattr__(self, name: str) -> Any:
        async def step(*_args: Any, **_kwargs: Any) -> None:
            self._order.append(name)

        return step


def _shutdown(trusted: Router, escalations: EscalationMap) -> CallShutdown:
    other = _Writes(trusted.order)
    effects = handlers(
        trusted=trusted, supervisor=SimpleNamespace(), escalations=escalations, audits=[]
    )
    ports = LiveKitSupervisorPorts(
        SimpleNamespace(room=SimpleNamespace(delete_room=AsyncMock())),  # type: ignore[arg-type]
        CALL_KEY,
        SimpleNamespace(),  # type: ignore[arg-type]
        start_session=AsyncMock(),
        effects=effects,
    )
    return CallShutdown(
        supervisor=other,
        usage_ledger=SimpleNamespace(emit=lambda: None, settle=other.settle),
        binder=None,
        binding=SimpleNamespace(reservation_id="res"),  # type: ignore[arg-type]
        lifecycle=other,  # type: ignore[arg-type]
        runtime=SimpleNamespace(close=other.end_session),
        trusted=other,
        frappe=other,
        handoff=lambda: None,
        endpoint=lambda: None,
        silence=SilenceKeepalive(),
        transcript=other,
        call_log=other,
        ports=ports,
        escalations=escalations,
    )


def _escalated(*, sent: bool = True) -> EscalationMap:
    escalations = EscalationMap()
    escalations.record(TICKET, 1).sent = sent
    return escalations


def _keys(trusted: Router) -> list[str | None]:
    return [key for _, _, key in trusted.calls]


async def test_an_open_escalation_is_marked_and_cleared_before_end_session() -> None:
    trusted = Router()
    await _shutdown(trusted, _escalated())()
    assert _keys(trusted) == [f"unanswered-{CALL_KEY}-1", OFF]
    assert trusted.order.index(trusted.calls[-1][0]) < trusted.order.index("end_session")


async def test_nothing_is_sent_without_an_escalation() -> None:
    trusted = Router()
    await _shutdown(trusted, EscalationMap())()
    assert trusted.calls == []


async def test_nothing_is_sent_that_the_finalizer_confirmed() -> None:
    escalations = _escalated()
    entry = escalations.entries()[0]
    entry.marked = entry.live_off = True
    trusted = Router()
    await _shutdown(trusted, escalations)()
    assert trusted.calls == []


async def test_a_mark_that_never_answers_does_not_hold_back_the_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(call_wiring, "SHUTDOWN_WRITE_LIMIT_S", 0.1)
    trusted = Router(hold=asyncio.Event(), hold_for=lambda method, _: method == MARK)
    await _shutdown(trusted, _escalated())()
    assert OFF in _keys(trusted) and "end_session" in trusted.order


class _Failing(Router):
    """Every send of ``method`` raises: the transport is down for it."""

    def __init__(self, method: str) -> None:
        super().__init__()
        self._failing = method
        self.limits: list[int | None] = []

    async def call(self, method: str, params: Any = None, **kwargs: Any) -> Any:
        self.limits.append(kwargs.get("max_attempts"))
        answer = await super().call(method, params, **kwargs)
        if method == self._failing:
            raise OSError("synthetic")
        return answer


async def test_each_of_the_two_writes_is_tried_once() -> None:
    trusted = _Failing(MARK)
    await _shutdown(trusted, _escalated())()
    assert trusted.limits[:2] == [1, 1]


async def test_the_two_writes_run_at_the_same_time() -> None:
    trusted = Router(hold=asyncio.Event(), hold_for=lambda method, _: method == MARK)
    shutdown = asyncio.ensure_future(_shutdown(trusted, _escalated())())
    await until(lambda: OFF in _keys(trusted))  # sent while the mark is still unanswered
    assert trusted.hold is not None
    trusted.hold.set()
    await shutdown


async def test_a_finalizer_window_does_not_keep_a_retry_going() -> None:
    escalations = _escalated()
    loop = asyncio.get_running_loop()
    escalations.until = loop.time() + 600  # the finalizer's settle, cut off by the shutdown
    await _shutdown(Router(), escalations)()
    assert escalations.until is not None and escalations.until < loop.time() + 60
