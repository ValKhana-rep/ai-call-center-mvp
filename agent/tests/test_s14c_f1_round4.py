"""S1-4c F1, fix round 4 (the three findings of the final review): a recovery session never starts,
and is never adopted, after the call ended or is stopping; a charge for an unfinished session obeys
the spend ceiling without ever ending a running staff call; a close that raises is not a finished
close.

The real ``CallSupervisor``, ``CallEndTrigger``, ``CallSpendGuard``, ``CallUsageLedger``,
``RecoveryStarter``, ``ModelSessionFactory`` and ``ModelSession`` run here. Only the SDK session is
fake (``AgentSession`` and ``start_session``): its start and its close can be held and can raise.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from livekit.agents import llm

from receptionist import call_contract as cc
from receptionist import model_session
from receptionist.call_state import CallStateSettings, Transition
from receptionist.call_wiring import CallEndTrigger, close_wiring
from receptionist.model_session import ModelSession, ModelSessionFactory
from receptionist.recovery import RecoveryContext, RecoveryStarter
from receptionist.spend import CallSpendGuard
from receptionist.supervisor import CallSupervisor
from receptionist.usage import CallUsage, CallUsageLedger, UsageAggregate
from tests.test_s14c_f1_endings import Ports, reach
from tests.test_spend_guard import FakeRealtime, Timers, spend_settings
from tests.test_supervisor import CALL_KEY, GUEST, SECOND, STAFF, settle
from tests.test_usage_aggregate import VOICE, _llm

SILENCE_MS = 150
LIMIT_MS = 400
# A close that raises: before the silence window, between the windows, and past the limit.
RAISE_AT = {"early": 0.02, "between": 0.25, "late": 0.55}


class Sdk:
    """What the fake SDK does next. A start or a close is held while its event is clear."""

    def __init__(self) -> None:
        self.sessions: list[FakeAgent] = []
        self.started: list[FakeAgent] = []
        self.start_gate = asyncio.Event()
        self.start_gate.set()
        self.fail_starts = 0


class _Switch:
    def __init__(self) -> None:
        self.enabled = True
        self.error = False

    def set_audio_enabled(self, enabled: bool) -> None:
        if self.error:
            raise RuntimeError("no audio switch")
        self.enabled = enabled


class FakeAgent:
    """The stand-in for ``AgentSession``."""

    def __init__(self, sdk: Sdk) -> None:
        self.input = _Switch()
        self.output = _Switch()
        self.history = llm.ChatContext.empty()
        self.close_gate = asyncio.Event()
        self.close_gate.set()
        self.close_error = False
        self.usage_error = False
        self.closed = False
        self.realtime = FakeRealtime()
        self.current_agent = SimpleNamespace(realtime_llm_session=self.realtime)
        self.handlers: dict[str, list[Callable[[Any], None]]] = {}
        sdk.sessions.append(self)

    def on(self, name: str, handler: Callable[[Any], None]) -> None:
        self.handlers.setdefault(name, []).append(handler)

    def interrupt(self, *, force: bool = False) -> None:
        return None

    async def aclose(self) -> None:
        await self.close_gate.wait()
        if self.close_error:
            raise RuntimeError("close failed")
        self.closed = True
        for handler in self.handlers.get("close", []):
            handler(SimpleNamespace())  # the SDK emits close only when its teardown finished

    @property
    def usage(self) -> Any:
        if self.usage_error:
            raise RuntimeError("no usage")
        return _llm(1000, 0)

    @property
    def silent(self) -> bool:
        return not self.input.enabled and not self.output.enabled


class _Trusted:
    session = SimpleNamespace(clear_verification=lambda: None)

    async def call(self, *_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("no server")  # read_verification: "unknown", the start goes on


class _Binder:
    def __init__(self) -> None:
        self.settled: list[UsageAggregate] = []

    async def settle(self, reservation_id: str, aggregate: UsageAggregate) -> None:
        self.settled.append(aggregate)


class Call:
    """One call, wired as the worker wires it (agent.py)."""

    def __init__(self, sdk: Sdk, **spend: Any) -> None:
        self.sdk = sdk
        self.sup: CallSupervisor
        self.ports = Ports()
        self.binder: Any = _Binder()
        self.ends: list[str] = []
        self.shutdowns: list[str] = []
        self.tasks: set[asyncio.Task[Any]] = set()
        self.revoke_gate = asyncio.Event()
        self.revoke_gate.set()
        self.revoked = 0
        self.trigger = CallEndTrigger(
            supervisor=lambda: self.sup,
            shutdown=self.shutdowns.append,
            tasks=self.tasks,
            audit=self.ports.audit,
        )
        self.stops: list[str] = []
        self.timers = Timers()
        self.voice_error = False

        def end_call(reason: str) -> None:
            self.stops.append(reason)
            self.trigger.request(cc.EVENT_SPEND_STOP, when=self.guard.stop_applies)

        self.guard = CallSpendGuard(
            spend_settings(**spend),
            "room-1",
            end_call=end_call,
            clock=lambda: 0.0,
            schedule=self.timers,
            charge_stops=lambda: self.sup.may_stop_for_charge(),
            staff_call=lambda: self.sup.staff_has_call(),
        )
        self.ledger = CallUsageLedger(
            CallUsage(VOICE, clock=lambda: 0.0, room="room-1", guard=self.guard)
        )
        self.ref = SimpleNamespace(
            machine=None,
            ai_session=None,
            block_session=lambda session: self.sup.block_session(session),
            unblock_session=lambda session: self.sup.unblock_session(session),
            session_closed_early=lambda session: self.sup.session_closed_early(session),
        )
        self.wiring = wiring = close_wiring(
            supervisor_ref=self.ref,
            closing=lambda _event: None,
            silence_stop=lambda: None,
            voice_error=lambda _event: self.voice_error,
            trigger=self.trigger,
            audit=self.ports.audit,
            guard=self.guard,
            ledger=self.ledger,
        )

        def attach(session: Any) -> None:
            self.guard.attach(session)
            self.guard.call_connected()  # the calls here are connected (armed once)
            session.on("close", lambda _e, s=session: self.guard.session_closed(s))

        self.factory = ModelSessionFactory(
            room=object(),  # type: ignore[arg-type]
            guest_identity=GUEST,
            new_model=object,
            make_agent=lambda _model, _seed: object(),  # type: ignore[arg-type,return-value]
            session_options={},
            attach_usage=attach,
            on_close=wiring.on_close,
            usage_sink=self.ledger.add,
            on_start_failed=wiring.on_start_failed,
            on_start_gone=wiring.on_start_gone,
        )
        self.starter = starter = RecoveryStarter(
            factory=self.factory,
            trusted=_Trusted(),  # type: ignore[arg-type]
            context=RecoveryContext(now_ms=lambda: 0),
            reason_of=lambda: None,
            origin_of=lambda: None,
            on_started=lambda _session: None,
            may_start=lambda: self.sup.start_allowed(),
            ledger=self.ledger,
        )
        self.ports.start_ai_session = starter.start  # type: ignore[method-assign,assignment]

        async def revoke() -> None:
            self.revoked += 1
            await self.revoke_gate.wait()

        self.ports.revoke_pending_grants = revoke  # type: ignore[method-assign]
        recorded = self.ports.effect

        async def effect(name: str) -> None:
            if name == "ledger.settle":
                self.ledger.emit()
                await self.ledger.settle(self.binder, "res-1")
            await recorded(name)

        self.ports.effect = effect  # type: ignore[method-assign]

        def observe(_event: Any, result: Transition) -> None:
            if "call.ended" in result.audit:
                self.ends.append(result.row_id)

        self.sup = CallSupervisor(
            self.ports,
            call_key=CALL_KEY,
            guest_identity=GUEST,
            settings=CallStateSettings.from_mapping({}),
            on_transition=observe,
            close_limit_ms=LIMIT_MS,
            silence_after_ms=SILENCE_MS,
            on_close_timeout=wiring.on_close_timeout,
            on_close_open=wiring.on_close_open,
            on_close_failed=wiring.on_close_failed,
            stopping=lambda: self.trigger.stopping,
            spend_blocked=self.guard.refuses_new_session,
        )
        self.ref.machine = self.sup.machine
        self.first: ModelSession

    async def reach(self, state: str) -> FakeAgent:
        """Drive the call to ``state``; the first session is a real one. Returns its fake."""
        self.first = await self.factory.start()
        self.guard.bind_current()  # as the entrypoint's bind_guard does
        self.ref.ai_session = self.first
        await reach(self.sup, self.ports, state, self.first)  # type: ignore[arg-type]
        await settle()
        return self.sdk.sessions[0]

    async def staff_leave(self) -> None:
        self.ports.now += 8 * SECOND
        await self.sup.staff_left(STAFF, "s1", "CLIENT_INITIATED")
        await settle()

    async def transfer(self) -> None:
        self.ports.now = 22 * SECOND
        await self.sup.submit(self.sup.event(cc.EVENT_ADMISSION_COMPLETED))
        assert self.sup.machine.state == cc.STATE_TRANSFERRED

    async def stop(self) -> None:
        self.guard.stop("spend-ceiling")
        await settle()

    async def hang_up(self) -> None:
        await self.sup.guest_left("g1", "CLIENT_INITIATED")
        await settle()

    async def shutdown(self) -> None:
        """The worker's shutdown order (CallShutdown): the supervisor, the line, the settle."""
        await self.sup.aclose()
        self.ledger.emit()
        await self.ledger.settle(self.binder, "res-1")

    @property
    def charged(self) -> float:
        return self.guard._cum

    @property
    def reserve(self) -> float:
        return self.guard.reserve_usd

    def aggregate(self) -> Any:
        (aggregate,) = self.binder.settled
        return aggregate


@pytest.fixture
def sdk(monkeypatch: pytest.MonkeyPatch) -> Sdk:
    state = Sdk()
    monkeypatch.setattr(model_session, "AgentSession", lambda **_options: FakeAgent(state))

    async def start_session(session: FakeAgent, *_args: Any, **_kwargs: Any) -> None:
        state.started.append(session)
        await state.start_gate.wait()
        if state.fail_starts:
            state.fail_starts -= 1
            raise RuntimeError("no model")

    monkeypatch.setattr(model_session, "start_session", start_session)
    return state


async def _until(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        assert loop.time() < deadline, "did not happen in time"
        await asyncio.sleep(0.01)


# --- finding 1: a recovery session and the end of the call ------------------------------------


async def _end(call: Call, how: str) -> None:
    await (call.stop() if how == "stop" else call.hang_up())


@pytest.mark.parametrize("how", ["stop", "end"])
async def test_an_end_or_a_stop_during_the_revoke_starts_no_session(sdk: Sdk, how: str) -> None:
    call = Call(sdk)
    call.revoke_gate.clear()
    await call.reach("ai_recovery")
    assert call.revoked == 1
    await _end(call, how)
    assert call.sup.machine.ended
    call.revoke_gate.set()
    await settle()
    assert len(sdk.started) == 1  # the first session only
    assert call.ends and len(call.ends) == 1


async def test_a_stop_still_queued_behind_the_lock_already_starts_no_session(sdk: Sdk) -> None:
    call = Call(sdk)
    call.revoke_gate.clear()
    await call.reach("ai_recovery")
    async with call.sup._lock:  # the stop is requested, not yet processed
        await call.stop()
        assert not call.sup.machine.ended and call.trigger.stopping
        call.revoke_gate.set()
        await settle()
        assert len(sdk.started) == 1
    await settle()
    assert call.sup.machine.ended


@pytest.mark.parametrize("how", ["stop", "end"])
async def test_a_stop_during_the_verification_read_starts_no_session(sdk: Sdk, how: str) -> None:
    call = Call(sdk)
    read = asyncio.Event()

    class _Slow(_Trusted):
        async def call(self, *_args: Any, **_kwargs: Any) -> Any:
            await read.wait()
            raise RuntimeError("no server")

    starter: RecoveryStarter = call.ports.start_ai_session.__self__  # type: ignore[attr-defined]
    starter._trusted = _Slow()  # type: ignore[assignment]
    await call.reach("ai_recovery")
    await _end(call, how)
    read.set()
    await settle()
    assert len(sdk.started) == 1


@pytest.mark.parametrize("how", ["stop", "end"])
async def test_a_stop_or_end_during_the_sdk_start_silences_and_never_adopts(
    sdk: Sdk, how: str
) -> None:
    call = Call(sdk)
    await call.reach("transferred")
    sdk.start_gate.clear()
    await call.staff_leave()
    assert len(sdk.started) == 2
    late = sdk.sessions[1]
    await _end(call, how)
    assert call.sup.machine.ended and not late.closed
    sdk.start_gate.set()
    await _until(lambda: late.closed)
    assert late.silent
    assert call.sup.ai_session is None
    assert "recovery.late_session_closed" in call.ports.audits
    # The call settled while the start was running: not measured, and charged once.
    await _until(lambda: bool(call.binder.settled))
    assert call.aggregate().fields == {}
    assert call.charged == pytest.approx(call.reserve)
    await asyncio.sleep(LIMIT_MS / 1000 + 0.05)
    assert call.charged == pytest.approx(call.reserve)
    assert len(call.ends) == 1


async def test_a_stop_still_queued_when_the_start_returns_is_not_adopted(sdk: Sdk) -> None:
    call = Call(sdk)
    await call.reach("transferred")
    sdk.start_gate.clear()
    await call.staff_leave()
    late = sdk.sessions[1]
    async with call.sup._lock:
        await call.stop()
        sdk.start_gate.set()
        await _until(lambda: late.closed)
        assert late.silent and call.sup.ai_session is None
        assert not call.sup.machine.ended
    await _until(lambda: bool(call.binder.settled))


@pytest.mark.parametrize("outcome", ["returns", "raises", "hangs"])
async def test_a_call_settling_while_the_start_is_held_is_never_measured(
    sdk: Sdk, outcome: str
) -> None:
    call = Call(sdk)
    await call.reach("transferred")
    sdk.start_gate.clear()
    await call.staff_leave()
    await call.stop()
    await _until(lambda: bool(call.binder.settled))
    assert call.aggregate().fields == {}  # the start in flight is missing
    assert call.charged == pytest.approx(call.reserve)
    if outcome != "hangs":
        sdk.fail_starts = int(outcome == "raises")
        sdk.start_gate.set()
        await settle()
    assert call.charged == pytest.approx(call.reserve)
    assert call.sup.ai_session is None and len(call.ends) == 1


async def test_a_call_settling_before_the_late_session_has_closed_is_not_measured(
    sdk: Sdk,
) -> None:
    call = Call(sdk)
    await call.reach("transferred")
    sdk.start_gate.clear()
    await call.staff_leave()
    late = sdk.sessions[1]
    late.close_gate.clear()
    async with call.sup._lock:
        await call.stop()
        sdk.start_gate.set()
        await settle()  # the late session is closing; the call is not yet settled
        assert not call.binder.settled
    await _until(lambda: bool(call.binder.settled))
    assert call.aggregate().fields == {}
    assert call.charged == pytest.approx(call.reserve)
    late.close_gate.set()
    await settle()
    assert call.charged == pytest.approx(call.reserve)


async def test_a_start_that_raises_on_a_stopping_call_is_charged(sdk: Sdk) -> None:
    call = Call(sdk)
    await call.reach("transferred")
    sdk.start_gate.clear()
    await call.staff_leave()
    async with call.sup._lock:
        await call.stop()
        sdk.fail_starts = 1
        sdk.start_gate.set()
        await settle()
        assert not call.binder.settled
    await _until(lambda: bool(call.binder.settled))
    assert call.aggregate().fields == {}
    assert call.charged == pytest.approx(call.reserve)


async def test_a_shutdown_while_the_start_is_held_is_not_measured_and_charged(sdk: Sdk) -> None:
    call = Call(sdk)
    await call.reach("transferred")
    sdk.start_gate.clear()
    await call.staff_leave()
    await call.shutdown()
    assert call.aggregate().fields == {}
    assert call.charged == pytest.approx(call.reserve)


async def test_a_normal_recovery_is_measured_and_not_charged(sdk: Sdk) -> None:
    call = Call(sdk)
    await call.reach("transferred")
    await call.staff_leave()
    assert call.sup.machine.state == cc.STATE_AI_ACTIVE
    assert call.sup.ai_session is not None and not sdk.sessions[1].silent
    await call.hang_up()
    await _until(lambda: bool(call.binder.settled))
    assert call.aggregate().fields["llm_in"] == "2000"
    assert call.charged == 0 and not call.stops


async def test_a_failed_start_on_a_running_call_is_missing_and_charged(sdk: Sdk) -> None:
    # Round 6: what a start that raised used is not known, also on a running call.
    call = Call(sdk)
    await call.reach("transferred")
    sdk.fail_starts = 1
    unpublished = call.ports.unpublished
    await call.staff_leave()
    await _until(lambda: call.sup.machine.state == cc.STATE_AI_ACTIVE)
    # a publish that was in flight when the start raised leaves no track (round 6)
    assert call.ports.unpublished == unpublished + 1
    assert len(sdk.started) == 3  # the first session, the failed start and its retry
    await call.hang_up()
    await _until(lambda: bool(call.binder.settled))
    assert call.aggregate().fields == {}
    assert call.charged == pytest.approx(call.reserve)
    assert call.guard._open == []  # a failed start leaves no session open on the guard


class _Mute:
    """A session that cannot be silenced (and whose close is not this test's subject)."""

    def silence(self) -> None:
        raise RuntimeError("no audio switch")


@pytest.mark.parametrize("held", ["revoke", "start"])
async def test_a_block_that_appears_while_the_start_waits_stops_it(sdk: Sdk, held: str) -> None:
    call = Call(sdk)
    await call.reach("transferred")
    (call.revoke_gate if held == "revoke" else sdk.start_gate).clear()
    await call.staff_leave()
    call.sup._silence_session(_Mute())  # type: ignore[arg-type]
    (call.revoke_gate if held == "revoke" else sdk.start_gate).set()
    await _until(lambda: call.sup.machine.ended)
    assert len(sdk.started) == (1 if held == "revoke" else 2)
    assert call.sup.ai_session is None and call.ends == ["T65"]
    if held == "start":
        assert sdk.sessions[1].closed and sdk.sessions[1].silent


# --- finding 2: the charge and the spend ceiling ----------------------------------------------


def _low() -> dict[str, Any]:
    guard = CallSpendGuard(spend_settings(), "r", end_call=lambda _r: None, schedule=Timers())
    return {"ceiling_usd": 1.5 * guard.reserve_usd}  # one unfinished charge passes it


async def test_a_charge_past_the_ceiling_during_the_staff_call_never_ends_it(sdk: Sdk) -> None:
    call = Call(sdk, **_low())
    old = await call.reach("staff_admitting")
    old.close_gate.clear()  # the T41 close runs past the limit
    await call.transfer()
    await asyncio.sleep(LIMIT_MS / 1000 + 0.1)
    assert call.charged == pytest.approx(call.reserve)
    await settle()
    assert call.sup.machine.state == cc.STATE_TRANSFERRED and not call.stops
    await call.staff_leave()
    await _until(lambda: bool(call.binder.settled))
    assert len(sdk.started) == 1  # no new session
    assert call.stops == ["spend-ceiling"]
    assert call.ends == ["C16"] and call.sup.machine.ctx.end_reason == "max_duration"
    assert "frappe.end_session" in call.ports.effects and not call.shutdowns


async def test_a_charge_in_a_staff_call_with_a_start_still_held_never_ends_it(sdk: Sdk) -> None:
    call = Call(sdk, **_low())
    await call.reach("transferred")
    call.guard.attach(FakeAgent(sdk))  # a start that never returned
    call.guard.charge_unfinished(object())
    await settle()
    assert call.sup.machine.state == cc.STATE_TRANSFERRED and not call.stops


@pytest.mark.parametrize("path", ["unfinished", "session_closed"])
async def test_a_charge_past_the_ceiling_with_a_session_open_stops_once(
    sdk: Sdk, path: str
) -> None:
    call = Call(sdk, **_low())
    await call.reach("ai_active")
    other = FakeAgent(sdk)
    call.guard.attach(other)
    if path == "unfinished":
        call.guard.charge_unfinished(other)
    else:
        call.guard._generation_started(other)
        call.guard.session_closed(other)
    await settle()
    assert call.stops == ["spend-ceiling"]
    assert call.ends == ["C16"]


async def test_a_charge_with_no_session_open_does_not_stop_but_starts_none(sdk: Sdk) -> None:
    call = Call(sdk, **_low())
    old = await call.reach("staff_admitting")
    await call.transfer()
    call.guard._open.append(old)
    call.guard._generation_started(old)
    call.guard.session_closed(old)  # the worst case of the open generation, nothing else open
    assert not call.stops
    await call.staff_leave()
    assert len(sdk.started) == 1 and call.stops == ["spend-ceiling"]
    assert call.ends == ["C16"]


async def test_a_charge_in_a_recovery_with_no_session_open_waits_for_the_gate(sdk: Sdk) -> None:
    call = Call(sdk, **_low())
    call.revoke_gate.clear()
    await call.reach("ai_recovery")
    assert call.guard._open == []
    call.guard.charge_unfinished(object())
    await settle()
    assert not call.stops and not call.sup.machine.ended
    call.revoke_gate.set()
    await settle()
    assert len(sdk.started) == 1 and call.stops == ["spend-ceiling"]
    assert call.ends == ["C16"]


async def test_a_charge_below_the_ceiling_leaves_recovery_as_it_was(sdk: Sdk) -> None:
    call = Call(sdk)
    old = await call.reach("staff_admitting")
    old.close_gate.clear()
    await call.transfer()
    await asyncio.sleep(LIMIT_MS / 1000 + 0.1)
    await call.staff_leave()
    assert len(sdk.started) == 2 and call.sup.machine.state == cc.STATE_AI_ACTIVE
    assert not call.stops


# --- finding 3: a close that raises ------------------------------------------------------------


async def _raise_close(old: FakeAgent, when: str) -> None:
    await asyncio.sleep(RAISE_AT[when])
    old.close_error = True
    old.close_gate.set()


async def _transfer_with_a_raising_close(call: Call, old: FakeAgent, when: str) -> None:
    old.close_gate.clear()
    raising = asyncio.ensure_future(_raise_close(old, when))
    await call.transfer()
    await raising
    await settle()


@pytest.mark.parametrize("when", list(RAISE_AT))
async def test_a_raised_close_that_could_be_silenced_lets_a_recovery_start(
    sdk: Sdk, when: str
) -> None:
    call = Call(sdk)
    old = await call.reach("staff_admitting")
    await _transfer_with_a_raising_close(call, old, when)
    assert old.silent
    assert "ai.close_failed" in call.ports.audits
    assert call.charged == pytest.approx(call.reserve)
    await call.staff_leave()
    assert len(sdk.started) == 2 and call.sup.machine.state == cc.STATE_AI_ACTIVE
    await call.hang_up()
    await _until(lambda: bool(call.binder.settled))
    assert call.aggregate().fields == {}  # the usage of the raised session is missing
    assert call.charged == pytest.approx(call.reserve)  # once


@pytest.mark.parametrize("when", list(RAISE_AT))
async def test_a_raised_close_that_cannot_be_silenced_blocks_and_the_call_ends(
    sdk: Sdk, when: str
) -> None:
    call = Call(sdk)
    old = await call.reach("staff_admitting")
    old.input.error = True
    await _transfer_with_a_raising_close(call, old, when)
    await call.staff_leave()
    await _until(lambda: bool(call.binder.settled))
    assert len(sdk.started) == 1  # never a second voice
    assert call.ports.audits.count("recovery.refused_unsilenced") == 2
    assert call.ends == ["T65"] and call.sup.machine.ctx.end_reason == "recovery_failed"
    assert call.aggregate().fields == {}
    assert call.charged == pytest.approx(call.reserve)


async def test_a_close_that_raises_while_a_recovery_waits_on_it_keeps_the_block(sdk: Sdk) -> None:
    call = Call(sdk)
    old = await call.reach("staff_admitting")
    old.input.error = True
    old.close_gate.clear()
    await call.transfer()  # open and not silenced: the block stands
    old.close_error = True
    old.close_gate.set()
    await settle()
    assert call.sup._unsilenced == 1  # a raise never lifts it


async def test_a_session_silenced_once_is_silent_whatever_a_later_silencing_does(sdk: Sdk) -> None:
    call = Call(sdk)
    old = await call.reach("staff_admitting")
    old.close_gate.clear()
    await call.transfer()  # open past the silence window: silenced
    assert old.silent
    old.input.error = True
    old.close_error = True
    old.close_gate.set()
    await settle()
    assert call.sup._unsilenced == 0


@pytest.mark.parametrize("when", list(RAISE_AT))
async def test_a_raised_close_at_shutdown_is_missing_and_charged_once(sdk: Sdk, when: str) -> None:
    call = Call(sdk)
    old = await call.reach("ai_active")
    old.close_gate.clear()
    raising = asyncio.ensure_future(_raise_close(old, when))
    await call.shutdown()
    await raising
    await settle()
    assert old.silent
    assert call.aggregate().fields == {}
    assert call.charged == pytest.approx(call.reserve)


async def test_a_usage_read_that_raises_is_missing_and_charged_once(sdk: Sdk) -> None:
    call = Call(sdk)
    old = await call.reach("ai_active")
    old.usage_error = True
    await call.hang_up()
    await _until(lambda: bool(call.binder.settled))
    assert call.aggregate().fields == {}
    assert call.charged == pytest.approx(call.reserve)
    assert old.silent


async def test_a_raised_close_hands_over_no_usage() -> None:
    state = Sdk()
    session = FakeAgent(state)
    session.close_error = True
    handed: list[Any] = []
    model = ModelSession(session, lambda usage, token=None: handed.append(usage))  # type: ignore[arg-type]
    with pytest.raises(RuntimeError):
        await model.aclose()
    assert handed == []


def test_a_snapshot_after_a_failed_close_is_never_measured() -> None:
    ledger = CallUsageLedger(CallUsage(VOICE, clock=lambda: 0.0, room="room-1"))
    token = object()
    ledger.fail(token)
    ledger.add(_llm(10, 1), token)
    assert ledger.aggregate().fields == {}
