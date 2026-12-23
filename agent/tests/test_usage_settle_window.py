"""S1-4c F1, review round 3, B5: a session whose close is still open when its silence window ends
is expected by the usage ledger at once, and is charged on the guard (at the worst case, once)
before the guard closes and the call settles. Real supervisor, ModelSession, ledger and guard; the
settle is the worker's own order (emit, then settle) on each of the three paths."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from types import SimpleNamespace
from typing import Any

import pytest
from livekit.agents.metrics import AgentSessionUsage

from receptionist import call_contract as cc
from receptionist.call_state import CallStateSettings
from receptionist.call_wiring import close_wiring
from receptionist.model_session import ModelSession
from receptionist.spend import CallSpendGuard
from receptionist.supervisor import CallSupervisor
from receptionist.usage import CallUsage, CallUsageLedger, UsageAggregate
from tests.test_s14c_f1_endings import LogSession, Model, Ports, reach
from tests.test_spend_guard import Timers, spend_settings
from tests.test_supervisor import CALL_KEY, GUEST
from tests.test_usage_aggregate import VOICE, _llm

SILENCE_MS = 150
LIMIT_MS = 400


class _Switch:
    def set_audio_enabled(self, enabled: bool) -> None:
        return None


class _Agent:
    """A realtime AgentSession whose close finishes when ``release`` is set (never, if None)."""

    def __init__(self, release: asyncio.Event | None, usage: AgentSessionUsage) -> None:
        self.input = _Switch()
        self.output = _Switch()
        self.usage = usage
        self._release = release

    async def interrupt(self, *, force: bool = False) -> None:
        return None

    async def aclose(self) -> None:
        if self._release is not None:
            await self._release.wait()


class _Binder:
    def __init__(self) -> None:
        self.settled: list[UsageAggregate] = []

    async def settle(self, reservation_id: str, aggregate: UsageAggregate) -> None:
        self.settled.append(aggregate)


class _NoTrigger:
    def request(self, name: str, when: Any = None) -> None:
        return None

    def request_session_failed(self, lost_when: Any) -> None:
        return None


class _Call:
    """One call: the guard, the ledger and the supervisor, wired as the worker wires them."""

    def __init__(self, release: asyncio.Event | None, state: str = "ai_active") -> None:
        self.ports = Ports()
        self.guard = CallSpendGuard(
            spend_settings(), "room-1", end_call=lambda _reason: None,
            clock=lambda: 0.0, schedule=Timers(),
        )  # fmt: skip
        self.ledger = CallUsageLedger(
            CallUsage(VOICE, clock=lambda: 0.0, room="room-1", guard=self.guard)
        )
        self.binder: Any = _Binder()
        self.ref = SimpleNamespace(machine=None, ai_session=None)
        wiring = close_wiring(
            supervisor_ref=self.ref,
            closing=lambda _event: None,
            silence_stop=lambda: None,
            voice_error=lambda _event: False,
            trigger=_NoTrigger(),
            audit=lambda _name: None,
            guard=self.guard,
            ledger=self.ledger,
        )
        self.sup = CallSupervisor(
            self.ports,
            call_key=CALL_KEY,
            guest_identity=GUEST,
            settings=CallStateSettings.from_mapping({}),
            close_limit_ms=LIMIT_MS,
            silence_after_ms=SILENCE_MS,
            on_close_timeout=wiring.on_close_timeout,
            on_close_open=wiring.on_close_open,
        )
        self.ref.machine = self.sup.machine
        self.state = state
        # No release means a close that never finishes (the Event is never set).
        self.release = release if release is not None else asyncio.Event()
        self.ai = ModelSession(
            _Agent(self.release, _llm(100_000, 0)),  # type: ignore[arg-type]
            self.ledger.add,
        )
        self._route_settle()

    def _route_settle(self) -> None:
        # The ledger.settle effect is the worker's handler: emit (the final line, and the guard
        # closes), then settle. The other effects of the rows are recorded by the fake ports.
        ports = self.ports
        recorded = ports.effect

        async def effect(name: str) -> None:
            if name == "ledger.settle":
                self.ledger.emit()
                await self.ledger.settle(self.binder, "res-1")
            await recorded(name)

        ports.effect = effect  # type: ignore[method-assign]

    async def start(self, state: str) -> None:
        await reach(self.sup, self.ports, state, Model(LogSession(self.ports.log)))
        self.ref.ai_session = self.ai
        self.sup.attach_ai_session(self.ai)

    @property
    def charged(self) -> float:
        return self.guard._cum  # the guard's running total; a charge adds one reserve


async def _until(predicate: Any, timeout: float = 2.0) -> None:
    """Poll until ``predicate`` holds (the settle runs in the call's finalization task)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("the call did not settle in time")
        await asyncio.sleep(0.01)


def _settled(call: _Call) -> UsageAggregate:
    (aggregate,) = call.binder.settled  # settled exactly once
    assert isinstance(aggregate, UsageAggregate)
    return aggregate


@pytest.fixture
def reserve() -> float:
    return CallSpendGuard(spend_settings(), "room-1", end_call=lambda _r: None,
                          clock=lambda: 0.0, schedule=Timers()).reserve_usd  # fmt: skip


async def test_a_spend_stop_settling_between_the_windows_is_unmeasured_and_charged_once(
    reserve: float, caplog: pytest.LogCaptureFixture
) -> None:
    call = _Call(release=None)  # the session never closes
    await call.start("ai_active")
    caplog.set_level(logging.INFO, logger="receptionist.usage")
    await call.sup.submit(call.sup.event(cc.EVENT_SPEND_STOP))
    await _until(lambda: bool(call.binder.settled))
    await asyncio.sleep(0.05)
    assert SILENCE_MS / 1000 < 0.4  # the settle is between the two windows
    aggregate = _settled(call)
    assert aggregate.fields == {}  # not measured: the reservation settles at its full value
    assert call.charged == pytest.approx(reserve)  # charged on the guard, before it closed
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("call usage:")]
    assert len(lines) == 1 and "unavailable=1" in lines[0] and "room=room-1" in lines[0]
    await asyncio.sleep(LIMIT_MS / 1000)  # the 8 s limit passes after the settlement
    assert call.charged == pytest.approx(reserve)  # no second charge
    assert len(call.binder.settled) == 1


async def test_a_hung_t41_close_then_the_guest_hanging_up_settles_unmeasured_and_charged_once(
    reserve: float,
) -> None:
    call = _Call(release=None)
    await call.start("staff_admitting")
    await call.sup.submit(call.sup.event(cc.EVENT_ADMISSION_COMPLETED))  # T41 closes the AI
    await asyncio.sleep(0.02)  # the close is still open between the two windows
    await call.sup.submit(
        call.sup.event(cc.EVENT_GUEST_DISCONNECTED, sid="g1", reason=cc.REASON_CLIENT_INITIATED)
    )
    await _until(lambda: bool(call.binder.settled))
    await asyncio.sleep(0.05)
    aggregate = _settled(call)
    assert aggregate.fields == {}
    assert call.charged == pytest.approx(reserve)
    await asyncio.sleep(LIMIT_MS / 1000)
    assert call.charged == pytest.approx(reserve)


async def test_a_shutdown_settling_between_the_windows_is_unmeasured_and_charged_once(
    reserve: float,
) -> None:
    call = _Call(release=None)
    await call.start("ai_active")
    await call.sup.aclose()  # the close waits its silence window, then the call goes on
    call.ledger.emit()  # the worker's shutdown order: the final line, then the settle
    await call.ledger.settle(call.binder, "res-1")
    aggregate = _settled(call)
    assert aggregate.fields == {}
    assert call.charged == pytest.approx(reserve)
    await asyncio.sleep(LIMIT_MS / 1000)
    assert call.charged == pytest.approx(reserve)


async def test_a_close_finishing_between_the_windows_is_measured_with_no_unfinished_charge() -> (
    None
):
    release = asyncio.Event()
    call = _Call(release=release)
    await call.start("ai_active")
    await call.sup.aclose()  # returns at the silence window; the close is still open
    release.set()  # the close finishes between the windows, before the settlement
    await asyncio.sleep(0.05)
    call.ledger.emit()
    await call.ledger.settle(call.binder, "res-1")
    aggregate = _settled(call)
    assert aggregate.fields["llm_in"] == "100000"  # the snapshot arrived: measured
    assert call.charged == 0  # no unfinished charge at all
    await asyncio.sleep(LIMIT_MS / 1000)
    assert call.charged == 0


async def test_a_cancel_landing_as_the_close_finishes_charges_nothing(reserve: float) -> None:
    # Review round 3, item 4: the close is done when the waiting cancel lands: not a missing one.
    release = asyncio.Event()
    call = _Call(release=release)
    await call.start("ai_active")
    real_aclose_one = call.sup._aclose_one
    waiter: list[asyncio.Task[Any]] = []

    async def finish_then_cancel(session: Any) -> None:
        await real_aclose_one(session)
        waiter[0].cancel()  # the cancel lands just as the close completes

    call.sup._aclose_one = finish_then_cancel  # type: ignore[method-assign]
    release.set()
    task = asyncio.ensure_future(call.sup._close_bounded(call.ai))
    waiter.append(task)
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert call.charged == 0
    assert "ai.close_timeout" not in call.ports.audits


def test_the_unavailable_line_carries_the_room_like_the_normal_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ledger = CallUsageLedger(CallUsage(VOICE, clock=lambda: 0.0, room="room-7"))
    ledger.add(_llm(10, 1), object())
    ledger.expect(object())
    caplog.set_level(logging.INFO, logger="receptionist.usage")
    ledger.emit()
    (line,) = [r.getMessage() for r in caplog.records if "call usage:" in r.getMessage()]
    assert line.startswith("call usage: room=room-7 unavailable=1")
