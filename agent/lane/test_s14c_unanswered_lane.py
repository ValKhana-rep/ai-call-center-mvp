"""ACC verification lane: a recovery to the AI after a warm transfer (S1-4c PR B), over
the real Frappe site. It runs in the same non-required acc-lane job as the handoff lane (PR A) with
the same site, credentials and environment, and it never skips.

No audio and no room. The worker's real effect handlers (``build_effects``) run against the real
server, with a supervisor stub whose admissions the test closes as T31 does. The scenario: a live
escalation with a staff grant issued before the recovery; the unanswered reset and the unanswered
mark; then the read back. Every check records only its id and a boolean. No key, token, ticket
name or call key is printed.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, cast

import httpx2
from tests.call_log_stub import NoCallLog

from receptionist import tools
from receptionist.call_wiring import CurrentSession, EscalationMap, build_effects
from receptionist.keepalive import SilenceKeepalive

from .test_ah04_lane import (
    ADMIN,
    RECEPTIONIST,
    TRUSTED,
    LaneEnvError,
    _Admin,
    _lane_env,
    _load_credentials,
    _open_call,
)
from .test_handoff_lane import (
    EPOCH,
    SUMMARY,
    _data,
    _Staff,
    _staff_credential,
)

RESET_HEAD = "frappe.reset_after_recovery"
MARK_HEAD = "frappe.mark_unanswered"
SET_HEAD = "frappe.call_live_set"
REQUIRED_CHECKS = (
    "ask.committed",
    "live.committed",
    "grant.issued_before_recovery",
    "recovery.reset_committed",
    "recovery.callback_saved",
    "join.not_offered_after_recovery",
    "grant.refused_after_recovery",
    "grant.revoked_before_recovery",
    "callback.requested",
    "callback.one_todo",
    "mark.committed",
    "replay.no_second_todo",
)


@dataclass
class RecoveryLedger:
    """The lane's checks: ids and booleans only, in the order they ran."""

    results: dict[str, bool] = field(default_factory=dict)

    def check(self, check_id: str, ok: bool) -> None:
        self.results[check_id] = bool(ok)

    def failures(self, required: tuple[str, ...] = REQUIRED_CHECKS) -> list[str]:
        return [name for name in required if self.results.get(name) is not True]


def _handlers(
    call_key: str,
    trusted: Any,
    escalations: EscalationMap,
    tasks: set[asyncio.Task[Any]],
    admitting: dict[str, bool],
    *,
    call_log: Any = None,
    runtime: Any = None,
    lifecycle: Any = None,
    transcript: Any = None,
) -> dict[str, Callable[[str], Any]]:
    """The worker's real handlers for this call. The supervisor reports the T10 epoch as written and
    reads ``admitting`` (False once the recovery has begun), as the real supervisor does. The call
    log, runtime and lifecycle are the call's own objects when a scenario ends the call (the
    default is no call log and no runtime)."""

    async def metadata_written(epoch: int, timeout_ms: int) -> bool:
        del epoch, timeout_ms
        return True

    async def flush_metadata(timeout_ms: int) -> bool:
        del timeout_ms
        return True

    supervisor = SimpleNamespace(
        machine=SimpleNamespace(ctx=SimpleNamespace(epoch=EPOCH, end_reason=None), ended=False),
        metadata_written=metadata_written,
        flush_metadata=flush_metadata,
        admitting=lambda: admitting["open"],
    )

    async def silent(_name: str) -> None:
        return None

    return build_effects(
        hold=SimpleNamespace(hold=lambda: None, release=lambda: None),
        speaker=silent,
        current=CurrentSession(lambda: None),
        supervisor=supervisor,
        usage_ledger=None,
        binder=None,
        binding=cast(Any, SimpleNamespace(reservation_id="lane", call_key=call_key)),
        lifecycle=cast(Any, lifecycle),
        runtime=runtime,
        end_flush_ms=0,
        audit=lambda _name: None,
        silence=SilenceKeepalive(),
        transcript=transcript,
        call_log=call_log if call_log is not None else NoCallLog(),
        trusted=trusted,
        escalations=escalations,
        tasks=tasks,
    )


async def _settle(tasks: set[asyncio.Task[Any]]) -> None:
    if tasks:
        await asyncio.wait(tasks, timeout=30)


async def _run(ledger: RecoveryLedger, frappe_url: str, creds: dict[str, Any], staff: Any) -> None:
    ref = f"lane-recovery-{uuid.uuid4().hex[:12]}"
    inner = httpx2.AsyncHTTPTransport()
    try:
        async with httpx2.AsyncClient(
            base_url=frappe_url,
            timeout=httpx2.Timeout(30.0),
            follow_redirects=False,
            trust_env=False,
        ) as http:
            admin = _Admin(http, creds[ADMIN])
            staff_http = _Staff(http, staff)
            async with _open_call(
                frappe_url, creds[RECEPTIONIST], creds[TRUSTED], inner, ref
            ) as call:
                if not await call.runtime.start():
                    ledger.check("ask.committed", False)
                    return
                call.writer.start()  # calls.start_call_log at connect; the end is in _open_call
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
                    ledger.check("ask.committed", False)
                    return
                ledger.check("ask.committed", True)
                ticket, n_value = committed[0][0], committed[0][1]
                if n_value is None:
                    ledger.check("ask.committed", False)
                    return
                n = n_value
                escalations = EscalationMap()
                escalations.record(ticket, n)
                admitting = {"open": True}
                tasks: set[asyncio.Task[Any]] = set()
                handlers = _handlers(ref, call.trusted, escalations, tasks, admitting)

                # 1. The escalation is activated (T10), and a staff member takes a grant before the
                # recovery. The grant is the one that must stop working.
                await handlers[SET_HEAD](SET_HEAD)
                await _settle(tasks)
                entry = escalations.current()
                ledger.check("live.committed", entry is not None and entry.live_on is True)
                before = await staff_http.request_grant(ticket, ref, n)
                token = str(_data(before).get("handoff_token") or "")
                ledger.check("grant.issued_before_recovery", bool(token))
                if not token:
                    return

                # 2. T31: admissions close, then the worker's unanswered reset and mark run.
                admitting["open"] = False
                await handlers[RESET_HEAD](f"{RESET_HEAD}:unanswered")
                await _settle(tasks)
                ledger.check(
                    "recovery.reset_committed",
                    entry is not None and entry.reset_task is not None and entry.reset_task.done(),
                )
                ledger.check("recovery.callback_saved", entry is not None and entry.callback_saved)
                view = await staff_http.join_view(ticket)
                ledger.check(
                    "join.not_offered_after_recovery",
                    view.get("http_status") == 404 and view.get("code") == "not_found",
                )
                refused = await staff_http.request_grant(ticket, ref, n)
                ledger.check(
                    "grant.refused_after_recovery",
                    refused.get("http_status") == 403 and refused.get("code") == "policy_refused",
                )
                validated = await call.trusted.call("handoff.validate", {"handoff_token": token})
                ledger.check(
                    "grant.revoked_before_recovery",
                    (validated.status, validated.code) == ("rejected", "policy_refused"),
                )
                await handlers[MARK_HEAD](f"{MARK_HEAD}")
                await _settle(tasks)
                ledger.check("mark.committed", entry is not None and entry.marked is True)

                rows = await admin.rows(
                    "HD Ticket",
                    [["name", "=", ticket]],
                    ["ai_handoff_status", "ai_handoff_type"],
                )
                ledger.check(
                    "callback.requested",
                    len(rows) == 1
                    and rows[0].get("ai_handoff_status") == "requested"
                    and rows[0].get("ai_handoff_type") == "callback",
                )
                todos = await admin.rows(
                    "ToDo",
                    [
                        ["reference_type", "=", "HD Ticket"],
                        ["reference_name", "=", ticket],
                        ["status", "=", "Open"],
                    ],
                    ["name"],
                )
                ledger.check("callback.one_todo", len(todos) == 1)

                # 3. A replay of the same reset changes nothing and adds no second ToDo.
                await call.trusted.call(
                    "handoff.reset_after_recovery",
                    {"ticket_id": ticket, "n": n, "reason": "unanswered"},
                    idempotency_key=f"reset-{ref}-{n}",
                )
                todos = await admin.rows(
                    "ToDo",
                    [
                        ["reference_type", "=", "HD Ticket"],
                        ["reference_name", "=", ticket],
                        ["status", "=", "Open"],
                    ],
                    ["name"],
                )
                ledger.check("replay.no_second_todo", len(todos) == 1)
    finally:
        await inner.aclose()


async def test_recovery_after_an_unanswered_escalation_over_the_real_frappe_site(
    lane_record: Callable[[Any], None],
) -> None:
    ledger = RecoveryLedger()
    lane_record(ledger.results)
    try:
        env = _lane_env()
        creds = _load_credentials(env.creds_file)
        staff = _staff_credential(env.creds_file)  # LaneEnvError when the staff user is missing
        await _run(ledger, env.frappe_url, creds, staff)
    except LaneEnvError as exc:
        raise AssertionError(f"recovery lane environment: {exc}") from None
    except Exception as exc:
        # The exception class only: messages can carry values from the server.
        raise AssertionError(f"recovery lane stopped ({type(exc).__name__})") from None
    failed = ledger.failures()
    if failed:
        raise AssertionError(f"recovery lane FAIL (checks not passed: {', '.join(failed)})")


# --- a second reason group on the real site: a reset that clears the pending status -------------

CLEARED_CHECKS = (
    "staff_left.escalated",
    "staff_left.grant_before",
    "staff_left.reset_committed",
    "staff_left.grant_refused",
    "staff_left.no_new_grant_row",
    "staff_left.status_cleared",
)


async def _run_cleared(
    ledger: RecoveryLedger, frappe_url: str, creds: dict[str, Any], staff: Any
) -> None:
    """A staff member left (``staff_left``): the reset clears the pending status, so the server's
    request_grant answers 404 ``not_found`` (no pending handoff) and writes no grant row."""
    reason = "staff_left"
    ref = f"lane-cleared-{uuid.uuid4().hex[:12]}"
    inner = httpx2.AsyncHTTPTransport()
    try:
        async with httpx2.AsyncClient(
            base_url=frappe_url,
            timeout=httpx2.Timeout(30.0),
            follow_redirects=False,
            trust_env=False,
        ) as http:
            admin = _Admin(http, creds[ADMIN])
            staff_http = _Staff(http, staff)
            async with _open_call(
                frappe_url, creds[RECEPTIONIST], creds[TRUSTED], inner, ref
            ) as call:
                if not await call.runtime.start():
                    ledger.check(f"{reason}.escalated", False)
                    return
                call.writer.start()  # calls.start_call_log at connect; the end is in _open_call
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
                    ledger.check(f"{reason}.escalated", False)
                    return
                ledger.check(f"{reason}.escalated", True)
                ticket, n = committed[0][0], committed[0][1]
                escalations = EscalationMap()
                escalations.record(ticket, n)
                admitting = {"open": True}
                tasks: set[asyncio.Task[Any]] = set()
                handlers = _handlers(ref, call.trusted, escalations, tasks, admitting)
                await handlers[SET_HEAD](SET_HEAD)
                await _settle(tasks)
                before = await staff_http.request_grant(ticket, ref, n)
                if not str(_data(before).get("handoff_token") or ""):
                    ledger.check(f"{reason}.grant_before", False)
                    return
                ledger.check(f"{reason}.grant_before", True)
                grants_before = await admin.rows(
                    "AI Handoff Grant", [["ticket", "=", ticket]], ["name"]
                )
                admitting["open"] = False
                await handlers[RESET_HEAD](f"{RESET_HEAD}:{reason}")
                await _settle(tasks)
                entry = escalations.current()
                ledger.check(
                    f"{reason}.reset_committed",
                    entry is not None and entry.reset_task is not None and entry.reset_task.done(),
                )
                refused = await staff_http.request_grant(ticket, ref, n)
                ledger.check(
                    f"{reason}.grant_refused",
                    refused.get("http_status") == 404 and refused.get("code") == "not_found",
                )
                grants_after = await admin.rows(
                    "AI Handoff Grant", [["ticket", "=", ticket]], ["name"]
                )
                ledger.check(f"{reason}.no_new_grant_row", len(grants_after) == len(grants_before))
                rows = await admin.rows("HD Ticket", [["name", "=", ticket]], ["ai_handoff_status"])
                ledger.check(
                    f"{reason}.status_cleared",
                    len(rows) == 1 and not rows[0].get("ai_handoff_status"),
                )
    finally:
        await inner.aclose()


async def test_recovery_after_a_staff_left_reset_over_the_real_frappe_site(
    lane_record: Callable[[Any], None],
) -> None:
    ledger = RecoveryLedger()
    lane_record(ledger.results)
    try:
        env = _lane_env()
        creds = _load_credentials(env.creds_file)
        staff = _staff_credential(env.creds_file)
        await _run_cleared(ledger, env.frappe_url, creds, staff)
    except LaneEnvError as exc:
        raise AssertionError(f"recovery lane environment: {exc}") from None
    except Exception as exc:
        raise AssertionError(f"recovery lane stopped ({type(exc).__name__})") from None
    failed = ledger.failures(CLEARED_CHECKS)
    if failed:
        raise AssertionError(f"recovery lane FAIL (checks not passed: {', '.join(failed)})")
