"""S1-4c PR A: the escalation map, the activation of a committed warm transfer in Frappe
(`frappe.call_live_set`, T10) and its clear at finalization (`frappe.call_live_clear`).

The activation and the clear are effects of the call's own state machine, so they are tested with
the real supervisor where the order matters (the T10 metadata epoch) and with a scripted client
where the retries matter. Every Frappe failure is audited by name and never raises into the call.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast

import pytest

from receptionist import call_contract as cc
from receptionist.call_wiring import (
    CurrentSession,
    EscalationMap,
    SupervisorEscalationGate,
    build_effects,
)
from receptionist.contract import (
    PUBLISHED_METHODS,
    RUNTIME_ONLY_METHODS,
    CallOutcome,
)
from receptionist.frappe_client import FrappeClient
from receptionist.keepalive import SilenceKeepalive
from tests.test_supervisor import (
    CALL_KEY,
    FakePorts,
    _connected,
    _supervisor,
    settle,
)

CALL_LIVE_METHOD = "calls.set_call_live"


class _NoCallLog:
    """A call log writer that records nothing (the call-log effects are tested in test_call_log)."""

    def start(self) -> None:
        return None

    async def end(self, *, disconnected: bool) -> None:
        return None


SET_HEAD = "frappe.call_live_set"
CLEAR_HEAD = "frappe.call_live_clear"
TICKET = "ticket-live-0001"
S1_4C_METHODS = (
    "calls.set_call_live",
    "calls.start_call_log",
    "calls.end_call_log",
    "call_notify.renotify",
    "call_notify.mark_unanswered",
    "handoff.reset_after_recovery",
)


class Scripted:
    """A trusted client that answers each call with the next scripted outcome (the last one
    repeats). ``hang`` holds every call until it is set, to show the caller never waits for it."""

    def __init__(self, *outcomes: CallOutcome, hang: asyncio.Event | None = None) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []
        self.hang = hang

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
        max_attempts: int | None = None,
    ) -> CallOutcome:
        self.calls.append((method, dict(params or {}), idempotency_key))
        if self.hang is not None:
            await self.hang.wait()
        if len(self._outcomes) > 1:
            return self._outcomes.pop(0)
        return self._outcomes[0]


def outcome(
    status: Any, code: str | None = None, *, retryable: bool = False, **data: Any
) -> CallOutcome:
    return CallOutcome(
        method=CALL_LIVE_METHOD,
        status=status,
        code=code,
        retryable=retryable,
        data=data,
    )


COMMITTED = outcome("committed", changed=True, live=True, n=1)


class StubSupervisor:
    """The supervisor's read side for the activation: the epoch, the end, the metadata and the
    admission (closed once a recovery or a return to the AI has begun)."""

    def __init__(self, *, epoch: int = 5, ended: bool = False, written: bool = True) -> None:
        self.machine = SimpleNamespace(ctx=SimpleNamespace(epoch=epoch), ended=ended)
        self._written = written
        self._admitting = True
        self.waited: list[tuple[int, int]] = []

    def admitting(self) -> bool:
        return self._admitting

    def close_admissions(self) -> None:
        """What a recovery does first (``worker.refuse_admissions``)."""
        self._admitting = False

    async def metadata_written(self, epoch: int, timeout_ms: int) -> bool:
        self.waited.append((epoch, timeout_ms))
        return self._written


class Wired(FakePorts):
    """The fake ports with the call's effect handlers wired in, as the worker's adapter does."""

    def __init__(self) -> None:
        super().__init__()
        self.handlers: dict[str, Callable[[str], Any]] = {}
        self.gate = asyncio.Event()  # releases the metadata writes (see SlowWrite)

    async def effect(self, name: str) -> None:
        handler = self.handlers.get(name.partition(":")[0])
        if handler is None:
            await super().effect(name)
        else:
            await handler(name)


class SlowWrite(Wired):
    """Room metadata is written only once ``gate`` is set."""

    async def write_metadata(self, payload: bytes) -> None:
        await self.gate.wait()
        await super().write_metadata(payload)


def build(
    *,
    trusted: Any,
    supervisor: Any,
    escalations: EscalationMap,
    audit: Callable[[str], None],
    **timing: Any,
) -> dict[str, Any]:
    binding: Any = SimpleNamespace(reservation_id="res", call_key=CALL_KEY)
    return build_effects(
        hold=SimpleNamespace(hold=lambda: None, release=lambda: None),
        speaker=lambda name: asyncio.sleep(0),
        current=CurrentSession(lambda: None),
        supervisor=supervisor,
        usage_ledger=None,
        binder=None,
        binding=binding,
        lifecycle=cast(Any, None),
        runtime=None,
        closing=SimpleNamespace(disconnected=False),
        end_flush_ms=500,
        audit=audit,
        silence=SilenceKeepalive(),
        transcript=None,
        call_log=_NoCallLog(),
        trusted=trusted,
        escalations=escalations,
        **timing,
    )


async def until(predicate: Callable[[], bool], tries: int = 400) -> None:
    for _ in range(tries):
        if predicate():
            return
        await asyncio.sleep(0.002)
    raise AssertionError("condition not reached")


# --- the contract rows and the fake's refusals ---------------------------------------------------


def test_the_six_s1_4c_rows_are_published_keyed_posts_and_runtime_only() -> None:
    for name in S1_4C_METHODS:
        spec = PUBLISHED_METHODS[name]
        assert (spec.http_method, spec.keyed) == ("POST", True), name
        assert name in RUNTIME_ONLY_METHODS, name


async def test_the_fake_refuses_each_s1_4c_method_for_the_conversational_role(
    client: FrappeClient,
) -> None:
    for name in S1_4C_METHODS:
        result = await client.call(name, {})
        assert (result.status, result.code) == ("rejected", "forbidden"), name


# --- the escalation map -------------------------------------------------------------


def test_the_map_keeps_each_server_n_and_forgets_only_the_current_one() -> None:
    escalations = EscalationMap()
    escalations.record("ticket-a", 1)
    escalations.record("ticket-b", 2)
    current = escalations.current()
    assert current is not None and (current.ticket_id, current.n) == ("ticket-b", 2)
    assert [entry.n for entry in escalations.entries()] == [1, 2]
    escalations.forget_current()
    assert escalations.current() is None
    assert len(escalations.entries()) == 2


async def test_the_gate_records_the_server_n_not_the_workers_count() -> None:
    ports = Wired()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    escalations = EscalationMap()
    trusted = Scripted(COMMITTED)
    ports.handlers = build(
        trusted=trusted, supervisor=sup, escalations=escalations, audit=ports.audit
    )
    await SupervisorEscalationGate(sup, ports, escalations).escalated(TICKET, 2, 3)
    await settle()
    # The machine counted one escalation (ctx.escalations == 1); the server's n is 2.
    assert sup.machine.ctx.escalations == 1
    assert len(trusted.calls) == 1
    method, params, key = trusted.calls[0]
    assert method == CALL_LIVE_METHOD
    assert key == f"live-{CALL_KEY}-2-on"
    assert params["n"] == 2 and params["live"] is True and params["ticket_id"] == TICKET
    assert params["epoch"] == sup.machine.ctx.epoch


async def test_a_malformed_n_records_no_entry_and_sends_no_activation() -> None:
    ports = Wired()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    escalations = EscalationMap()
    trusted = Scripted(COMMITTED)
    ports.handlers = build(
        trusted=trusted, supervisor=sup, escalations=escalations, audit=ports.audit
    )
    await SupervisorEscalationGate(sup, ports, escalations).escalated(TICKET, None, 1)
    await settle()
    assert escalations.current() is None
    assert escalations.entries() == []
    assert trusted.calls == []
    assert "call_live.no_escalation" in ports.audits


async def test_with_no_escalation_the_activation_is_audited_and_sends_nothing() -> None:
    ports = FakePorts()
    trusted = Scripted(COMMITTED)
    effects = build(
        trusted=trusted,
        supervisor=StubSupervisor(),
        escalations=EscalationMap(),
        audit=ports.audit,
    )
    await effects[SET_HEAD](SET_HEAD)
    assert trusted.calls == []
    assert ports.audits == ["call_live.no_escalation"]


# --- the activation (T10) -----------------------------------------------------------


async def test_the_activation_waits_for_the_t10_metadata_write_of_its_epoch() -> None:
    ports = SlowWrite()
    sup = _supervisor(ports)
    escalations = EscalationMap()
    trusted = Scripted(COMMITTED)
    ports.handlers = build(
        trusted=trusted, supervisor=sup, escalations=escalations, audit=ports.audit
    )
    await _connected(sup, ports)
    await SupervisorEscalationGate(sup, ports, escalations).escalated(TICKET, 1, 2)
    await settle()
    assert trusted.calls == []  # the epoch is not written yet: Desk must not see a ping first
    ports.gate.set()
    await until(lambda: len(trusted.calls) == 1)
    epoch = trusted.calls[0][1]["epoch"]
    assert epoch == sup.machine.ctx.epoch == ports.metadata[-1]["epoch"]


async def test_an_unconfirmed_metadata_write_means_no_activation_and_the_call_goes_on() -> None:
    ports = SlowWrite()  # the write never completes within the confirm window
    sup = _supervisor(ports)
    escalations = EscalationMap()
    trusted = Scripted(COMMITTED)
    ports.handlers = build(
        trusted=trusted,
        supervisor=sup,
        escalations=escalations,
        audit=ports.audit,
        metadata_confirm_ms=20,
    )
    await _connected(sup, ports)
    await SupervisorEscalationGate(sup, ports, escalations).escalated(TICKET, 1, 2)
    await asyncio.sleep(0.1)
    assert trusted.calls == []
    assert "call_live.metadata_unconfirmed" in ports.audits
    assert sup.machine.state == cc.STATE_ESCALATION_REQUESTED  # T31 recovers the caller later
    ports.gate.set()
    await settle()


async def test_the_activation_returns_at_once_while_the_frappe_call_hangs() -> None:
    hang = asyncio.Event()
    ports = FakePorts()
    trusted = Scripted(COMMITTED, hang=hang)
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    effects = build(
        trusted=trusted, supervisor=StubSupervisor(), escalations=escalations, audit=ports.audit
    )
    await asyncio.wait_for(effects[SET_HEAD](SET_HEAD), timeout=0.5)
    hang.set()


async def test_the_activation_retries_with_the_same_key_until_committed_and_pings_once() -> None:
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    trusted = Scripted(
        outcome("failed", "unavailable", retryable=True),
        outcome("unknown"),
        COMMITTED,
    )
    ports = FakePorts()
    effects = build(
        trusted=trusted,
        supervisor=StubSupervisor(epoch=5),
        escalations=escalations,
        audit=ports.audit,
        retry_ms=(1, 2),
    )
    await effects[SET_HEAD](SET_HEAD)
    await until(lambda: len(trusted.calls) == 3)
    await asyncio.sleep(0.02)
    assert len(trusted.calls) == 3  # committed stops the retries
    assert [key for _m, _p, key in trusted.calls] == [f"live-{CALL_KEY}-1-on"] * 3
    expected = {"ticket_id": TICKET, "live": True, "n": 1, "epoch": 5}
    assert [params for _m, params, _k in trusted.calls] == [expected] * 3


@pytest.mark.parametrize(
    "terminal",
    [
        outcome("rejected", "policy_refused"),
        outcome("rejected", "session_ended"),
        outcome("rejected", "conflict"),
        outcome("committed", changed=False, reason="escalation_closed", live=False, n=1),
    ],
)
async def test_a_terminal_answer_is_not_retried_and_never_raises(terminal: CallOutcome) -> None:
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    trusted = Scripted(terminal)
    ports = FakePorts()
    effects = build(
        trusted=trusted,
        supervisor=StubSupervisor(),
        escalations=escalations,
        audit=ports.audit,
        retry_ms=(1, 2),
    )
    await effects[SET_HEAD](SET_HEAD)
    await asyncio.sleep(0.02)
    assert len(trusted.calls) == 1
    assert "call_live.refused" in ports.audits


async def test_a_call_that_has_ended_sends_no_activation() -> None:
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    trusted = Scripted(COMMITTED)
    ports = FakePorts()
    effects = build(
        trusted=trusted,
        supervisor=StubSupervisor(ended=True),
        escalations=escalations,
        audit=ports.audit,
    )
    await effects[SET_HEAD](SET_HEAD)
    await asyncio.sleep(0.01)
    assert trusted.calls == []


# --- the clear (finalization) -------------------------------------------------------


def _activated(escalations: EscalationMap, ticket: str = TICKET, n: int = 1) -> None:
    escalations.record(ticket, n)
    entry = escalations.current()
    assert entry is not None
    entry.sent = entry.live_on = True  # an activation was sent and committed


async def test_the_clear_is_retried_by_the_finalizer_with_the_same_key() -> None:
    escalations = EscalationMap()
    _activated(escalations)
    trusted = Scripted(outcome("pending"), outcome("committed", changed=True, live=False, n=1))
    ports = FakePorts()
    effects = build(
        trusted=trusted, supervisor=StubSupervisor(), escalations=escalations, audit=ports.audit
    )
    with pytest.raises(RuntimeError):
        await effects[CLEAR_HEAD](CLEAR_HEAD)  # the finalizer retries the whole effect
    await effects[CLEAR_HEAD](CLEAR_HEAD)
    assert [key for _m, _p, key in trusted.calls] == [f"live-{CALL_KEY}-1-off"] * 2
    assert trusted.calls[0][1] == {"ticket_id": TICKET, "live": False, "n": 1}
    (entry,) = escalations.entries()
    assert entry.live_off is True
    await effects[CLEAR_HEAD](CLEAR_HEAD)  # a closed entry is not sent again
    assert len(trusted.calls) == 2


async def test_a_terminal_clear_refusal_is_audited_and_not_retried() -> None:
    escalations = EscalationMap()
    _activated(escalations)
    trusted = Scripted(outcome("rejected", "unauthenticated"))
    ports = FakePorts()
    effects = build(
        trusted=trusted, supervisor=StubSupervisor(), escalations=escalations, audit=ports.audit
    )
    await effects[CLEAR_HEAD](CLEAR_HEAD)
    assert len(trusted.calls) == 1
    assert ports.audits == ["call_live.clear_lost"]


async def test_a_clear_with_no_escalation_or_no_activation_makes_no_call() -> None:
    ports = FakePorts()
    trusted = Scripted(COMMITTED)
    escalations = EscalationMap()
    effects = build(
        trusted=trusted, supervisor=StubSupervisor(), escalations=escalations, audit=ports.audit
    )
    await effects[CLEAR_HEAD](CLEAR_HEAD)
    escalations.record(TICKET, 1)  # recorded, but its activation was never sent
    await effects[CLEAR_HEAD](CLEAR_HEAD)
    assert trusted.calls == []


# --- the supervisor's confirmation of the epoch ---------------------------------------------------


async def test_metadata_written_waits_for_the_epoch_and_times_out() -> None:
    ports = SlowWrite()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    epoch = sup.machine.ctx.epoch
    assert await sup.metadata_written(epoch, 20) is False  # the write is still held
    ports.gate.set()
    assert await sup.metadata_written(epoch, 2_000) is True
    assert await sup.metadata_written(epoch, 1) is True  # already written: no wait


async def test_a_hanging_activation_does_not_block_the_queue() -> None:
    hang = asyncio.Event()
    ports = Wired()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    escalations = EscalationMap()
    trusted = Scripted(COMMITTED, hang=hang)  # the activation's Frappe call never answers
    spoken: list[str] = []

    async def speaker(name: str) -> None:
        spoken.append(name)

    binding: Any = SimpleNamespace(reservation_id="res", call_key=CALL_KEY)
    ports.handlers = build_effects(
        hold=SimpleNamespace(hold=lambda: None, release=lambda: None),
        speaker=speaker,
        current=CurrentSession(lambda: None),
        supervisor=sup,
        usage_ledger=None,
        binder=None,
        binding=binding,
        lifecycle=cast(Any, None),
        runtime=None,
        closing=SimpleNamespace(disconnected=False),
        end_flush_ms=500,
        audit=ports.audit,
        silence=SilenceKeepalive(),
        transcript=None,
        call_log=_NoCallLog(),
        trusted=trusted,
        escalations=escalations,
    )
    await SupervisorEscalationGate(sup, ports, escalations).escalated(TICKET, 1, 2)
    await settle()
    # The transition's line still plays while the activation hangs; the queue takes events.
    assert "ai.say:transition" in spoken
    assert sup.machine.state == cc.STATE_ESCALATION_REQUESTED
    later = await asyncio.wait_for(sup.escalate(live=True, recipients=0), timeout=1)
    assert later is not None
    hang.set()
    await settle()


# --- fix round 1: the in-flight activation, the stale entry and the closed entry ---------------

OFF_COMMITTED = outcome("committed", changed=True, live=False, n=1)


class LiveOnHangs:
    """The activation (``live`` true) is held until ``release`` is set; every other call (the clear)
    answers at once. Each call is recorded as (method, params, key)."""

    def __init__(self, release: asyncio.Event) -> None:
        self.release = release
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
        max_attempts: int | None = None,
    ) -> CallOutcome:
        self.calls.append((method, dict(params or {}), idempotency_key))
        if params is not None and params.get("live") is True:
            await self.release.wait()
            return COMMITTED
        return OFF_COMMITTED


async def test_a_clear_while_the_activation_is_unanswered_sends_the_off_key() -> None:
    release = asyncio.Event()
    trusted = LiveOnHangs(release)
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    ports = FakePorts()
    effects = build(
        trusted=trusted, supervisor=StubSupervisor(), escalations=escalations, audit=ports.audit
    )
    await effects[SET_HEAD](SET_HEAD)
    await until(lambda: len(trusted.calls) == 1)  # the -on is sent and not answered
    await effects[CLEAR_HEAD](CLEAR_HEAD)
    assert [key for _m, _p, key in trusted.calls] == [
        f"live-{CALL_KEY}-1-on",
        f"live-{CALL_KEY}-1-off",
    ]
    (entry,) = escalations.entries()
    assert entry.live_off is True
    release.set()  # the late committed -on answer reopens nothing: no further call
    await asyncio.sleep(0.02)
    assert len(trusted.calls) == 2
    assert entry.live_off is True


async def test_a_clear_during_the_metadata_wait_sends_no_on_and_no_off() -> None:
    ports = SlowWrite()  # the T10 epoch is not written yet
    sup = _supervisor(ports)
    escalations = EscalationMap()
    trusted = Scripted(COMMITTED)
    ports.handlers = build(
        trusted=trusted, supervisor=sup, escalations=escalations, audit=ports.audit
    )
    await _connected(sup, ports)
    await SupervisorEscalationGate(sup, ports, escalations).escalated(TICKET, 1, 2)
    await settle()
    await ports.handlers[CLEAR_HEAD](CLEAR_HEAD)  # the call ends before the epoch is written
    ports.gate.set()
    await settle()
    assert trusted.calls == []  # never an -on, and nothing was sent, so no -off either


async def test_an_activation_whose_entry_is_closed_stops_retrying() -> None:
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    # The -on answers pending (a retry is due); the clear's -off then commits.
    trusted = Scripted(outcome("pending"), OFF_COMMITTED)
    ports = FakePorts()
    effects = build(
        trusted=trusted,
        supervisor=StubSupervisor(),
        escalations=escalations,
        audit=ports.audit,
        retry_ms=(40, 40),
    )
    await effects[SET_HEAD](SET_HEAD)
    await until(lambda: len(trusted.calls) == 1)
    await effects[CLEAR_HEAD](CLEAR_HEAD)  # the entry is closed during the retry pause
    await asyncio.sleep(0.09)  # past the pause: no further -on is sent
    assert [key for _m, _p, key in trusted.calls] == [
        f"live-{CALL_KEY}-1-on",
        f"live-{CALL_KEY}-1-off",
    ]


async def test_a_malformed_n_after_a_valid_one_forgets_the_first_entry() -> None:
    ports = Wired()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    escalations = EscalationMap()
    trusted = Scripted(COMMITTED)
    ports.handlers = build(
        trusted=trusted, supervisor=sup, escalations=escalations, audit=ports.audit
    )
    gate = SupervisorEscalationGate(sup, ports, escalations)
    await gate.escalated(TICKET, 1, 2)
    await settle()
    assert [key for _m, _p, key in trusted.calls] == [f"live-{CALL_KEY}-1-on"]
    await gate.escalated(TICKET, None, 1)  # a second escalation with no trusted n
    await settle()
    assert escalations.current() is None
    ports.audits.clear()
    await ports.handlers[SET_HEAD](SET_HEAD)  # T10 must not re-activate the first entry
    await settle()
    assert len(trusted.calls) == 1
    assert ports.audits == ["call_live.no_escalation"]
    await ports.handlers[CLEAR_HEAD](CLEAR_HEAD)  # the first entry is still cleared
    assert trusted.calls[-1][2] == f"live-{CALL_KEY}-1-off"


# --- P-156: the clear through the real supervisor finalizer --------------------------------------


async def test_the_finalizer_retries_the_clear_same_key_and_ends_the_session_last() -> None:
    escalations = EscalationMap()
    _activated(escalations)
    trusted = Scripted(outcome("pending"), outcome("committed", changed=True, live=False, n=1))
    ports = Wired()
    sup = _supervisor(ports)
    effects = build(trusted=trusted, supervisor=sup, escalations=escalations, audit=ports.audit)
    attempts: list[str] = []

    async def clear_once_more(name: str) -> None:
        attempts.append(name)
        await effects[CLEAR_HEAD](name)

    ports.handlers[CLEAR_HEAD] = clear_once_more
    await _connected(sup, ports)
    ports.now = 2 * 1000
    await sup.guest_left("g1", "CLIENT_INITIATED")  # the call ends; the finalizer runs
    await settle()
    assert sup.machine.ended and sup.machine.ctx.finalized
    # The clear failed once, then the same key was retried until it was confirmed.
    assert attempts == [CLEAR_HEAD, CLEAR_HEAD]
    assert [key for _m, _p, key in trusted.calls] == [f"live-{CALL_KEY}-1-off"] * 2
    (entry,) = escalations.entries()
    assert entry.live_off is True
    # The end session is the last write, after the clear was confirmed.
    assert ports.effects[-1] == "frappe.end_session"
    assert "frappe.end_session" not in ports.effects[:-1]
    assert "finalization.write_lost" not in ports.audits


# --- P-154: no activation request once a recovery has begun ------------------------------------


async def test_an_activation_sends_no_further_on_once_a_recovery_has_begun() -> None:
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    supervisor = StubSupervisor()

    class RecoveryStartsAfterFirstSend(Scripted):
        async def call(
            self,
            method: str,
            params: dict[str, Any] | None = None,
            *,
            idempotency_key: str | None = None,
            max_attempts: int | None = None,
        ) -> CallOutcome:
            answer = await super().call(
                method, params, idempotency_key=idempotency_key, max_attempts=max_attempts
            )
            supervisor.close_admissions()  # T31 starts while the -on is still unanswered
            return answer

    trusted = RecoveryStartsAfterFirstSend(outcome("pending"))
    ports = FakePorts()
    effects = build(
        trusted=trusted,
        supervisor=supervisor,
        escalations=escalations,
        audit=ports.audit,
        retry_ms=(1, 2),
    )
    await effects[SET_HEAD](SET_HEAD)
    await asyncio.sleep(0.03)
    assert len(trusted.calls) == 1
    assert trusted.calls[0][2] == f"live-{CALL_KEY}-1-on"
