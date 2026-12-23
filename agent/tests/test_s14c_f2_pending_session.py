"""S1-4c F2, Sol finding 1: a started recovery session is PENDING until the machine accepts its
``recovery.ready`` inside the supervisor's lock. Whatever else happens first, it is either adopted
or silenced, closed and counted once. Never two live AI sessions.

The real ``CallSupervisor``, ``RecoveryStarter``, ``ModelSessionFactory``, ``ModelSession`` and
``CallUsageLedger`` run here (the harness of the F1 round 4 tests); only the SDK session is fake.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from receptionist import call_contract as cc
from receptionist.call_state import Refused
from receptionist.caller_channel import AdoptedAgent
from tests.test_s14c_f1_round4 import Call, FakeAgent, Sdk, _until, sdk
from tests.test_supervisor import SECOND, settle

__all__ = ["sdk"]  # the fixture

LATE = "recovery.late_session_closed"


def live(state: Sdk) -> list[FakeAgent]:
    """The started sessions that can still be heard or hear: neither closed nor silenced."""
    return [s for s in state.started if not (s.closed or s.silent)]


async def pending_start(state: Sdk) -> Call:
    """The call is back in ``ai_recovery`` and its recovery start waits inside the SDK."""
    call = Call(state)
    await call.reach("transferred")
    state.start_gate.clear()
    await call.staff_leave()
    await _until(lambda: len(state.started) == 2)
    assert call.sup.machine.state == "ai_recovery"
    return call


def hold_unpublish(call: Call) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold the next unpublish. Returns (entered, release)."""
    entered, release = asyncio.Event(), asyncio.Event()
    real = call.ports.unpublish_ai_audio
    held = {"next": True}

    async def unpublish() -> None:
        if held["next"]:
            held["next"] = False
            entered.set()
            await release.wait()
        await real()

    call.ports.unpublish_ai_audio = unpublish  # type: ignore[method-assign]
    return entered, release


def expire_start(call: Call) -> None:
    call.ports.now += 10 * SECOND + 1  # T66 is due


async def retry_adopted(call: Call, state: Sdk) -> FakeAgent:
    await _until(lambda: call.sup.machine.state == cc.STATE_AI_ACTIVE)
    assert call.sup.ai_session is not None
    adopted = call.sup.ai_session.session  # type: ignore[attr-defined]
    await settle()
    return adopted  # type: ignore[no-any-return]


async def hang_up_and_count(call: Call, sessions: int) -> None:
    """Every started session was closed and counted exactly once: the call settles as measured."""
    await call.hang_up()
    await _until(lambda: bool(call.binder.settled))
    assert call.ledger.model_sessions == sessions
    assert call.aggregate().fields["llm_in"] == str(1000 * sessions)
    assert call.charged == 0


async def test_a_start_returning_while_the_timeout_unpublishes_leaves_one_session(
    sdk: Sdk,
) -> None:
    call = await pending_start(sdk)
    entered, release = hold_unpublish(call)
    expire_start(call)
    timeout = asyncio.ensure_future(call.sup.submit(None))
    await entered.wait()
    sdk.start_gate.set()  # the timed-out start returns while T66 holds the lock
    await settle()
    assert call.sup.ai_session is None
    release.set()
    await timeout
    adopted = await retry_adopted(call, sdk)
    old = sdk.started[1]
    assert adopted is sdk.started[2]
    assert old.closed and old.silent
    assert live(sdk) == [adopted]
    assert call.ports.audits.count(LATE) == 1
    await hang_up_and_count(call, 3)


async def test_a_start_returning_while_the_call_ends_is_closed_and_counted(sdk: Sdk) -> None:
    call = await pending_start(sdk)
    entered, release = hold_unpublish(call)
    end = asyncio.ensure_future(call.sup.guest_left("g1", "CLIENT_INITIATED"))
    await entered.wait()
    sdk.start_gate.set()
    await settle()
    assert call.sup.ai_session is None
    release.set()
    await end
    await _until(lambda: sdk.started[1].closed)
    await settle()
    assert live(sdk) == []
    assert call.sup.ai_session is None
    assert call.ports.audits.count(LATE) == 1
    await _until(lambda: bool(call.binder.settled))
    assert call.ledger.model_sessions == 2


@pytest.mark.parametrize("how", ["timeout", "end"])
async def test_a_ready_queued_behind_a_step_that_closes_the_session_is_late(
    sdk: Sdk, how: str
) -> None:
    call = await pending_start(sdk)
    async with call.sup._lock:
        if how == "timeout":
            expire_start(call)
            step = asyncio.ensure_future(call.sup.submit(None))
        else:
            step = asyncio.ensure_future(call.sup.guest_left("g1", "CLIENT_INITIATED"))
        await settle()
        sdk.start_gate.set()  # its ready queues behind that step
        await settle()
    await step
    old = sdk.started[1]
    await _until(lambda: old.closed)
    assert old.silent
    assert call.ports.audits.count(LATE) == 1
    if how == "timeout":
        adopted = await retry_adopted(call, sdk)
        assert live(sdk) == [adopted]
        await hang_up_and_count(call, 3)
    else:
        await settle()
        assert live(sdk) == []
        await _until(lambda: bool(call.binder.settled))
        assert call.ledger.model_sessions == 2


async def test_an_end_that_claims_a_pending_session_closes_it_before_the_settlement(
    sdk: Sdk,
) -> None:
    """The end's ``ai.session_close`` takes the pending session with it, so its usage is read
    before the ledger settles."""
    call = await pending_start(sdk)
    async with call.sup._lock:
        end = asyncio.ensure_future(call.sup.guest_left("g1", "CLIENT_INITIATED"))
        await settle()
        sdk.start_gate.set()
        await settle()
    await end
    await _until(lambda: bool(call.binder.settled))
    assert call.aggregate().fields.get("llm_in") == "2000"
    assert call.charged == 0


async def test_a_pending_session_is_not_the_calls_ai(sdk: Sdk) -> None:
    call = await pending_start(sdk)
    adopted = AdoptedAgent(lambda: call.sup.ai_session)
    async with call.sup._lock:
        sdk.start_gate.set()
        await settle()
        assert call.sup.ai_session is None  # the route sees no session
        assert adopted.agent() is None
    recovered = await retry_adopted(call, sdk)
    assert recovered is sdk.started[1]
    assert adopted.agent() is not None
    assert LATE not in call.ports.audits
    await hang_up_and_count(call, 2)


async def test_a_shutdown_while_the_session_is_pending_closes_it(sdk: Sdk) -> None:
    call = await pending_start(sdk)
    async with call.sup._lock:
        sdk.start_gate.set()
        await settle()
        stop = asyncio.ensure_future(call.shutdown())
        await settle()
    await stop
    old = sdk.started[1]
    assert old.closed and old.silent
    assert live(sdk) == []
    assert call.sup.ai_session is None
    assert call.ledger.model_sessions == 2
    assert call.aggregate().fields["llm_in"] == "2000"
    assert call.charged == 0


async def test_a_cancel_while_the_session_is_pending_closes_it(sdk: Sdk) -> None:
    call = await pending_start(sdk)
    async with call.sup._lock:
        sdk.start_gate.set()
        await settle()
        (start,) = [
            t
            for t in call.sup._tasks
            if getattr(t.get_coro(), "__name__", "") == "_start_recovery_session"
        ]
        start.cancel()
        await settle()
    old = sdk.started[1]
    await _until(lambda: old.closed)
    assert old.silent
    assert call.sup.ai_session is None
    assert start.cancelled()


async def test_a_submit_that_raises_closes_the_pending_session(sdk: Sdk) -> None:
    call = await pending_start(sdk)
    real = call.sup.machine.step

    def step(event: Any) -> Any:
        if event.name == cc.EVENT_RECOVERY_READY:
            raise RuntimeError("MARKER-step")
        return real(event)

    call.sup.machine.step = step  # type: ignore[method-assign,assignment]
    sdk.start_gate.set()
    old = sdk.started[1]
    await _until(lambda: old.closed)
    assert old.silent and call.sup.ai_session is None


async def test_a_ready_the_machine_refuses_closes_the_session(sdk: Sdk) -> None:
    call = await pending_start(sdk)
    real = call.sup.machine.step

    def step(event: Any) -> Any:
        if event.name == cc.EVENT_RECOVERY_READY:
            return Refused("no_row")
        return real(event)

    call.sup.machine.step = step  # type: ignore[method-assign,assignment]
    sdk.start_gate.set()
    old = sdk.started[1]
    await _until(lambda: old.closed)
    await settle()
    assert old.silent and call.sup.ai_session is None
    assert call.ports.audits.count(LATE) == 1
    assert call.sup.machine.state == "ai_recovery"


async def test_a_ready_refused_for_an_open_silence_check_closes_the_session(sdk: Sdk) -> None:
    call = await pending_start(sdk)
    call.sup.machine.ctx.verify = "staff_post"  # row T63
    sdk.start_gate.set()
    old = sdk.started[1]
    await _until(lambda: old.closed)
    await settle()
    assert old.silent and call.sup.ai_session is None
    assert "recovery.refused_unverified" in call.ports.audits
    assert call.ports.audits.count(LATE) == 1
    assert call.ledger.model_sessions == 2


async def test_a_pending_session_that_the_provider_closed_is_never_adopted(sdk: Sdk) -> None:
    call = await pending_start(sdk)
    call.voice_error = True
    async with call.sup._lock:
        sdk.start_gate.set()
        await settle()
        for handler in sdk.started[1].handlers["close"]:
            handler(SimpleNamespace())  # the provider closed it while it waited
    adopted = await retry_adopted(call, sdk)
    assert adopted is sdk.started[2]
    assert sdk.started[1].closed
    assert live(sdk) == [adopted]
    assert not call.sup.machine.ended


async def test_a_newer_start_silences_the_pending_session_first(sdk: Sdk) -> None:
    """A second start never runs while a pending session can be heard."""
    call = await pending_start(sdk)
    heard: list[list[FakeAgent]] = []
    real = call.ports.start_ai_session

    async def start() -> Any:
        heard.append(live(sdk))
        return await real()

    call.ports.start_ai_session = start  # type: ignore[method-assign]
    async with call.sup._lock:
        expire_start(call)
        step = asyncio.ensure_future(call.sup.submit(None))
        await settle()
        sdk.start_gate.set()
        await settle()
    await step
    await retry_adopted(call, sdk)
    assert heard == [[]]


def as_started(fake: FakeAgent) -> None:
    """The private names F1's clean-up reads, as a started SDK session without RoomIO has them."""
    for name in ("_room_io", "_activity", "_next_activity", "_forward_audio_atask"):
        setattr(fake, name, None)
    fake._started = True  # type: ignore[attr-defined]


def unbindable(call: Call, times: int) -> None:
    """The next ``times`` recovery sessions get no spend guard: binding it raises."""
    left = [times]

    def bind(model: Any) -> None:
        if left[0]:
            left[0] -= 1
            as_started(model.session)
            raise RuntimeError("MARKER-bind")

    call.starter._on_started = bind


async def test_a_session_whose_guard_cannot_be_bound_is_never_adopted(sdk: Sdk) -> None:
    call = await pending_start(sdk)
    unbindable(call, 1)
    sdk.start_gate.set()
    adopted = await retry_adopted(call, sdk)
    old = sdk.started[1]
    assert adopted is sdk.started[2]
    assert old.silent and old.closed
    assert live(sdk) == [adopted]
    assert call.ports.audits.count("recovery.start_failed") == 1
    assert call.ports.audits.count("ai.recovered") == 1
    await call.hang_up()
    await _until(lambda: bool(call.binder.settled))
    assert call.aggregate().fields == {}  # the unbound session's usage is missing
    assert call.charged == pytest.approx(call.reserve)  # once


async def test_a_guard_that_cannot_be_bound_on_the_retry_either_ends_the_recovery(
    sdk: Sdk,
) -> None:
    call = await pending_start(sdk)
    unbindable(call, 2)
    sdk.start_gate.set()
    await _until(lambda: call.sup.machine.ended)
    assert call.sup.machine.ctx.end_reason == "recovery_failed"
    assert len(sdk.started) == 3
    assert all(s.silent and s.closed for s in sdk.started[1:])
    assert "ai.recovered" not in call.ports.audits
    await _until(lambda: bool(call.binder.settled))
    assert call.aggregate().fields == {}
    assert call.charged == pytest.approx(2 * call.reserve)


async def test_a_cancel_while_an_unbound_session_is_cleaned_up_leaves_it_silent_and_closing(
    sdk: Sdk,
) -> None:
    call = await pending_start(sdk)
    unbindable(call, 1)
    old = sdk.started[1]
    old.close_gate.clear()
    sdk.start_gate.set()
    await _until(lambda: old.silent)
    assert call.sup.ai_session is None and not old.closed
    (start,) = [
        t
        for t in call.sup._tasks
        if getattr(t.get_coro(), "__name__", "") == "_start_recovery_session"
    ]
    start.cancel()
    await settle()
    old.close_gate.set()
    await _until(lambda: old.closed)
    assert start.cancelled() and old.silent
    assert call.charged == pytest.approx(call.reserve)
    assert len(sdk.started) == 2 and call.sup.ai_session is None


@pytest.mark.parametrize("how", ["end", "shutdown"])
async def test_a_first_session_attached_after_the_end_is_closed(sdk: Sdk, how: str) -> None:
    """The entrypoint's first start may return after the call ended."""
    call = Call(sdk)
    first = await call.factory.start()
    if how == "end":
        await call.sup.submit(call.sup.event(cc.EVENT_SESSION_FAILED))
        assert call.sup.machine.ended
    else:
        await call.sup.aclose()
    call.sup.attach_ai_session(first)
    fake = sdk.started[0]
    await _until(lambda: fake.closed)
    assert fake.silent
    assert call.sup.ai_session is None


async def test_a_start_effect_silences_a_session_that_still_waits(sdk: Sdk) -> None:
    call = await pending_start(sdk)
    async with call.sup._lock:
        sdk.start_gate.set()
        await settle()
        assert not sdk.started[1].silent
        numbered = call.sup._recovery_seq
        await call.sup._run_effect("ai.session_start:seeded")
        # numbered and silenced in the step itself, before the new start's task has run
        assert call.sup._recovery_seq == numbered + 1
        assert sdk.started[1].silent
    adopted = await retry_adopted(call, sdk)
    assert adopted is sdk.started[2]
    assert live(sdk) == [adopted]


async def test_a_shutdown_during_a_timer_of_the_readys_own_submit(sdk: Sdk) -> None:
    """Nothing is started or dispatched after the shutdown, and the pending session is closed,
    silenced and counted once."""
    call = await pending_start(sdk)
    entered, release = hold_unpublish(call)
    expire_start(call)  # T66 is due inside the ready's own submit
    sdk.start_gate.set()
    await entered.wait()
    stop = asyncio.ensure_future(call.shutdown())
    await settle()
    release.set()
    await stop
    await settle()
    old = sdk.started[1]
    assert old.closed and old.silent
    assert len(sdk.started) == 2  # the timeout's retry never starts
    assert live(sdk) == [] and call.sup.ai_session is None
    assert "ai.recovered" not in call.ports.audits
    assert call.ports.audits.count(LATE) == 1
    assert call.ledger.model_sessions == 2
    assert call.aggregate().fields["llm_in"] == "2000"
    assert call.charged == 0


async def test_a_cancel_of_the_claiming_step_does_not_cancel_the_close(sdk: Sdk) -> None:
    """The close of a claimed pending session has its own task: it finishes and is measured."""
    call = await pending_start(sdk)
    old = sdk.started[1]
    old.close_gate.clear()
    async with call.sup._lock:
        sdk.start_gate.set()
        await settle()
        step = asyncio.ensure_future(call.sup._close_ai_session())
        await settle()
        step.cancel()
        await settle()
        old.close_gate.set()
    await _until(lambda: old.closed)
    await settle()
    assert step.cancelled()
    assert "ai.close_timeout" not in call.ports.audits
    assert call.ledger.model_sessions == 2 and call.charged == 0


async def test_a_claimed_pending_session_is_silent_before_the_step_first_waits(sdk: Sdk) -> None:
    call = await pending_start(sdk)
    old = sdk.started[1]
    async with call.sup._lock:
        sdk.start_gate.set()
        await settle()
        assert not old.silent
        silent: list[bool] = []
        step = asyncio.ensure_future(call.sup._close_ai_session())
        # Runs after the step's first wait and before any task that step created.
        asyncio.get_running_loop().call_soon(lambda: silent.append(old.silent))
        await step
    assert silent == [True]
