"""PR D round 6: nothing runs after the shutdown.

The shutdown lands while a due timer's effect awaits, inside an input's own step. Afterwards there
is no transition, no new task and no lifecycle event; CallShutdown ends and settles the call once.
An effect already under way, and the rest of that one row's effects, may finish. Real supervisor,
state table and CallShutdown.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest import mock

import pytest

from receptionist import call_contract as cc
from receptionist.call_wiring import CallShutdown
from receptionist.supervisor import CallSupervisor
from tests.test_call_action_claim import _gate_effects
from tests.test_call_action_route import _Call, _transferred_call
from tests.test_supervisor import CALL_KEY, GUEST, STAFF, FakePorts, _connected, settle

SECOND = 1_000


class _Watch:
    """What the supervisor does from now on: the tasks it spawns after the shutdown, and the
    transitions (the lifecycle events come from them)."""

    def __init__(self, sup: CallSupervisor) -> None:
        self.spawned: list[str] = []
        self.rows: list[str] = []
        spawn = sup._spawn

        def spy(work: Any) -> asyncio.Task[Any]:
            if sup._closed:
                self.spawned.append(work.__name__)
            return spawn(work)

        sup._spawn = spy  # type: ignore[method-assign]
        sup._on_transition = lambda _event, result: self.rows.append(result.row_id)


def _shutdown(sup: CallSupervisor) -> tuple[CallShutdown, mock.AsyncMock, mock.MagicMock]:
    runtime = mock.AsyncMock()
    usage = mock.MagicMock()
    usage.settle = mock.AsyncMock()
    shutdown = CallShutdown(
        supervisor=sup,
        usage_ledger=usage,
        binder=None,
        binding=mock.Mock(reservation_id="res"),
        lifecycle=mock.AsyncMock(),
        runtime=runtime,
        trusted=mock.AsyncMock(),
        frappe=mock.AsyncMock(),
        handoff=lambda: None,
        endpoint=lambda: None,
        silence=mock.AsyncMock(),
        transcript=mock.AsyncMock(),
        call_log=mock.AsyncMock(),
    )
    return shutdown, runtime, usage


async def _held_with_the_limit_due() -> tuple[_Call, asyncio.Event, asyncio.Event]:
    """A held call whose hold limit AND maximum duration are due, with the staff removal of the
    hold limit (T74) held: a second timer waits behind the running one."""
    call = await _transferred_call(
        staff_hold_soft_ms=4 * SECOND,
        staff_hold_hard_max_ms=6 * SECOND,
        max_call_ms=40 * SECOND,
        recovery_reserve_ms=5 * SECOND,
    )
    assert await call.cap(call.token(epoch=call.epoch())) == (200, None)
    await settle()
    gate, reached = asyncio.Event(), asyncio.Event()
    remove = call.ports.remove_participant

    async def held(identity: str, revoke_token_ts_ms: int) -> None:
        if identity == STAFF:
            reached.set()
            await gate.wait()
        await remove(identity, revoke_token_ts_ms)

    call.ports.remove_participant = held  # type: ignore[method-assign]
    call.ports.now = call.sup.machine.ctx.timers[cc.TIMER_MAX_CALL]
    return call, gate, reached


async def test_a_shutdown_during_a_timer_effect_stops_the_guests_input_and_everything_after() -> (
    None
):
    call, gate, reached = await _held_with_the_limit_due()
    watch = _Watch(call.sup)
    lost = asyncio.ensure_future(call.sup.guest_left("g1", "CONNECTION_TIMEOUT"))
    await asyncio.wait_for(reached.wait(), 2)
    shutdown, runtime, usage = _shutdown(call.sup)
    await asyncio.wait_for(shutdown(), 5)
    state, epoch = call.sup.machine.state, call.epoch()
    written = len(call.ports.metadata)
    gate.set()
    await asyncio.wait_for(lost, 5)
    await settle()
    assert watch.rows == ["T73", "T74"]  # before the shutdown; no max_call (C14), no C11 after
    assert (call.sup.machine.state, call.epoch()) == (state, epoch)
    assert watch.spawned == []  # no floor check, no metadata write
    assert len(call.ports.metadata) == written
    assert call.sup._timer is None and not call.sup._tasks
    assert runtime.close.await_count == 1 and usage.settle.await_count == 1
    assert call.ports.effects.count("frappe.end_session") == 0  # the end is CallShutdown's


async def test_a_shutdown_during_a_timer_effect_answers_the_waiting_press_call_ended() -> None:
    call, gate, reached = await _held_with_the_limit_due()
    watch = _Watch(call.sup)
    token = call.token(action="resume", epoch=call.epoch())
    pressed = asyncio.ensure_future(call.cap(token))
    await asyncio.wait_for(reached.wait(), 2)
    shutdown, runtime, usage = _shutdown(call.sup)
    await asyncio.wait_for(shutdown(), 5)
    gate.set()
    assert await asyncio.wait_for(pressed, 5) == (409, "call_ended")
    await settle()
    assert watch.rows == ["T73", "T74"]
    assert watch.spawned == []
    assert not call.sup._tasks
    assert runtime.close.await_count == 1 and usage.settle.await_count == 1


@pytest.mark.parametrize("release", ["released", "release_fails"])
async def test_a_hold_release_after_the_shutdown_signals_no_recovery(release: str) -> None:
    """T31: the shutdown lands during an earlier effect of the row. The release still runs (the
    rest of the row), but nothing is spawned to follow it."""
    ports = FakePorts()
    sup = CallSupervisor(ports, call_key=CALL_KEY, guest_identity=GUEST)
    await _connected(sup, ports)
    ports.now = 10 * SECOND
    await sup.submit(sup.event(cc.EVENT_AI_ESCALATE, live=True, recipients=2))  # T10
    await sup.submit(sup.event(cc.EVENT_AI_LINE_DONE))  # T21
    gate, reached = asyncio.Event(), asyncio.Event()
    effect = ports.effect

    async def held(name: str) -> None:
        if name == "frappe.reset_after_recovery:unanswered":
            reached.set()
            await gate.wait()
        if name == cc.EFFECT_AI_RELEASE_HOLD and release == "release_fails":
            raise RuntimeError("release failed")
        await effect(name)

    ports.effect = held  # type: ignore[method-assign]
    watch = _Watch(sup)
    ports.now = sup.machine.ctx.timers[cc.TIMER_INITIAL_HOLD_MAX]
    lost = asyncio.ensure_future(sup.guest_left("g1", "CONNECTION_TIMEOUT"))
    await asyncio.wait_for(reached.wait(), 2)
    await sup.aclose()
    gate.set()
    await asyncio.wait_for(lost, 5)
    await settle()
    assert watch.rows[-1] == "T31"
    assert watch.spawned == []
    assert not sup._tasks


async def test_no_keepalive_starts_after_the_shutdown() -> None:
    call = await _transferred_call()
    watch = _Watch(call.sup)
    await call.sup.aclose()
    call.sup.start_keepalive()
    assert watch.spawned == []
    assert not call.sup._tasks


@pytest.mark.parametrize("held_at", ["lk.remove_participant:staff", "ledger.settle"])
async def test_an_end_being_applied_at_the_shutdown_has_published_ended(held_at: str) -> None:
    """The final state is published at the commit, before the row's effects, so a write that has
    finished by a shutdown during those effects stays. The fake writes finish at once: a write
    still in flight at the shutdown is cancelled by aclose (P-340), which this does not cover."""
    call = await _transferred_call()
    gate, reached = asyncio.Event(), asyncio.Event()
    _gate_effects(call.sup, held_at, gate, reached)
    pressed = asyncio.ensure_future(
        call.sup.capability(cc.EVENT_CAP_HANG_UP, epoch=call.epoch())
    )  # T53
    await asyncio.wait_for(reached.wait(), 2)
    shutdown, _runtime, _usage = _shutdown(call.sup)
    await asyncio.wait_for(shutdown(), 5)
    gate.set()
    await asyncio.wait_for(pressed, 5)
    await settle()
    assert call.ports.metadata[-1]["state"] == "ended"


class _SlowClose:
    def __init__(self) -> None:
        self.silenced = False
        self.gate = asyncio.Event()

    def silence(self) -> None:
        self.silenced = True

    async def aclose(self) -> None:
        await self.gate.wait()


async def test_a_session_still_closing_at_the_shutdown_is_silenced_and_counted() -> None:
    """What the shutdown still needs: the close watch it spawns itself counts a close that goes
    past the limit."""
    ports = FakePorts()
    missing: list[Any] = []
    sup = CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        on_close_timeout=missing.append,
        close_limit_ms=60,
        silence_after_ms=20,
    )
    await _connected(sup, ports)
    session = _SlowClose()
    sup.attach_ai_session(session)
    shutdown, _runtime, usage = _shutdown(sup)
    await asyncio.wait_for(shutdown(), 5)
    await asyncio.sleep(0.2)
    assert session.silenced
    assert missing == [session]
    assert usage.settle.await_count == 1
    session.gate.set()
    await settle()
