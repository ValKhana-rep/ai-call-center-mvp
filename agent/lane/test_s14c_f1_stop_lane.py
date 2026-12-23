"""ACC verification lane: a guard stop with a pending escalation (S1-4c F1), over the real Frappe
site. It runs in the same non-required acc-lane job as the other lanes (``pytest lane``), with the
same site, credentials and environment, and it never skips.

The scenario: a live warm transfer is activated (T10 and its ``calls.set_call_live``), nobody
joins, and the spend guard stops the call. The state machine's own row for the stop (C16, read from
the contract table, not written here) gives the ordered effects of the end. The four writes that
the lane runs in that order are the unanswered mark, the live clear, the call log end and the end
session. Each one is the worker's real handler (``build_effects``) against the real server.

No audio and no room. Every check records only its id and a boolean. No key, token, ticket name or
call key is printed. It cannot run on a laptop: it needs the lane environment.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx2

from receptionist import call_contract as cc
from receptionist import tools
from receptionist.call_state import Refused
from receptionist.call_wiring import EscalationMap
from receptionist.supervisor import CallSupervisor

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

# The end's writes the lane runs, in the order the state machine's row gives them (C16).
STOP_ORDER = (
    "frappe.mark_unanswered_if_pending",
    "frappe.call_live_clear",
    "frappe.call_log_end",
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
    "stop.session_ended",
)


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
    routes them the same way), the rest is a no-op. ``run`` keeps the effect names in the order
    the supervisor ran them."""

    def __init__(self, handlers: dict[str, Any], clock: list[int]) -> None:
        self._handlers = handlers
        self._clock = clock
        self.run: list[str] = []
        self._floor = _Floor()

    @property
    def floor(self) -> _Floor:
        return self._floor

    def now_ms(self) -> int:
        return self._clock[0]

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
        if name in self._handlers:
            await self._handlers[name](name)

    async def sleep_ms(self, ms: int) -> None:
        return None


async def _run_stop(ledger: RecoveryLedger, frappe_url: str, creds: dict[str, Any]) -> None:
    ref = f"lane-stop-{uuid.uuid4().hex[:12]}"
    inner = httpx2.AsyncHTTPTransport()
    try:
        # One call on the real site; the scenario reads nothing back.
        async with _open_call(frappe_url, creds[RECEPTIONIST], creds[TRUSTED], inner, ref) as call:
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
            handlers = _handlers(
                ref,
                call.trusted,
                escalations,
                tasks,
                {"open": True},
                call_log=call.writer,
                runtime=call.runtime,
                lifecycle=_FlushOnly(),
            )
            await handlers[SET_HEAD](SET_HEAD)  # the escalation is live: T10's activation
            await _settle(tasks)
            entry = escalations.current()
            ledger.check("stop.live_activated", entry is not None and entry.live_on is True)

            # The real supervisor drives the state machine: the call connects, asks for a person
            # (nobody joins), and the spend guard stops it. Its own finalization runs the writes.
            clock = [1_000]
            ports = _StopPorts(handlers, clock)
            transitions: list[Any] = []
            supervisor = CallSupervisor(
                ports,
                call_key=ref,
                guest_identity="lane-guest",
                on_transition=lambda _event, result: transitions.append(result),
            )
            await supervisor.submit(supervisor.event(cc.EVENT_CALL_CONNECTED, sid="g1"))
            clock[0] = 10_000
            await supervisor.submit(supervisor.event(cc.EVENT_AI_ESCALATE, live=True, recipients=2))
            clock[0] = 20_000
            stop = await supervisor.submit(supervisor.event(cc.EVENT_SPEND_STOP))
            await asyncio.wait_for(supervisor.done.wait(), timeout=60)
            await _settle(tasks)

            machine = supervisor.machine
            ended_row = transitions[-1] if transitions else None
            ledger.check(
                "stop.row",
                not isinstance(stop, Refused)
                and ended_row is not None
                and ended_row.row_id == "C16"
                and machine.ctx.end_reason == "max_duration"
                and machine.ended,
            )
            if ended_row is None or isinstance(stop, Refused):
                return
            row_order = tuple(name for name in ended_row.effects if name in STOP_ORDER)
            ledger.check("stop.order_in_row", row_order == STOP_ORDER)

            # The order the supervisor ran the frappe writes in, read from the ports (names only).
            run = tuple(name for name in ports.run if name in STOP_ORDER)
            ledger.check("stop.order_run", run == STOP_ORDER)
            entry = escalations.current()
            ledger.check("stop.mark_committed", entry is not None and entry.marked is True)
            ledger.check("stop.live_cleared", entry is not None and entry.live_off is True)
            ledger.check(
                "stop.call_log_end_ran",
                "frappe.call_log_end" in run and call.writer.state == "ended",
            )
            ledger.check("stop.session_ended", call.runtime.state == "ended")
    finally:
        await inner.aclose()


async def test_a_guard_stop_with_a_pending_escalation_ends_in_row_order() -> None:
    ledger = RecoveryLedger()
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
