"""ACC verification lane: the handoff ask -> live -> claim -> complete against the real Frappe site
(S1-4c PR A). It runs in the same non-required acc-lane CI job and with the same site, credentials
and environment as the AH-04 lane (test_ah04_lane.py), and it never skips.

No audio and no room: the worker's real effect handlers (``frappe.call_live_set`` and
``frappe.call_live_clear`` from ``build_effects``) run against the real server, with a stub
supervisor that reports the T10 metadata epoch as written. The staff principal is the lane's own
test-only Helpdesk agent in Front Desk (acc-lane.yml). Every check records only its id and a
boolean; no key, token, ticket name or call key is printed.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx2
from tests.call_log_stub import NoCallLog

from receptionist import hold_capability as hc
from receptionist import tools
from receptionist.call_wiring import CurrentSession, EscalationMap, build_effects
from receptionist.config import ApiCredential
from receptionist.hold_capability import LiveBinding
from receptionist.keepalive import SilenceKeepalive
from receptionist.secrets import Secret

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

STAFF = "staff_agent"
JOIN_VIEW = "/api/method/ai_call_center.api.call_panel.join_view"
REQUEST_GRANT = "/api/method/ai_call_center.api.handoff.request_grant"
ISSUE_CAPABILITY = "/api/method/ai_call_center.api.call_panel.issue_capability"
SET_LIVE = "calls.set_call_live"
SET_HEAD = "frappe.call_live_set"
CLEAR_HEAD = "frappe.call_live_clear"
EPOCH = 1  # the stub supervisor's T10 metadata epoch (the server accepts 1..1000000)
SUMMARY = "Lane check: the caller asks for a person"

# Every check the lane must record and pass. A missing check is a failure, never a skip.
REQUIRED_CHECKS = (
    "ask.committed",
    "join.preparing",
    "grant.conflict_before_live",
    "live.committed",
    "join.waiting",
    "grant.issued",
    "validate.ok",
    "complete.committed",
    "ticket.transferred",
    "clear.committed",
    "late_on.escalation_closed",
    "capability.issued",
    "capability.verified",
    "capability.replayed",
)


@dataclass
class HandoffLedger:
    """The lane's checks: ids and booleans only, in the order they ran."""

    results: dict[str, bool] = field(default_factory=dict)

    def check(self, check_id: str, ok: bool) -> None:
        self.results[check_id] = bool(ok)

    def failures(self) -> list[str]:
        return [name for name in REQUIRED_CHECKS if self.results.get(name) is not True]


def _staff_credential(path: Path) -> ApiCredential:
    """The lane's staff principal from the credentials file. Its values are never printed."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    entry = raw.get(STAFF) if isinstance(raw, dict) else None
    if not isinstance(entry, dict) or not all(
        isinstance(entry.get(k), str) and entry[k] for k in ("user", "api_key", "api_secret")
    ):
        raise LaneEnvError("the credentials for the staff principal are missing")
    return ApiCredential(
        principal=entry["user"],
        api_key=Secret(entry["api_key"]),
        api_secret=Secret(entry["api_secret"]),
    )


class _Staff:
    """A staff user's own HTTP calls (their API key, no AI session), as the Desk makes them."""

    def __init__(self, http: httpx2.AsyncClient, credential: ApiCredential) -> None:
        self._http = http
        self._credential = credential

    def _headers(self) -> dict[str, str]:
        return {"Authorization": self._credential.authorization()}

    async def join_view(self, ticket: str) -> dict[str, Any]:
        response = await self._http.get(
            JOIN_VIEW, params={"ticket_id": ticket}, headers=self._headers()
        )
        return _envelope(response)

    async def request_grant(self, ticket: str, call_key: str, n: int) -> dict[str, Any]:
        body = {"ticket_id": ticket, "call_key": call_key, "n": n}
        response = await self._http.post(REQUEST_GRANT, json=body, headers=self._headers())
        return _envelope(response)

    async def issue_capability(self, ticket: str, action: str, epoch: int) -> dict[str, Any]:
        body = {"ticket_id": ticket, "action": action, "epoch": epoch}
        response = await self._http.post(ISSUE_CAPABILITY, json=body, headers=self._headers())
        return _envelope(response)


def _envelope(response: httpx2.Response) -> dict[str, Any]:
    """The Frappe ``message`` of a method answer, with the HTTP status added. Errors carry only
    ``status`` and ``code`` (the refusal reason is never in the body, boundary.py)."""
    message = response.json().get("message")
    body: dict[str, Any] = dict(message) if isinstance(message, dict) else {}
    body["http_status"] = response.status_code
    return body


def _data(envelope: dict[str, Any]) -> dict[str, Any]:
    data = envelope.get("data")
    return data if isinstance(data, dict) else {}


def _join_call(envelope: dict[str, Any]) -> dict[str, Any]:
    """The ``call`` block of ``call_panel.join_view`` (an ok answer wraps it in ``data``)."""
    call = _data(envelope).get("call")
    return call if isinstance(call, dict) else {}


def _worker_effects(
    call_key: str, trusted: Any, escalations: EscalationMap, tasks: set[asyncio.Task[Any]]
) -> dict[str, Callable[[str], Any]]:
    """The worker's real effect handlers for this call. The room, the audio and the supervisor are
    stubs: the supervisor reports the T10 epoch as written at once and is never ended."""

    async def metadata_written(epoch: int, timeout_ms: int) -> bool:
        del epoch, timeout_ms
        return True

    supervisor = SimpleNamespace(
        machine=SimpleNamespace(ctx=SimpleNamespace(epoch=EPOCH, end_reason=None), ended=False),
        metadata_written=metadata_written,
        admitting=lambda: True,  # no recovery in this lane scenario (S1-4c PR B adds its own)
    )

    async def silent(_name: str) -> None:
        return None

    handlers = build_effects(
        hold=SimpleNamespace(hold=lambda: None, release=lambda: None),
        speaker=silent,
        current=CurrentSession(lambda: None),
        supervisor=supervisor,
        usage_ledger=None,
        binder=None,
        binding=cast(Any, SimpleNamespace(reservation_id="lane", call_key=call_key)),
        lifecycle=cast(Any, None),
        runtime=None,
        end_flush_ms=0,
        audit=lambda _name: None,
        silence=SilenceKeepalive(),
        transcript=None,
        call_log=NoCallLog(),
        trusted=trusted,
        escalations=escalations,
        tasks=tasks,
    )
    return handlers


async def _run(
    ledger: HandoffLedger, frappe_url: str, creds: dict[str, ApiCredential], staff: ApiCredential
) -> None:
    # The call key is the LiveKit room name, in the contract form acc-call-<ulid> (tokens.md 1).
    # A made-up room of that form; the site signs only that form (call_panel.issue_capability).
    ref = "acc-call-" + uuid.uuid4().hex[:26]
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
                # 1. The receptionist asks for a person (the model's tool path, `tools.escalate`).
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
                ticket, n, _recipients = committed[0][0], int(committed[0][1]), committed[0][2]
                escalations = EscalationMap()
                escalations.record(ticket, n)  # the gate's record, from the trusted result only

                # 2. Before activation: the call is preparing, and a staff grant is refused (409).
                view = await staff_http.join_view(ticket)
                call_view = _join_call(view)
                ledger.check(
                    "join.preparing",
                    call_view.get("phase") == "preparing"
                    and call_view.get("call_key") == ref
                    and call_view.get("n") == n,
                )
                refused = await staff_http.request_grant(ticket, ref, n)
                ledger.check(
                    "grant.conflict_before_live",
                    refused.get("http_status") == 409 and refused.get("code") == "conflict",
                )

                # 3. The worker's real handler activates the escalation (T10).
                tasks: set[asyncio.Task[Any]] = set()
                handlers = _worker_effects(ref, call.trusted, escalations, tasks)
                await handlers[SET_HEAD](SET_HEAD)
                if tasks:
                    await asyncio.wait(tasks, timeout=30)
                entry = escalations.current()
                ledger.check("live.committed", entry is not None and entry.live_on is True)
                view = await staff_http.join_view(ticket)
                call_view = _join_call(view)
                ledger.check(
                    "join.waiting",
                    call_view.get("phase") == "waiting"
                    and call_view.get("call_key") == ref
                    and call_view.get("n") == n,
                )

                # 4. Staff join, the runtime validates and completes the handoff.
                granted = await staff_http.request_grant(ticket, ref, n)
                token = str(_data(granted).get("handoff_token") or "")
                ledger.check("grant.issued", granted.get("http_status") == 200 and bool(token))
                if not token:
                    return
                validated = await call.trusted.call("handoff.validate", {"handoff_token": token})
                ledger.check("validate.ok", validated.succeeded)
                completed = await call.trusted.call(
                    "handoff.complete",
                    {"handoff_token": token, "participant_identity": staff.principal},
                    idempotency_key=f"lane-complete-{ref}",
                )
                ledger.check("complete.committed", completed.succeeded)
                rows = await admin.rows("HD Ticket", [["name", "=", ticket]], ["ai_handoff_status"])
                ledger.check(
                    "ticket.transferred",
                    len(rows) == 1 and rows[0].get("ai_handoff_status") == "transferred",
                )

                # 4b. S1-4c PR D: a staff capability on the real site. The lane makes a key at run
                # time and writes it to the file the site reads for capabilities; the site issues a
                # hold; the worker's verifier accepts it once and refuses its second use.
                key_path = os.environ.get("ACC_LANE_CALL_ACTION_KEY_FILE", "")
                if not key_path:
                    raise LaneEnvError("the capability key file path is not set")
                Path(key_path).write_bytes(secrets.token_urlsafe(32).encode())
                os.chmod(key_path, 0o600)  # a key file is mode 600 (hold-capability.md section 3)
                issued = await staff_http.issue_capability(ticket, "hold", EPOCH)
                capability = str(_data(issued).get("capability") or "")
                ledger.check(
                    "capability.issued", issued.get("http_status") == 200 and bool(capability)
                )
                if capability:
                    lane_key = hc.read_call_action_key(key_path, forbidden=())
                    live = LiveBinding(
                        session_id=str(call.runtime.session_id),
                        room=ref,
                        ticket=ticket,
                        staff_user=staff.principal,
                        staff_identity=staff.principal,
                        generation=str(validated.data.get("grant_id") or ""),
                        epoch=EPOCH,
                        allowed_actions=frozenset(hc.ACTIONS),
                    )
                    store = hc.MemoryJtiStore()
                    verify_args: dict[str, Any] = {
                        "key": lane_key,
                        "live": live,
                        "revoked_generations": frozenset(),
                        "revocation_instant": None,
                        "call_ended": False,
                        "jti_store": store,
                    }
                    try:
                        claims = hc.verify(capability, now=time.time(), **verify_args)
                        ledger.check("capability.verified", claims.action == "hold")
                    except hc.CapabilityRefused:
                        ledger.check("capability.verified", False)
                    try:
                        hc.verify(capability, now=time.time(), **verify_args)
                        ledger.check("capability.replayed", False)
                    except hc.CapabilityRefused as refused:
                        ledger.check("capability.replayed", refused.reason == "replayed")

                # 5. The worker's clear commits; a late activation with a new key is answered
                # `escalation_closed` by the server's own closure record for the -off key.
                handlers_clear = handlers[CLEAR_HEAD]
                try:
                    await handlers_clear(CLEAR_HEAD)
                    cleared = entry is not None and entry.live_off is True
                except RuntimeError:
                    cleared = False
                ledger.check("clear.committed", cleared)
                late = await call.trusted.call(
                    SET_LIVE,
                    {"ticket_id": ticket, "live": True, "n": n, "epoch": EPOCH},
                    idempotency_key=f"live-{ref}-{n}-on-late",
                )
                ledger.check(
                    "late_on.escalation_closed",
                    late.status == "committed"
                    and late.data.get("changed") is False
                    and late.data.get("reason") == "escalation_closed",
                )
    finally:
        await inner.aclose()


async def test_handoff_lane_ask_live_claim_complete_over_the_real_frappe_site(
    lane_record: Callable[[Any], None],
) -> None:
    ledger = HandoffLedger()
    lane_record(ledger.results)
    try:
        env = _lane_env()
        creds = _load_credentials(env.creds_file)
        staff = _staff_credential(env.creds_file)
        await _run(ledger, env.frappe_url, creds, staff)
    except LaneEnvError as exc:
        raise AssertionError(f"handoff lane environment: {exc}") from None
    except Exception as exc:
        # The exception class only: messages can carry values from the server.
        raise AssertionError(f"handoff lane stopped ({type(exc).__name__})") from None
    failed = ledger.failures()
    if failed:
        raise AssertionError(f"handoff lane FAIL (checks not passed: {', '.join(failed)})")
