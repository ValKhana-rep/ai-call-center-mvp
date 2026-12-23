"""S1-4c F1 stop lane: a guard stop with a pending escalation, through the real CallSupervisor.

The scenario is shared: the live lane runs it against the Frappe site, and the normal suite runs it
once against the contract fake (tests/test_s14c_f1_stop_lane_fake.py), so it cannot rot. The
supervisor's ports route the frappe writes to the worker's real handlers and record their order.
The clock is real (monotonic) and the sleeps are real, so the finalization's timers come due.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable, Iterable
from contextlib import AbstractAsyncContextManager
from typing import Any

import httpx2

from receptionist import call_contract as cc
from receptionist import tools
from receptionist.call_state import Refused
from receptionist.call_wiring import EscalationMap
from receptionist.supervisor import CallSupervisor
from receptionist.transcript import STORE_METHOD, CallTranscript, IssuedCodes, TranscriptWriter

from .test_ah04_lane import (
    RECEPTIONIST,
    TRUSTED,
    LaneEnvError,
    _lane_env,
    _load_credentials,
    _open_call,
)
from .test_handoff_lane import SUMMARY
from .test_s14c_unanswered_lane import (
    SET_HEAD,
    RecoveryLedger,
    _handlers,
    _settle,
)

# The end's writes the lane runs, in the order the state machine's row gives them (C16, the
# frappe effects only; the supervisor runs the rest of the row itself).
STOP_ORDER = (
    "frappe.mark_unanswered_if_pending",
    "frappe.call_live_clear",
    "frappe.call_log_end",
    "frappe.store_transcript",
    "frappe.end_session",
)
STOP_CHECKS = (
    "stop.escalated",
    "stop.live_activated",
    "stop.row",
    "stop.order_in_row",
    "stop.order_run",
    "stop.mark_committed",
    "stop.live_cleared",
    "stop.call_log_end_ran",
    "stop.transcript_stored",
    "stop.session_ended",
)


def collapse_repeats(names: Iterable[str]) -> tuple[str, ...]:
    """The order of the writes with a write retried in a row counted once (review round 3, item 5).
    Only consecutive repeats collapse: any other order still differs from the expected one."""
    out: list[str] = []
    for name in names:
        if not out or out[-1] != name:
            out.append(name)
    return tuple(out)


STOP_WINDOW_S = 60  # a hard limit on the whole scenario; the loop yields, so it can fire


class _FlushOnly:
    """The lifecycle the end session flushes: this scenario records no lifecycle events."""

    async def flush(self) -> None:
        return None

    def discard(self) -> None:
        return None


class _Floor:
    """Floor ports that record nothing: this scenario's staff floor is not under test."""

    async def set_permission(self, identity: str, permission: Any) -> None:
        return None

    async def mute(self, identity: str) -> None:
        return None

    def staff_silent(self, identity: str) -> bool:
        return True

    def ai_silent(self) -> bool:
        return True


class _StopPorts:
    """The supervisor's ports: the frappe effects go to the real handlers (the worker's adapter
    routes them the same way), the rest is a no-op. ``run`` keeps every effect name in the order
    the supervisor ran it."""

    def __init__(self, handlers: dict[str, Callable[[str], Any]]) -> None:
        self._handlers = handlers
        # The machine starts at 0 ms: the clock starts near it, or the connect timer is due at once.
        self._started = time.monotonic()
        self.run: list[str] = []
        self._floor = _Floor()

    @property
    def floor(self) -> _Floor:
        return self._floor

    def now_ms(self) -> int:
        return 1_000 + int((time.monotonic() - self._started) * 1000)

    def audit(self, name: str) -> None:
        return None

    async def start_ai_session(self) -> Any:
        raise AssertionError("the stop path starts no AI session")

    async def unpublish_ai_audio(self) -> None:
        return None

    async def revoke_pending_grants(self) -> None:
        return None

    async def remove_participant(self, identity: str, revoke_token_ts_ms: int) -> None:
        return None

    async def delete_room(self) -> None:
        return None

    async def write_metadata(self, payload: bytes) -> None:
        return None

    async def effect(self, name: str) -> None:
        self.run.append(name)
        # Only the frappe writes are routed: the scenario has no usage ledger (ledger.settle).
        if name.startswith("frappe.") and name in self._handlers:
            await self._handlers[name](name)

    async def sleep_ms(self, ms: int) -> None:
        await asyncio.sleep(ms / 1000)  # a real sleep: the loop yields and the timers come due


async def stop_scenario(
    ledger: RecoveryLedger,
    open_call: Callable[[str], AbstractAsyncContextManager[Any]],
    *,
    expected_order: tuple[str, ...] = STOP_ORDER,
) -> None:
    """Run the scenario on the call that ``open_call`` opens for a reference. The checks go to
    ``ledger``; ``expected_order`` is the order the run must show (a test passes a wrong one to
    prove the check can fail)."""
    ref = f"lane-stop-{uuid.uuid4().hex[:12]}"
    async with open_call(ref) as call:
        if not await call.runtime.start():
            ledger.check("stop.escalated", False)
            return
        call.writer.start()  # calls.start_call_log at connect; the end is in the handler
        committed: list[tuple[str, int | None, int | None]] = []
        await tools.escalate(
            call.client,
            tools.KeyLedger(),
            "warm_transfer",
            SUMMARY,
            warm_tickets=set(),
            on_warm_committed=lambda ticket, n, recipients: committed.append(
                (ticket, n, recipients)
            ),
        )
        if len(committed) != 1 or committed[0][1] is None:
            ledger.check("stop.escalated", False)
            return
        ledger.check("stop.escalated", True)
        ticket, n = committed[0][0], committed[0][1]
        escalations = EscalationMap()
        escalations.record(ticket, n)
        tasks: set[Any] = set()
        supervisors: list[CallSupervisor] = []
        transcript = CallTranscript(machine=lambda: supervisors[0].machine)
        transcript_writer = TranscriptWriter(
            transcript,
            call_key=f"acc-call-{ref}",  # the server takes transcript keys with this prefix
            codes=IssuedCodes(),
            chat_context=lambda: "",
            # One attempt per send: the transcript finalizer owns the retries.
            send=lambda params, key: call.trusted.call(
                STORE_METHOD, dict(params), idempotency_key=key, max_attempts=1
            ),
            session_started=lambda: call.runtime.state != "new",
            audit=lambda _name: None,
        )
        handlers = _handlers(
            ref,
            call.trusted,
            escalations,
            tasks,
            {"open": True},
            call_log=call.writer,
            runtime=call.runtime,
            lifecycle=_FlushOnly(),
            transcript=transcript_writer,
        )
        await handlers[SET_HEAD](SET_HEAD)  # the escalation is live: T10's activation
        await _settle(tasks)
        entry = escalations.current()
        ledger.check("stop.live_activated", entry is not None and entry.live_on is True)

        # The real supervisor drives the state machine: the call connects, asks for a person
        # (nobody joins), and the spend guard stops it. Its own finalization runs the writes.
        ports = _StopPorts(handlers)
        transitions: list[Any] = []

        def on_transition(event: Any, result: Any) -> None:
            transcript.observe(event, result)
            transitions.append(result)

        supervisor = CallSupervisor(
            ports, call_key=ref, guest_identity="lane-guest", on_transition=on_transition
        )
        supervisors.append(supervisor)
        await supervisor.submit(supervisor.event(cc.EVENT_CALL_CONNECTED, sid="g1"))
        await supervisor.submit(supervisor.event(cc.EVENT_AI_ESCALATE, live=True, recipients=2))
        stop = await supervisor.submit(supervisor.event(cc.EVENT_SPEND_STOP))
        await asyncio.wait_for(supervisor.done.wait(), timeout=STOP_WINDOW_S)
        await _settle(tasks)

        machine = supervisor.machine
        ended_row = next((t for t in transitions if getattr(t, "row_id", None) == "C16"), None)
        ledger.check(
            "stop.row",
            not isinstance(stop, Refused)
            and ended_row is not None
            and machine.ctx.end_reason == "max_duration"
            and machine.ended,
        )
        if ended_row is None or isinstance(stop, Refused):
            return
        row_order = tuple(name for name in ended_row.effects if name in STOP_ORDER)
        ledger.check("stop.order_in_row", row_order == STOP_ORDER)

        # The order the supervisor ran the frappe writes in, read from the ports (names only).
        run = collapse_repeats(name for name in ports.run if name in STOP_ORDER)
        ledger.check("stop.order_run", run == expected_order)
        entry = escalations.current()
        ledger.check("stop.mark_committed", entry is not None and entry.marked is True)
        ledger.check("stop.live_cleared", entry is not None and entry.live_off is True)
        ledger.check(
            "stop.call_log_end_ran",
            "frappe.call_log_end" in run and call.writer.state == "ended",
        )
        ledger.check(
            "stop.transcript_stored",
            "frappe.store_transcript" in run and transcript_writer.state == "stored",
        )
        ledger.check("stop.session_ended", call.runtime.state == "ended")


async def _run_stop(ledger: RecoveryLedger, frappe_url: str, creds: dict[str, Any]) -> None:
    inner = httpx2.AsyncHTTPTransport()
    try:
        await stop_scenario(
            ledger,
            lambda ref: _open_call(frappe_url, creds[RECEPTIONIST], creds[TRUSTED], inner, ref),
        )
    finally:
        await inner.aclose()


async def test_a_guard_stop_with_a_pending_escalation_ends_in_row_order(
    lane_record: Callable[[Any], None],
) -> None:
    ledger = RecoveryLedger()
    lane_record(ledger.results)
    try:
        env = _lane_env()
        creds = _load_credentials(env.creds_file)
        await _run_stop(ledger, env.frappe_url, creds)
    except LaneEnvError as exc:
        raise AssertionError(f"stop lane environment: {exc}") from None
    except Exception as exc:
        # The exception class only: messages can carry values from the server.
        raise AssertionError(f"stop lane stopped ({type(exc).__name__})") from None
    failed = ledger.failures(STOP_CHECKS)
    if failed:
        raise AssertionError(f"stop lane FAIL (checks not passed: {', '.join(failed)})")
