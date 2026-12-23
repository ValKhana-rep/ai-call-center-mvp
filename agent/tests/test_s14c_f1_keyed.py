"""S1-4c F1, condition h: a keyed write from the call's effects is sent once per attempt, never by
the client's own transport retry. The trusted client is the REAL ``FrappeClient`` over a scripted
``httpx2.MockTransport`` (the client's retry is what these tests measure; a fake client has none).

The handler records each send and fails it with a transport error. Two cases:

- the finalize deadline has passed by the time the first attempt fails: the reset is sent once;
- the call's T31 (the escalation closes) happens during the first attempt: the re-notify is sent
  once, and nothing re-notifies after T31.
"""

from __future__ import annotations

import asyncio

import httpx2

from receptionist.config import ApiCredential
from receptionist.contract import PUBLISHED_METHODS
from receptionist.frappe_client import FrappeClient
from tests.conftest import BASE_URL
from tests.test_s14c_pr_b_fix2_recovery import TICKET, Rig
from tests.test_supervisor import CALL_KEY, settle


def _sends_for(requests: list[httpx2.Request], key: str) -> int:
    return sum(1 for request in requests if request.headers.get("idempotency-key") == key)


async def test_the_real_client_sends_a_reset_once_when_the_finalize_deadline_has_passed(
    trusted_credential: ApiCredential,
) -> None:
    assert "handoff.reset_after_recovery" in PUBLISHED_METHODS
    sent: list[httpx2.Request] = []
    holder: dict[str, Rig] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        # The finalize window closes while this attempt is in flight: no later attempt may follow.
        holder["rig"].escalations.until = asyncio.get_running_loop().time() - 1
        raise httpx2.ReadTimeout("synthetic timeout")

    async with FrappeClient(
        BASE_URL, trusted_credential, transport=httpx2.MockTransport(handler)
    ) as trusted:
        rig = Rig(finalize_window_ms=1_000, trusted=trusted)
        holder["rig"] = rig
        await rig.connect()
        await rig.warm(TICKET, 1)
        await rig.handlers["frappe.reset_after_recovery"]("frappe.reset_after_recovery:unanswered")
        entry = rig.escalations.current()
        assert entry is not None and entry.reset_task is not None
        await asyncio.wait_for(entry.reset_task, 2)
    assert _sends_for(sent, f"reset-{CALL_KEY}-1") == 1
    assert rig.audits.count("reset.unconfirmed") == 1


async def test_the_real_client_sends_a_renotify_once_when_the_escalation_closes_mid_attempt(
    trusted_credential: ApiCredential,
) -> None:
    assert "call_notify.renotify" in PUBLISHED_METHODS
    sent: list[httpx2.Request] = []
    holder: dict[str, Rig] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        # T31 happens while the first attempt is in flight: the escalation is closing.
        entry = holder["rig"].escalations.current()
        assert entry is not None
        entry.closing = True
        raise httpx2.ReadTimeout("synthetic timeout")

    async with FrappeClient(
        BASE_URL, trusted_credential, transport=httpx2.MockTransport(handler)
    ) as trusted:
        rig = Rig(trusted=trusted)
        holder["rig"] = rig
        await rig.connect()
        await settle()
        await rig.warm(TICKET, 1)
        await rig.handlers["frappe.renotify"]("frappe.renotify")
        for _ in range(400):
            if rig.audits.count("renotify.unconfirmed") or rig.audits.count("renotify.skipped"):
                break
            await asyncio.sleep(0.002)
    assert _sends_for(sent, f"renotify-{CALL_KEY}-1") == 1
    assert rig.audits.count("renotify.unconfirmed") == 1
