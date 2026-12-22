"""S1-4c PR B, fix round 2: a pre-transfer recovery finishes. The hold release (``ai.release_hold``,
T31 and T61) raises ``recovery.ready`` once the held session is released, so the machine reaches
ai_active through T62 and speaks ``ai.say:recovery`` once. Everything here runs the real
``CallSupervisor`` and the real ``build_effects`` handlers; only the LiveKit ports and Frappe's
client are fakes (``Wired`` and the scripted ``Router``). Refusals are asserted by state and by
the audits and effects the call records, never by a reason string the caller could read.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast

import pytest

from receptionist import call_contract as cc
from receptionist.call_state import CallStateSettings
from receptionist.call_wiring import (
    CurrentSession,
    EscalationMap,
    SupervisorEscalationGate,
    build_effects,
    make_callback_promise,
    settle_escalations,
)
from receptionist.keepalive import SilenceKeepalive
from receptionist.say_lines import (
    RECOVERY_INSTRUCTIONS,
    RECOVERY_TAIL,
    RECOVERY_UNANSWERED_TWIN,
    LineSpeaker,
)
from receptionist.supervisor import CallSupervisor
from tests.call_log_stub import NoCallLog
from tests.test_call_live import Wired
from tests.test_s14c_pr_b_round1 import Router, committed
from tests.test_say_lines import Harness
from tests.test_supervisor import CALL_KEY, GUEST, STAFF, _connected, settle

TICKET = "ticket-live-0001"
TICKET2 = "ticket-live-0002"
RESET = "handoff.reset_after_recovery"
SET_LIVE = "calls.set_call_live"
RECOVERY_LINE = "ai.say:recovery"
RELEASE = "ai.release_hold"
AI_RECOVERY = "ai_recovery"
ON_1 = f"live-{CALL_KEY}-1-on"
ON_2 = f"live-{CALL_KEY}-2-on"


class Rig:
    """One call on the real supervisor, with the real effect handlers wired in (as the worker's
    adapter does). ``spoken`` records each ``ai.say`` line the handlers pass to the speaker."""

    def __init__(
        self,
        *,
        routes: dict[str, list[Any]] | None = None,
        finalize_window_ms: int = 1_000,
        hold: asyncio.Event | None = None,
        hold_for: Callable[[str, dict[str, Any]], bool] = lambda method, params: True,
        settle_before_end: bool = False,
        trusted: Any | None = None,
    ) -> None:
        self.ports = Wired()
        self.escalations = EscalationMap()
        self.audits: list[str] = []
        self.spoken: list[str] = []
        self.order: list[str] = []
        default_routes: dict[str, list[Any]] = {
            SET_LIVE: [committed(SET_LIVE, changed=True, live=True)],
        }
        default_routes.update(routes or {})
        # A caller may supply the trusted client (the real FrappeClient over a scripted transport).
        self.trusted = trusted or Router(
            default_routes, order=self.order, hold=hold, hold_for=hold_for
        )
        self.sup = CallSupervisor(
            self.ports,
            call_key=CALL_KEY,
            guest_identity=GUEST,
            settings=CallStateSettings.from_mapping({"finalize_window_ms": finalize_window_ms}),
            before_finalize=self._settle if settle_before_end else None,
        )
        self.gate = SupervisorEscalationGate(self.sup, self.ports, self.escalations)
        self.handlers = build_effects(
            hold=SimpleNamespace(hold=lambda: None, release=lambda: None),
            speaker=self._speak,
            current=CurrentSession(lambda: None),
            supervisor=self.sup,
            usage_ledger=None,
            binder=None,
            binding=cast(Any, SimpleNamespace(reservation_id="res", call_key=CALL_KEY)),
            lifecycle=cast(Any, None),
            runtime=None,
            closing=SimpleNamespace(disconnected=False),
            end_flush_ms=500,
            audit=self.audits.append,
            silence=SilenceKeepalive(),
            transcript=None,
            call_log=NoCallLog(),
            trusted=self.trusted,
            escalations=self.escalations,
            retry_ms=(1, 2),
        )
        self.ports.handlers.update(self.handlers)

    async def _settle(self, timeout_ms: int) -> None:
        await settle_escalations(self.escalations, timeout_ms)

    async def _speak(self, name: str) -> None:
        self.spoken.append(name)

    def stub(self, name: str) -> None:
        """A final write the fake cannot answer (no lifecycle or transcript here): it records
        its name in the effects and the call's order, and returns."""

        async def record(effect: str) -> None:
            self.ports.effects.append(effect)
            self.order.append(name)

        self.ports.handlers[name] = record

    async def connect(self) -> None:
        await _connected(self.sup, self.ports)

    async def warm(self, ticket: str, n: int) -> None:
        await self.gate.escalated(ticket, n, 1)

    async def advance_until(self, state: str, *, settle_after: bool = True) -> None:
        """Fire the call's own timers in order until ``state`` is reached (no real time passes).
        With ``settle_after`` false the step's spawned tasks have not run when this returns."""
        for _ in range(12):
            if self.sup.machine.state == state:
                if settle_after:
                    await settle()
                return
            nxt = self.sup.machine.next_deadline()
            assert nxt is not None, "no timer is armed"
            self.ports.now = nxt[0]
            await self.sup.submit(None)
        raise AssertionError(f"the call did not reach {state}")

    async def admit_and_join_staff(self) -> None:
        assert await self.sup.admit_staff(STAFF) is True
        await self.sup.staff_joined(STAFF, "s1")

    async def until_settled(self, predicate: Callable[[], bool]) -> None:
        for _ in range(400):
            if predicate():
                return
            await asyncio.sleep(0.002)
        raise AssertionError("condition not reached")


async def _reach_t31(rig: Rig, ticket: str = TICKET, n: int = 1) -> None:
    await rig.connect()
    await rig.warm(ticket, n)
    await rig.advance_until(AI_RECOVERY, settle_after=False)


async def test_t31_releases_the_hold_then_reaches_ai_active_with_one_recovery_line() -> None:
    rig = Rig()
    await _reach_t31(rig)
    await rig.until_settled(lambda: rig.sup.machine.state == cc.STATE_AI_ACTIVE)
    assert rig.spoken.count(RECOVERY_LINE) == 1
    assert rig.ports.audits.count("ai.recovered") == 1
    assert rig.sup.machine.ctx.floor == cc.FLOOR_AI
    # A release outside recovery (the call is live again) raises nothing and speaks nothing.
    await rig.sup._run_effect(RELEASE)
    await settle()
    assert rig.spoken.count(RECOVERY_LINE) == 1
    assert rig.ports.audits.count("ai.recovered") == 1
    assert rig.sup.machine.state == cc.STATE_AI_ACTIVE


async def test_t47_with_the_floor_check_open_waits_for_t61_then_reaches_t62() -> None:
    rig = Rig()
    await rig.connect()
    await rig.warm(TICKET, 1)
    await rig.admit_and_join_staff()
    await settle()  # the AI floor check of T22 is answered and the staff holds the floor (T40)
    assert rig.sup.machine.state == cc.STATE_STAFF_ADMITTING
    await rig.advance_until(AI_RECOVERY, settle_after=False)
    # The staff check of T47 is open at this point: no release, no ready, no speech yet.
    assert rig.sup.machine.ctx.verify == "staff"
    assert RELEASE not in rig.ports.effects
    assert "ai.session_close" not in rig.ports.effects
    await rig.until_settled(lambda: rig.sup.machine.state == cc.STATE_AI_ACTIVE)
    assert rig.spoken.count(RECOVERY_LINE) == 1
    assert rig.ports.audits.count("ai.recovered") == 1
    assert "recovery.refused_unverified" not in rig.ports.audits


async def test_t31_with_a_callback_promise_uses_the_promise_or_the_no_promise_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig(routes={RESET: [committed(RESET, changed=True, handoff_status="requested")]})
    await _reach_t31(rig)
    await rig.until_settled(lambda: rig.sup.machine.state == cc.STATE_AI_ACTIVE)
    # The reset of T31 committed with the callback record saved: the promise holds only for a
    # caller who was verified in this session (make_callback_promise).
    assert rig.trusted.sent(RESET)  # the reset was sent for the escalation
    harness = Harness(monkeypatch)
    harness.reason = "unanswered"
    promised = make_callback_promise(rig.escalations, lambda: True)
    unverified = make_callback_promise(rig.escalations, lambda: False)
    assert await promised() is True
    assert await unverified() is False
    speaker_p: LineSpeaker = harness.speaker(promise=promised)
    await speaker_p(RECOVERY_LINE)
    await settle()
    promise_text = harness.session.replies[-1]["instructions"]
    speaker_n: LineSpeaker = harness.speaker(promise=unverified)
    await speaker_n(RECOVERY_LINE)
    await settle()
    twin_text = harness.session.replies[-1]["instructions"]
    assert promise_text == RECOVERY_INSTRUCTIONS["unanswered"] + RECOVERY_TAIL  # the promise text
    assert twin_text == RECOVERY_UNANSWERED_TWIN + RECOVERY_TAIL  # the no-promise twin


async def test_t31_recovery_is_not_raised_for_an_ended_call() -> None:
    rig = Rig()
    await _reach_t31(rig)
    # The guest leaves before the release's signal runs: the call ends and no ready follows.
    await rig.sup.guest_left("g1", "CLIENT_INITIATED")
    await settle()
    assert rig.sup.machine.ended is True
    assert RECOVERY_LINE not in rig.spoken
    assert "ai.recovered" not in rig.ports.audits


async def test_release_failure_never_claims_ready_and_takes_the_recovery_failed_path() -> None:
    rig = Rig()

    async def failing(name: str) -> None:
        raise RuntimeError("synthetic: hold release failed")

    rig.ports.handlers[RELEASE] = failing
    await _reach_t31(rig)
    await settle()
    assert "effect.failed" in rig.ports.audits
    # recovery.failed: T64 (retry_left) starts a recovery session; only that start raises ready.
    assert "recovery.retry" in rig.ports.audits
    await rig.until_settled(lambda: rig.sup.machine.state == cc.STATE_AI_ACTIVE)
    assert rig.spoken.count(RECOVERY_LINE) == 1


async def test_a_failed_release_closes_the_held_session_before_another_one_starts() -> None:
    """Never two AI sessions in the room: T64 has no ``ai.session_close``, so the failed release
    closes the held session itself. The caller still gets one AI (the seeded recovery session)."""
    rig = Rig()
    open_now: list[str] = []
    most = 0

    class Session:
        def __init__(self, name: str) -> None:
            self.name = name
            open_now.append(name)

        def silence(self) -> None:
            return None

        async def aclose(self) -> None:
            if self.name in open_now:
                open_now.remove(self.name)

    async def start() -> Any:
        nonlocal most
        session = Session("recovery")
        most = max(most, len(open_now))
        return session

    async def failing(name: str) -> None:
        raise RuntimeError("synthetic: hold release failed")

    rig.ports.start_ai_session = start  # type: ignore[method-assign]
    rig.ports.handlers[RELEASE] = failing
    rig.sup.attach_ai_session(Session("held"))
    await _reach_t31(rig)
    await rig.until_settled(lambda: rig.sup.machine.state == cc.STATE_AI_ACTIVE)
    assert open_now == ["recovery"]
    assert most == 1


async def test_a_failed_close_after_a_failed_release_still_gives_the_caller_an_ai() -> None:
    """Pre-transfer recovery has no recovery_start timer: a lost signal would leave the caller in
    silence until max_call. Release and close may both fail (a failing room connection)."""
    rig = Rig()
    unpublish = rig.ports.unpublish_ai_audio
    failures = 0

    async def failing(name: str) -> None:
        raise RuntimeError("synthetic: hold release failed")

    async def unpublish_fails_once() -> None:
        nonlocal failures
        if failures == 0:
            failures += 1
            raise RuntimeError("synthetic: unpublish failed")
        await unpublish()

    rig.ports.handlers[RELEASE] = failing
    rig.ports.unpublish_ai_audio = unpublish_fails_once  # type: ignore[method-assign]
    await _reach_t31(rig)
    await rig.until_settled(lambda: rig.sup.machine.state == cc.STATE_AI_ACTIVE)
    assert failures == 1
    assert "ai.close_failed" in rig.ports.audits
    assert rig.sup.ai_session is not None


async def test_the_recovery_signal_is_stamped_when_it_is_processed() -> None:
    """An input that moved the clock past the release first must not lose the signal: the call
    would stay in ai_recovery with no timer to end it."""
    rig = Rig()
    await _reach_t31(rig)
    async with rig.sup._lock:  # an input is being processed when the signal is raised
        await settle()
        rig.ports.now += 5
        rig.sup.machine.ctx.now = rig.ports.now
    await rig.until_settled(lambda: rig.sup.machine.state == cc.STATE_AI_ACTIVE)
    assert rig.spoken.count(RECOVERY_LINE) == 1


async def test_a_second_warm_transfer_after_recovery_uses_its_own_n() -> None:
    rig = Rig()
    await _reach_t31(rig)
    await rig.until_settled(lambda: rig.sup.machine.state == cc.STATE_AI_ACTIVE)
    # The first escalation stays closed: a staff member holding its old grant is still refused.
    assert rig.sup.admitting() is False
    assert await rig.sup.admit_staff(STAFF) is False
    await rig.warm(TICKET2, 2)
    assert rig.sup.machine.state == cc.STATE_ESCALATION_REQUESTED
    assert rig.sup.admitting() is True
    await rig.until_settled(lambda: any(k == ON_2 for _, _, k in rig.trusted.calls))
    live_calls = [(p, k) for m, p, k in rig.trusted.calls if m == SET_LIVE]
    on_keys = [k for _, k in live_calls if k and k.endswith("-on")]
    assert ON_1 not in on_keys  # the first escalation was closed by its reset: no -on for it
    assert on_keys.count(ON_2) == 1
    second = [p for p, k in live_calls if k == ON_2]
    assert second == [{"ticket_id": TICKET2, "live": True, "n": 2, "epoch": second[0]["epoch"]}]
