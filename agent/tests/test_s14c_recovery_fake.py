"""S1-4c PR B (P-154 wide): after a recovery to the AI, staff can no longer join the old escalation,
whatever the order of the activation and the reset. The worker's real handlers (``build_effects``)
drive the contract fake, which copies the server's reset, closure, join predicate and grant rules.

Refusals are asserted by status and code (the HTTP boundary hides the reason). Case (a): the
activation committed before the recovery. (b): an activation retry that would run after it. (c):
an activation in flight when the recovery happens, in both server orders.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

from receptionist.call_wiring import (
    CurrentSession,
    EscalationMap,
    build_effects,
    settle_escalations,
)
from receptionist.config import ApiCredential
from receptionist.contract import CallOutcome
from receptionist.keepalive import SilenceKeepalive
from tests.call_log_stub import NoCallLog
from tests.contract_fake import FakeSite
from tests.handoff_support import REQUEST_GRANT, STAFF_USER, add_staff, staff_post
from tests.session_support import Call, open_call
from tests.test_call_live import StubSupervisor, Wired, until
from tests.test_contract_fake_call_live import REF_A, escalate_warm

ON = f"live-{REF_A}-1-on"
RESET = "frappe.reset_after_recovery:unanswered"
RESET_METHOD = "handoff.reset_after_recovery"
CLEAR = "frappe.call_live_clear"
MARK_IF_PENDING = "frappe.mark_unanswered_if_pending"
RENOTIFY = "frappe.renotify"


class Logged:
    """The trusted client, with a log of each keyed write ("on", "off", "reset", ...). While
    ``pending_ons`` is set every ``on`` answers ``pending`` (the worker keeps retrying it); an
    ``on`` otherwise waits on ``hang`` when it is set."""

    def __init__(self, real: Any) -> None:
        self._real = real
        self.log: list[str] = []
        self.hang: asyncio.Event | None = None
        self.pending_ons = False

    async def call(self, method: str, params: Any = None, *args: Any, **kwargs: Any) -> Any:
        key = kwargs.get("idempotency_key") or ""
        if key.endswith("-on"):
            name = "on"
        elif key.endswith("-off"):
            name = "off"
        elif key.startswith("unanswered-"):
            name = "unanswered"
        elif key.startswith("renotify-"):
            name = "renotify"
        else:
            name = "reset" if method == RESET_METHOD else method
        self.log.append(name)
        if name == "on" and self.pending_ons:
            return CallOutcome(method=method, status="pending", data={})
        if name == "on" and self.hang is not None:
            await self.hang.wait()
        return await self._real.call(method, params, *args, **kwargs)


def wire(
    call: Call, trusted: Any, supervisor: StubSupervisor, window_ms: int | None = None
) -> tuple[Wired, EscalationMap]:
    escalations = EscalationMap()
    timing: dict[str, Any] = {} if window_ms is None else {"window_ms": window_ms}
    ports = Wired()
    binding: Any = SimpleNamespace(reservation_id="res", call_key=REF_A)
    effects = build_effects(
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
        audit=ports.audit,
        silence=SilenceKeepalive(),
        transcript=None,
        call_log=NoCallLog(),
        trusted=trusted,
        escalations=escalations,
        retry_ms=(1, 2),
        **timing,
    )
    ports.handlers = effects
    return ports, escalations


async def settled(escalations: EscalationMap) -> None:
    """Wait until the worker's reset and unanswered writes have ended (none pending)."""

    def idle() -> bool:
        pending: list[Any] = getattr(escalations, "pending_tasks", lambda: [])()
        return not pending

    await until(idle)


async def join_refused(site: FakeSite, ticket: str) -> dict[str, Any]:
    body = {"ticket_id": ticket, "call_key": REF_A, "n": 1}
    return await staff_post(site, STAFF_USER, REQUEST_GRANT, body)


def _live_on(escalations: EscalationMap) -> bool:
    entry = escalations.current()
    return entry is not None and entry.live_on


async def _activated(call: Call, ports: Wired, escalations: EscalationMap) -> None:
    await ports.effect("frappe.call_live_set")  # T10
    await until(lambda: _live_on(escalations))


async def test_a_committed_activation_is_closed_by_the_recovery_and_cannot_be_joined(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    add_staff(site, STAFF_USER)
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        trusted = Logged(call.trusted)
        supervisor = StubSupervisor()
        ports, escalations = wire(call, trusted, supervisor)
        escalations.record(ticket, 1)  # the gate records the committed warm transfer
        await _activated(call, ports, escalations)
        granted_before = await staff_post(
            site, STAFF_USER, REQUEST_GRANT, {"ticket_id": ticket, "call_key": REF_A, "n": 1}
        )
        assert granted_before["status"] == "ok"  # joinable while the escalation is live
        token = granted_before["data"]["handoff_token"]

        supervisor.close_admissions()  # T31: worker.refuse_admissions
        await ports.effect(RESET)  # T31: frappe.reset_after_recovery:unanswered
        await settled(escalations)

        after = await join_refused(site, ticket)
        # An unanswered reset flags a callback, not a live transfer: policy_refused, not 409.
        assert (after["status"], after.get("code")) == ("rejected", "policy_refused")
        validated = await call.trusted.call("handoff.validate", {"handoff_token": token})
        assert (validated.status, validated.code) == ("rejected", "policy_refused")
    assert "reset" in trusted.log


async def test_no_activation_request_is_sent_after_the_recovery_began(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    add_staff(site, STAFF_USER)
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        trusted = Logged(call.trusted)
        trusted.pending_ons = True  # every -on is unanswered, so the worker keeps retrying it
        supervisor = StubSupervisor()
        ports, escalations = wire(call, trusted, supervisor)
        escalations.record(ticket, 1)  # the gate records the committed warm transfer
        await ports.effect("frappe.call_live_set")
        await until(lambda: trusted.log.count("on") >= 1)
        await asyncio.sleep(0.01)  # the worker's retry would be sent here if it were not stopped
        closed_at = len(trusted.log)
        supervisor.close_admissions()  # T31 begins while the -on is still being retried
        await ports.effect(RESET)
        await settled(escalations)
        await asyncio.sleep(0.02)
        trusted.pending_ons = False
        assert [name for name in trusted.log[closed_at:] if name == "on"] == []  # P-154
        assert "reset" in trusted.log[closed_at:]
        after = await join_refused(site, ticket)
        # An unanswered reset flags a callback, not a live transfer: policy_refused, not 409.
        assert (after["status"], after.get("code")) == ("rejected", "policy_refused")


async def test_an_on_in_flight_that_commits_before_the_reset_is_closed_by_it(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    add_staff(site, STAFF_USER)
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        trusted = Logged(call.trusted)
        supervisor = StubSupervisor()
        ports, escalations = wire(call, trusted, supervisor)
        escalations.record(ticket, 1)  # the gate records the committed warm transfer
        await _activated(call, ports, escalations)  # (c) order 1: -on commits, then reset
        supervisor.close_admissions()
        await ports.effect(RESET)
        await settled(escalations)
        after = await join_refused(site, ticket)
        # An unanswered reset flags a callback, not a live transfer: policy_refused, not 409.
        assert (after["status"], after.get("code")) == ("rejected", "policy_refused")


async def test_an_on_in_flight_when_the_reset_commits_is_refused_and_never_joinable(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    add_staff(site, STAFF_USER)
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        trusted = Logged(call.trusted)
        trusted.hang = asyncio.Event()  # the -on is in flight while the recovery happens
        supervisor = StubSupervisor()
        ports, escalations = wire(call, trusted, supervisor)
        escalations.record(ticket, 1)  # the gate records the committed warm transfer
        await ports.effect("frappe.call_live_set")
        await until(lambda: trusted.log.count("on") >= 1)
        supervisor.close_admissions()
        await ports.effect(RESET)  # (c) order 2: the reset commits first
        await settled(escalations)
        trusted.hang.set()  # the late -on now reaches the server
        await until(lambda: _live_on(escalations) or trusted.log.count("on") >= 1)
        await asyncio.sleep(0.02)
        entry = escalations.current()
        assert entry is not None and entry.live_on is False
        after = await join_refused(site, ticket)
        # An unanswered reset flags a callback, not a live transfer: policy_refused, not 409.
        assert (after["status"], after.get("code")) == ("rejected", "policy_refused")


async def test_while_the_reset_is_unconfirmed_the_escalation_stays_joinable_and_is_audited(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    """The window of an unconfirmed reset (Frappe down at T31): the server still holds the
    escalation live, so a grant can be issued. The reset is retried until its budget ends."""
    add_staff(site, STAFF_USER)
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        trusted = Logged(call.trusted)
        supervisor = StubSupervisor()
        ports, escalations = wire(call, trusted, supervisor, window_ms=20)
        escalations.record(ticket, 1)

        real_call = trusted.call

        async def down(method: str, params: Any = None, *args: Any, **kwargs: Any) -> Any:
            if method != RESET_METHOD:
                return await real_call(method, params, *args, **kwargs)
            trusted.log.append("reset")
            return CallOutcome(method=method, status="pending", data={})

        trusted.call = down  # type: ignore[method-assign]
        await _activated(call, ports, escalations)
        supervisor.close_admissions()
        await ports.effect(RESET)
        # The finalize window closes (20 ms here): the in-flight reset gives up, unconfirmed.
        await settle_escalations(escalations, 20)
        await settled(escalations)
        assert "reset" in trusted.log
        still = await join_refused(site, ticket)
        assert still["status"] == "ok"  # the window: the server has not closed the escalation


async def test_the_clear_still_sends_its_off_after_a_reset_closed_the_entry(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    """P-154, decision 4: closing an entry stops further -on requests only; the -off of an
    activation that was sent is still written by the finalizer's clear."""
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        trusted = Logged(call.trusted)
        supervisor = StubSupervisor()
        ports, escalations = wire(call, trusted, supervisor)
        escalations.record(ticket, 1)
        await _activated(call, ports, escalations)
        supervisor.close_admissions()
        await ports.effect(RESET)
        await settled(escalations)
        await ports.effect(CLEAR)  # the finalizer's clear
        entry = escalations.current()
        assert entry is not None and entry.live_off is True
    assert trusted.log.count("on") == 1 and trusted.log.count("off") == 1


async def test_the_finalizer_mark_is_skipped_once_a_person_has_joined(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        trusted = Logged(call.trusted)
        supervisor = StubSupervisor()
        ports, escalations = wire(call, trusted, supervisor)
        escalations.record(ticket, 1)
        await _activated(call, ports, escalations)
        escalations.observe(["staff.joined"])  # a person joined this escalation
        await ports.effect(MARK_IF_PENDING)
    assert "unanswered" not in trusted.log


async def test_a_renotify_that_is_not_live_is_committed_once_and_never_retried(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    audits: list[str] = []
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        trusted = Logged(call.trusted)
        supervisor = StubSupervisor()
        ports, escalations = wire(call, trusted, supervisor)
        escalations.record(ticket, 1)  # not activated: the re-notify is not live
        await ports.effect(RENOTIFY)
        await settled(escalations)
        await until(lambda: "renotify.skipped" in ports.audits)
        audits.extend(ports.audits)
        await asyncio.sleep(0.02)
    assert trusted.log.count("renotify") == 1
    assert "renotify.skipped" in audits
