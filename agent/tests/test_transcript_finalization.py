"""T3b (S1-8w): the transcript is stored before end_session, with the real CallSupervisor.

The supervisor's own finalizer runs the table's ``frappe.*`` effects in order and retries each one
until it is confirmed (call-state.md section 4). These tests drive the real supervisor over the
``FakePorts`` of the supervisor suite; only the transcript write and the end session are recorded
by the subclass below.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from receptionist import call_contract as cc
from receptionist.call_state import CallStateSettings, Event
from receptionist.contract import CallOutcome, EnvelopeStatus
from receptionist.supervisor import CallSupervisor
from receptionist.transcript import STORE_METHOD, CallTranscript, IssuedCodes, TranscriptWriter
from tests.test_supervisor import CALL_KEY, GUEST, SECOND, FakePorts, settle

BASE = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)


class Script:
    """The fake send: each call returns the next outcome; the requests are kept for the checks."""

    def __init__(self, *outcomes: CallOutcome) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[tuple[str, str]] = []

    async def __call__(self, params: Mapping[str, Any], key: str) -> CallOutcome:
        self.requests.append((json.dumps(params, sort_keys=True), key))
        return self.outcomes.pop(0)


def outcome(status: EnvelopeStatus, code: str | None = None, **kwargs: Any) -> CallOutcome:
    return CallOutcome(method=STORE_METHOD, status=status, code=code, **kwargs)


class TranscriptPorts(FakePorts):
    """The supervisor's fake ports, with the transcript write and the end session recorded."""

    def __init__(self) -> None:
        super().__init__()
        self.writer: TranscriptWriter | None = None
        self.attempts: list[str] = []

    async def effect(self, name: str) -> None:
        if name == "frappe.store_transcript":
            self.attempts.append(name)
            assert self.writer is not None
            await self.writer.store()
            self.effects.append(name)
            return
        if name == "frappe.end_session":
            self.effects.append(name)
            return
        await super().effect(name)


def _call(ports: TranscriptPorts, script: Script) -> tuple[CallSupervisor, CallTranscript]:
    def clock() -> datetime:
        return BASE + timedelta(milliseconds=ports.now)

    holder: dict[str, CallSupervisor] = {}
    transcript = CallTranscript(machine=lambda: holder["sup"].machine, clock=clock)
    ports.writer = TranscriptWriter(
        transcript,
        call_key=CALL_KEY,
        codes=IssuedCodes(),
        chat_context=lambda: "",
        send=script,
        session_started=lambda: True,
        audit=ports.audit,
        clock=clock,
    )
    sup = CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping({}),
        on_transition=transcript.observe,
    )
    holder["sup"] = sup
    return sup, transcript


async def _connect(sup: CallSupervisor, ports: TranscriptPorts) -> None:
    ports.now = 1 * SECOND
    await sup.submit(Event(cc.EVENT_CALL_CONNECTED, 1 * SECOND, sid="g1"))


async def test_the_transcript_is_stored_before_end_session_and_a_503_is_retried_once() -> None:
    ports = TranscriptPorts()
    script = Script(
        outcome("failed", "unavailable", retryable=True, http_status=503),
        outcome("committed"),
    )
    sup, _ = _call(ports, script)
    await _connect(sup, ports)
    ports.now = 2 * SECOND
    await sup.guest_left("g1", "CLIENT_INITIATED")
    await settle()
    assert len(script.requests) == 2
    assert script.requests[0] == script.requests[1]  # the same key and a byte-equal body
    assert {key for _, key in script.requests} == {"transcript-" + CALL_KEY}
    effects = ports.effects
    assert effects.index("frappe.store_transcript") < effects.index("frappe.end_session")
    assert "finalization.retry" in ports.audits and "finalization.write_lost" not in ports.audits
    assert sup.machine.ctx.finalized


async def test_a_never_connected_end_stores_no_transcript() -> None:
    ports = TranscriptPorts()
    script = Script()
    sup, _ = _call(ports, script)
    ports.now = 2 * SECOND
    await sup.guest_left("g1", "CLIENT_INITIATED")  # the guest leaves while still connecting
    await settle()
    assert script.requests == []
    assert "frappe.store_transcript" not in ports.attempts
    assert "frappe.end_session_if_started" in ports.effects
    assert sup.machine.ctx.finalized


async def test_a_session_expiry_refusal_during_finalization_is_not_retried() -> None:
    ports = TranscriptPorts()
    script = Script(outcome("rejected", "session_expired"))
    sup, _ = _call(ports, script)
    await _connect(sup, ports)
    ports.now = 2 * SECOND
    await sup.guest_left("g1", "CLIENT_INITIATED")
    await settle()
    assert len(script.requests) == 1
    assert "finalization.retry" not in ports.audits
    assert "frappe.end_session" in ports.effects
    assert ports.writer is not None and ports.writer.state == "lost"
    assert sup.machine.ctx.finalized
