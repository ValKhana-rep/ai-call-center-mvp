"""S1-4c PR C review B3: the call log's ended_at is the instant of the transition into ``ended``
(the transcript's own end instant), not the time of the first end attempt. The real CallSupervisor
finalizer retries the call log end for three minutes (the frappe outage of FakePorts) before it
is confirmed; the sent end time must still be the true end."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from receptionist import call_contract as cc
from receptionist.call_log import CallLogWriter
from receptionist.call_state import CallStateSettings, Event
from receptionist.contract import CallOutcome
from receptionist.session_runtime import FrozenOutcome
from receptionist.supervisor import CallSupervisor
from receptionist.transcript import CallTranscript
from tests.test_supervisor import CALL_KEY, GUEST, SECOND, FakePorts, settle

BASE = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
OUTAGE_MS = 3 * 60 * SECOND  # the frappe outage the finalizer retries through


class OutagePorts(FakePorts):
    """The supervisor's fake ports. ``frappe.call_log_end`` runs the real writer; a frappe outage
    lasts until ``frappe_down_until`` (the fake clock moves on while the finalizer waits)."""

    def __init__(self) -> None:
        super().__init__()
        self.writer: CallLogWriter | None = None

    async def effect(self, name: str) -> None:
        if name == "frappe.call_log_end":
            assert self.writer is not None
            await self.writer.end(disconnected=False)  # raises while uncertain: the finalizer retries
            self.effects.append(name)
            return
        await super().effect(name)


class OutageTrusted:
    """The writer's client: every call fails until the outage is over (the fake clock)."""

    def __init__(self, ports: OutagePorts) -> None:
        self._ports = ports
        self.sent: list[tuple[str, dict[str, Any], str | None]] = []
        self.session = SimpleNamespace(ended=False)

    async def call(
        self, method: str, params: dict[str, Any], *, idempotency_key: str, max_attempts: int
    ) -> CallOutcome:
        self.sent.append((method, dict(params), idempotency_key))
        if False:  # the log itself is reachable; the outage is in the effects before it
            raise RuntimeError("synthetic: frappe unreachable")
        return CallOutcome(method=method, status="committed", data={"call_log_id": "x"})


def _runtime() -> Any:
    class Runtime:
        state = "active"
        evidence = SimpleNamespace(tickets=[])

        def freeze_outcome(self, *, disconnected: bool) -> FrozenOutcome:
            return FrozenOutcome("resolved_by_ai", "AI receptionist call (synthetic).")

    return Runtime()


async def test_the_call_log_end_time_is_the_transition_into_ended_not_the_retried_attempt() -> None:
    ports = OutagePorts()
    clock = lambda: BASE + timedelta(milliseconds=ports.now)  # noqa: E731
    holder: dict[str, CallSupervisor] = {}
    transcript = CallTranscript(machine=lambda: holder["sup"].machine, clock=clock)
    trusted = OutageTrusted(ports)
    writer = CallLogWriter(
        trusted,  # type: ignore[arg-type]
        _runtime(),
        call_key=CALL_KEY,
        clock=clock,
        end_reason=lambda: "guest_hangup",
        ended_at=lambda: transcript.ended_at,
    )
    ports.writer = writer
    sup = CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping({"finalize_window_ms": 15 * 60 * 1000}),
        on_transition=transcript.observe,
    )
    holder["sup"] = sup
    ports.frappe_down_until = OUTAGE_MS  # call_live_clear and the other effects before the log wait
    ports.now = 1 * SECOND
    await sup.submit(Event(cc.EVENT_CALL_CONNECTED, 1 * SECOND, sid="g1"))
    writer.start()
    await settle()
    ports.now = 2 * SECOND
    await sup.guest_left("g1", "CLIENT_INITIATED")  # the transition into ended
    for _ in range(600):  # the writer waits in real time for its own start (up to START_WAIT_S)
        if "frappe.call_log_end" in ports.effects:
            break
        await asyncio.sleep(0.02)
    assert "frappe.call_log_end" in ports.effects
    assert ports.now >= OUTAGE_MS  # the finalizer really waited out the outage
    transition = transcript.ended_at
    assert transition is not None and transition == BASE + timedelta(seconds=2)
    ends = [params for method, params, _ in trusted.sent if method == "calls.end_call_log"]
    assert len(ends) >= 1
    assert ends[-1]["ended_at"] == transition.isoformat()  # the true end, not the last attempt
    assert len({params["ended_at"] for params in ends}) == 1  # one body, however many sends
    assert writer.state == "ended"


def test_without_a_transition_the_clock_is_only_the_fallback() -> None:
    now = {"t": BASE}
    trusted = OutageTrusted(OutagePorts())
    writer = CallLogWriter(
        trusted,  # type: ignore[arg-type]
        _runtime(),
        call_key=CALL_KEY,
        clock=lambda: now["t"],
    )
    writer._connected_at = BASE  # connected, and no transition was observed (shutdown path)
    writer._state = "pending"
    now["t"] = BASE + timedelta(minutes=1)
    body = writer._build(disconnected=False)
    assert body["ended_at"] == (BASE + timedelta(minutes=1)).isoformat()
