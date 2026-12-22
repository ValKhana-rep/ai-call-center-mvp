"""S1-4c PR B, fix round 1, against the contract fake: the closure keys, the server's refusals of
renotify and the mark, the callback ToDo on replay, what a staff member gets after a committed
reset (the five reasons), and the P-154 window (Frappe unreachable at T31, handled through the real
``HandoffRuntime`` and ``HandoffEndpoint``). Refusals are asserted by status and code; the reason
of each refusal is on the server's side (the fake keeps it in the audit only).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any, cast

import httpx2
import pytest

from receptionist import call_contract as cc
from receptionist.call_state import CallStateSettings
from receptionist.call_wiring import CurrentSession, EscalationMap, build_effects
from receptionist.config import ApiCredential, HandoffSettings
from receptionist.handoff import HandoffRuntime, WarmTickets
from receptionist.handoff_endpoint import REFUSED_BODY, TOKEN_SHAPE, HandoffEndpoint
from receptionist.keepalive import SilenceKeepalive
from receptionist.secrets import Secret
from receptionist.supervisor import CallSupervisor
from tests.call_log_stub import NoCallLog
from tests.conftest import BASE_URL
from tests.contract_fake import FakeSite
from tests.handoff_support import (
    REQUEST_GRANT,
    STAFF_USER,
    FakeMinter,
    add_staff,
    request_grant,
    staff_post,
)
from tests.session_support import Call, open_call
from tests.test_contract_fake_call_live import REF_A, REF_B, escalate_warm, set_live
from tests.test_supervisor import GUEST, FakePorts, _connected, settle

RESET = "handoff.reset_after_recovery"
RESET_FULL = "ai_call_center.api.handoff.reset_after_recovery"  # the fake's method-error key
MARK = "call_notify.mark_unanswered"
RENOTIFY = "call_notify.renotify"
VALIDATE = "handoff.validate"
ORIGIN = "http://127.0.0.1:5173"
RESET_REASONS = ("no_recipients", "unanswered", "staff_left", "hold_limit", "returned_to_ai")
# The five reasons as the server answers a staff member's request_grant after a committed reset
# (api/handoff.py request_grant): a callback reason keeps a pending ticket of a non-live type
# (403 policy_refused); any other reason clears the pending status (no pending handoff, 404).
GRANT_AFTER_RESET = {
    "unanswered": ("rejected", "policy_refused"),
    "no_recipients": ("rejected", "policy_refused"),
    "staff_left": ("rejected", "not_found"),
    "hold_limit": ("rejected", "not_found"),
    "returned_to_ai": ("rejected", "not_found"),
}


async def reset(call: Call, ticket: str, n: int, reason: str, key: str | None = None) -> Any:
    return await call.trusted.call(
        RESET,
        {"ticket_id": ticket, "n": n, "reason": reason},
        idempotency_key=key or f"reset-{REF_A}-{n}",
    )


async def mark(call: Call, ticket: str, reason: str, n: int | None, key: str | None = None) -> Any:
    params: dict[str, Any] = {"ticket_id": ticket, "reason": reason}
    if n is not None:
        params["n"] = n
    return await call.trusted.call(MARK, params, idempotency_key=key or f"unanswered-{REF_A}-{n}")


def closure_keys(call_key: str, n: int) -> set[str]:
    """The keys of the closure record the server checks (handoff.py:250-261): the committed
    operation with one of these keys closes escalation ``n``."""
    return {f"live-{call_key}-{n}-off", f"reset-{call_key}-{n}", f"unanswered-{call_key}-{n}"}


# --- the keys -----------------------------------------------------------------------------------


async def test_s14c_keys_match_server_closure_check(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        await set_live(call, ticket, 1)
        await reset(call, ticket, 1, "unanswered")
        await mark(call, ticket, "unanswered", 1)
        await call.trusted.call(
            RENOTIFY,
            {"ticket_id": ticket, "n": 1, "epoch": 7},
            idempotency_key=f"renotify-{REF_A}-1",
        )
    closing = {identity[3] for identity, op in site.journal.items() if op.status == "committed"}
    assert {f"reset-{REF_A}-1", f"unanswered-{REF_A}-1"} <= closing
    assert closing & closure_keys(REF_A, 1) == {f"reset-{REF_A}-1", f"unanswered-{REF_A}-1"}
    # The renotify key is never a closure record: a re-notify never closes the escalation.
    assert f"renotify-{REF_A}-1" not in closure_keys(REF_A, 1)
    assert f"renotify-{REF_A}-1" in closing


# --- the server's refusals of renotify and the mark -------------------------------------------


async def test_fake_renotify_not_live_without_live_key(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]  # no activation: not live
        outcome = await call.trusted.call(
            RENOTIFY,
            {"ticket_id": ticket, "n": 1, "epoch": 7},
            idempotency_key=f"renotify-{REF_A}-1",
        )
    assert outcome.status == "committed"
    assert outcome.data["changed"] is False and outcome.data["reason"] == "not_live"
    assert site.pings == []


async def test_fake_unknown_n_refused(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        unknown = await mark(call, ticket, "unanswered", 2)  # the call has one escalation
        known = await mark(call, ticket, "unanswered", 1)
    assert (unknown.status, unknown.code) == ("rejected", "policy_refused")
    assert known.status == "committed"


async def test_fake_ticket_out_of_scope(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call_a:
        ticket_a = (await escalate_warm(call_a))["ticket_id"]
        async with open_call(site, credential, trusted_credential, ref=REF_B) as call_b:
            refused = await mark(call_b, ticket_a, "unanswered", 1, key=f"unanswered-{REF_B}-1")
            reset_refused = await reset(call_b, ticket_a, 1, "unanswered", key=f"reset-{REF_B}-1")
    assert (refused.status, refused.code) == ("rejected", "policy_refused")
    assert (reset_refused.status, reset_refused.code) == ("rejected", "policy_refused")


async def test_fake_same_key_other_payload_409(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        first = await mark(call, ticket, "unanswered", 1)
        other = await mark(call, ticket, "guest_left", 1, key=f"unanswered-{REF_A}-1")
    assert first.status == "committed"
    assert (other.status, other.code) == ("rejected", "idempotency_conflict")


async def test_fake_missing_or_invalid_key_400(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        await set_live(call, ticket, 1)  # a keyed trusted call: its headers are the trusted ones
        headers = {k: v for k, v in site.requests[-1].headers.items() if k != "idempotency-key"}
        body = {"ticket_id": ticket, "reason": "unanswered", "n": 1}
        async with httpx2.AsyncClient(transport=site.transport(), base_url=BASE_URL) as http:
            missing = await http.post(
                "/api/method/ai_call_center.api.call_notify.mark_unanswered",
                json=body,
                headers=headers,
            )
            too_long = await http.post(
                "/api/method/ai_call_center.api.call_notify.mark_unanswered",
                json=body,
                headers={**headers, "Idempotency-Key": "k" * 129},
            )
    assert (missing.status_code, missing.json()["message"]["code"]) == (400, "invalid_request")
    assert (too_long.status_code, too_long.json()["message"]["code"]) == (400, "invalid_request")


async def test_fake_reset_superseded_by_newer_escalation(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        await escalate_warm(call)
        second = (await escalate_warm(call))["ticket_id"]  # escalation 2 now owns the handoff
        outcome = await reset(call, second, 1, "unanswered")
    assert outcome.status == "committed"
    assert outcome.data["changed"] is False and outcome.data["reason"] == "superseded"


async def test_fake_callback_reset_one_todo_on_replay(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        await set_live(call, ticket, 1)
        first = await reset(call, ticket, 1, "unanswered")
        replay = await reset(call, ticket, 1, "unanswered")
    assert first.data["changed"] is True and first.data["handoff_status"] == "requested"
    assert replay.data == first.data
    assert site.todos == 1


# --- after a committed reset: what a staff member gets, for each of the five reasons ----------


@pytest.mark.parametrize("reason", RESET_REASONS)
async def test_request_grant_after_a_committed_reset_is_refused_with_no_new_grant(
    reason: str,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    add_staff(site, STAFF_USER)
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        token = await request_grant(site, ticket)  # a grant issued before the reset
        committed = await reset(call, ticket, 1, reason)
        grants_before = len(site.grants)
        after = await staff_post(
            site, STAFF_USER, REQUEST_GRANT, {"ticket_id": ticket, "call_key": REF_A, "n": 1}
        )
        validated = await call.trusted.call(VALIDATE, {"handoff_token": token})
    assert committed.status == "committed" and committed.data["changed"] is True
    assert (after["status"], after["code"]) == GRANT_AFTER_RESET[reason]
    assert len(site.grants) == grants_before  # no new grant row
    assert [g for g in site.grants.values() if g.status == "pending"] == []  # pending revoked
    assert (validated.status, validated.code) == ("rejected", "policy_refused")


# --- the P-154 window: Frappe unreachable at T31 (handoff ON) ----------------------------------


@dataclass
class Window:
    sup: CallSupervisor
    ports: FakePorts
    harness: HandoffRuntime
    minter: FakeMinter
    endpoint: HandoffEndpoint
    ticket: str
    token: str


def _settings() -> HandoffSettings:
    return HandoffSettings(
        host="127.0.0.1",
        port=8787,
        staff_origins=(ORIGIN,),
        livekit_api_key=Secret("MARKER-livekit-key"),
        livekit_api_secret=Secret("MARKER-livekit-secret-synthetic-0123456789"),
    )


async def _window(
    site: FakeSite,
    call: Call,
    supervisor_holder: list[CallSupervisor],
) -> Window:
    """A call with one warm transfer, a staff grant issued before T31, and the worker's real
    admission path: HandoffRuntime admits through the call supervisor and the endpoint answers."""
    ports = FakePorts()
    sup = CallSupervisor(
        ports,
        call_key=REF_A,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping({}),
    )
    supervisor_holder.append(sup)
    await _connected(sup, ports)
    ticket = (await escalate_warm(call))["ticket_id"]
    await set_live(call, ticket, 1)
    token = await request_grant(site, ticket)
    await sup.escalate(live=True, recipients=1)
    warm = WarmTickets()
    warm.add(ticket)
    minter = FakeMinter()

    async def on_transferred() -> None:
        return None

    runtime = HandoffRuntime(
        call.trusted,
        call.runtime,
        room_name=REF_A,
        minter=minter,
        on_transferred=on_transferred,
        warm_transfer_tickets=lambda: warm,
        admit=sup.admit_staff,
        admitting=sup.admitting,
        clock=lambda: site.now,
    )
    endpoint = HandoffEndpoint(runtime, _settings())
    return Window(sup, ports, runtime, minter, endpoint, ticket, token)


async def _post(endpoint: HandoffEndpoint, token: str, ticket: str) -> tuple[int, bytes]:
    body = json.dumps({"handoff_token": token, "ticket_id": ticket}).encode()
    reply = await endpoint.process(origin=ORIGIN, content_type="application/json", body=body)
    return reply.status, reply.body


async def _to_recovery(sup: CallSupervisor, ports: FakePorts) -> None:
    """Advance the call's own clock to the first recovery row (T31 for an unanswered escalation)."""
    for _ in range(5):
        if sup.machine.state in cc.RECOVERY_STATES:
            return
        nxt = sup.machine.next_deadline()
        assert nxt is not None, "no timer is armed"
        ports.now = nxt[0]
        await sup.submit(None)
    raise AssertionError("the call did not reach its recovery state")


@dataclass
class _Hold:
    def hold(self) -> None:
        return None

    def release(self) -> None:
        return None


@dataclass
class _Binding:
    call_key: str
    reservation_id: str = "res"


@dataclass
class _Closing:
    disconnected: bool = False


async def test_window_control_before_t31_the_same_grant_is_admitted(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    add_staff(site, STAFF_USER)
    holder: list[CallSupervisor] = []
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        window = await _window(site, call, holder)
        assert TOKEN_SHAPE.fullmatch(window.token) is not None
        status, body = await _post(window.endpoint, window.token, window.ticket)
    assert (status, json.loads(body)["result"]) == (200, "ok")  # the control: admission works
    assert len(window.minter.minted) == 1


async def test_window_staff_with_a_grant_is_refused_by_the_worker_after_t31(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    add_staff(site, STAFF_USER)
    holder: list[CallSupervisor] = []
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        window = await _window(site, call, holder)
        # Frappe is unreachable for the reset: T31 ran and the reset is not committed.
        await _to_recovery(window.sup, window.ports)
        assert window.sup.admitting() is False
        still = await call.trusted.call(VALIDATE, {"handoff_token": window.token})
        assert still.status == "ok"  # the grant is still usable on the server: the window is real
        status, body = await _post(window.endpoint, window.token, window.ticket)
    assert (status, body) == (403, REFUSED_BODY)  # handoff_endpoint.py: every refusal
    assert window.minter.minted == []  # no room token
    assert window.harness.transferred is False


async def test_window_the_caller_recovery_proceeds_undisturbed(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    """T31 with no committed reset (Frappe still down): the hold is released, the recovery
    signal is raised (recovery.ready, S1-4c fix round 2) and the call reaches ai_active through
    T62 with one recovery line. The AI session is not closed, the call does not end, and the
    admissions for the closed escalation stay closed: a staff member with the old grant is
    still refused after the recovery."""
    add_staff(site, STAFF_USER)
    holder: list[CallSupervisor] = []
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        window = await _window(site, call, holder)
        site.method_errors[RESET_FULL] = "unavailable"  # Frappe is still down
        await _to_recovery(window.sup, window.ports)
        assert window.sup.machine.state == "ai_recovery"
        assert "ai.release_hold" in window.ports.effects
        assert "frappe.reset_after_recovery:unanswered" in window.ports.effects
        for _ in range(50):
            if window.sup.machine.state == "ai_active":
                break
            await settle()
        assert window.sup.machine.state == "ai_active"
        assert window.sup.machine.ended is False
        assert window.sup.machine.ctx.floor == "ai"
        assert window.ports.effects.count("ai.say:recovery") == 1
        assert window.ports.audits.count("ai.recovered") == 1
        assert "ai.session_close" not in window.ports.effects
        assert window.sup.admitting() is False
        status, body = await _post(window.endpoint, window.token, window.ticket)
    assert (status, body) == (403, REFUSED_BODY)
    assert window.minter.minted == []
    assert window.harness.transferred is False


async def test_window_reset_keeps_one_key_and_commits_when_frappe_returns(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    add_staff(site, STAFF_USER)
    holder: list[CallSupervisor] = []
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        window = await _window(site, call, holder)
        escalations = EscalationMap()
        escalations.record(window.ticket, 1)
        audits: list[str] = []
        effects = build_effects(
            hold=_Hold(),
            speaker=lambda name: asyncio.sleep(0),
            current=CurrentSession(lambda: None),
            supervisor=window.sup,
            usage_ledger=None,
            binder=None,
            binding=cast(Any, _Binding(REF_A)),
            lifecycle=cast(Any, None),
            runtime=None,
            closing=_Closing(),
            end_flush_ms=500,
            audit=audits.append,
            silence=SilenceKeepalive(),
            transcript=None,
            call_log=NoCallLog(),
            trusted=call.trusted,
            escalations=escalations,
            retry_ms=(1, 2),
        )
        site.method_errors[RESET_FULL] = "unavailable"  # Frappe is down: 503, retryable
        await effects["frappe.reset_after_recovery"]("frappe.reset_after_recovery:unanswered")
        entry = escalations.current()
        assert entry is not None and entry.reset_task is not None
        await asyncio.sleep(0.02)
        assert not entry.reset_task.done()  # still retrying with the same key
        del site.method_errors[RESET_FULL]  # Frappe is back
        await asyncio.wait_for(entry.reset_task, 2)
    attempts = [r for r in site.requests if r.path.endswith("reset_after_recovery")]
    reset_keys = {r.headers.get("idempotency-key") for r in attempts}
    assert len(attempts) >= 2 and reset_keys == {f"reset-{REF_A}-1"}  # one key, retried
    committed = [op for ident, op in site.journal.items() if ident[3] == f"reset-{REF_A}-1"]
    assert [op.status for op in committed] == ["committed"]
    assert audits == []
    (stored,) = [t for t in site.tickets if t.ticket_id == window.ticket]
    assert stored.handoff_status == "requested"
