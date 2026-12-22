"""The contract fake's `calls.set_call_live` (S1-4c) and the handoff guards it feeds, checked
the way the server (`api/calls.py`, `handoff.py`) decides them: the agent's fake-backed tests are
only as good as these refusals. Refusals are asserted by status and code; the reason of a committed
no-op is in the data (the server keeps it in the audit only for the refused grant)."""

from __future__ import annotations

from typing import Any

from receptionist.config import ApiCredential
from tests.contract_fake import FakeSite
from tests.handoff_support import REQUEST_GRANT, STAFF_USER, add_staff, request_grant, staff_post
from tests.session_support import Call, open_call

LIVE = "calls.set_call_live"
REF_A = "acc-call-01jf3x8q2v7m4k9n6p5r3t2w1a"
REF_B = "acc-call-01jf3x8q2v7m4k9n6p5r3t2w1b"


async def escalate_warm(call: Call) -> dict[str, Any]:
    outcome = await call.client.call(
        "ticket.escalate", {"request_type": "warm_transfer", "summary": "Caller wants a person"}
    )
    assert outcome.succeeded, outcome
    return dict(outcome.data)


async def set_live(
    call: Call, ticket_id: str, n: int, *, key: str | None = None, epoch: int | None = 7
) -> Any:
    params: dict[str, Any] = {"ticket_id": ticket_id, "live": True, "n": n}
    if epoch is not None:
        params["epoch"] = epoch
    return await call.trusted.call(LIVE, params, idempotency_key=key or f"live-{REF_A}-{n}-on")


async def set_clear(call: Call, ticket_id: str, n: int) -> Any:
    return await call.trusted.call(
        LIVE,
        {"ticket_id": ticket_id, "live": False, "n": n},
        idempotency_key=f"live-{REF_A}-{n}-off",
    )


async def test_the_escalate_result_carries_the_server_n_and_live_recipients(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    site.live_recipients = 2
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        data = await escalate_warm(call)
    assert data["n"] == 1
    assert data["live_recipients"] == 2


async def test_live_without_an_epoch_is_refused_as_invalid_request(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        outcome = await set_live(call, ticket, 1, epoch=None)
    assert (outcome.status, outcome.code) == ("rejected", "invalid_request")
    assert site.pings == []


async def test_a_ticket_of_another_call_is_out_of_scope(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with (
        open_call(site, credential, trusted_credential, ref=REF_A) as call_a,
        open_call(site, credential, trusted_credential, ref=REF_B) as call_b,
    ):
        ticket = (await escalate_warm(call_a))["ticket_id"]
        outcome = await set_live(call_b, ticket, 1)
    assert (outcome.status, outcome.code) == ("rejected", "policy_refused")
    assert site.pings == []


async def test_an_escalation_the_call_has_not_committed_is_closed(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        outcome = await set_live(call, ticket, 2)
    assert outcome.status == "committed"
    assert outcome.data["changed"] is False
    assert outcome.data["reason"] == "escalation_closed"
    assert site.pings == []


async def test_a_closure_record_refuses_a_later_activation_with_no_ping(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        cleared = await set_clear(call, ticket, 1)  # committed; nothing was active
        assert cleared.status == "committed"
        late = await set_live(call, ticket, 1, key=f"live-{REF_A}-1-on-late")
    assert late.status == "committed"
    assert late.data["reason"] == "escalation_closed"
    assert site.pings == []
    (stored,) = [t for t in site.tickets if t.ticket_id == ticket]
    assert stored.acc_call_live is False


async def test_a_committed_activation_pings_once_and_a_replay_pings_nothing(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        first = await set_live(call, ticket, 1, epoch=9)
        replay = await set_live(call, ticket, 1, epoch=9)
    assert first.data == {"ticket_id": ticket, "live": True, "changed": True, "n": 1}
    assert replay.status == "committed"
    assert site.pings == [{"ticket_id": ticket, "n": 1, "epoch": 9}]


async def test_an_escalation_another_one_of_the_call_has_superseded_is_refused(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        first = (await escalate_warm(call))["ticket_id"]
        await escalate_warm(call)  # the call's second live transfer, on another ticket
        outcome = await set_live(call, first, 1)
    assert outcome.data["reason"] == "superseded"
    assert site.pings == []


async def test_a_clear_is_changed_only_for_its_own_live_key(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        await set_live(call, ticket, 1)
        cleared = await set_clear(call, ticket, 1)
        again = await call.trusted.call(  # a new key: nothing is live any more
            LIVE,
            {"ticket_id": ticket, "live": False, "n": 1},
            idempotency_key=f"live-{REF_A}-1-off-again",
        )
        (stored,) = [t for t in site.tickets if t.ticket_id == ticket]
    assert cleared.data["changed"] is True
    assert stored.acc_call_live is False and stored.acc_call_live_key is None
    assert again.status == "committed" and again.data["changed"] is False


async def test_request_grant_needs_a_live_escalation_and_a_clear_takes_it_away(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    add_staff(site, STAFF_USER)
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        body = {"ticket_id": ticket, "call_key": REF_A, "n": 1}
        before = await staff_post(site, STAFF_USER, REQUEST_GRANT, body)
        assert (before["status"], before["code"]) == ("rejected", "conflict")

        await set_live(call, ticket, 1)
        granted = await staff_post(site, STAFF_USER, REQUEST_GRANT, body)
        assert granted["status"] == "ok"
        token = granted["data"]["handoff_token"]

        await set_clear(call, ticket, 1)
        validated = await call.trusted.call("handoff.validate", {"handoff_token": token})
        assert (validated.status, validated.code) == ("rejected", "policy_refused")
        after = await staff_post(site, STAFF_USER, REQUEST_GRANT, body)
        assert (after["status"], after["code"]) == ("rejected", "conflict")


async def test_a_late_activation_after_a_committed_clear_is_closed_and_not_live(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        await set_live(call, ticket, 1)  # the one committed activation: one ping
        cleared = await set_clear(call, ticket, 1)
        late = await set_live(call, ticket, 1, key=f"live-{REF_A}-1-on-late")
    assert cleared.status == "committed" and cleared.data["changed"] is True
    assert late.status == "committed"
    assert late.data["changed"] is False
    assert late.data["reason"] == "escalation_closed"
    assert site.pings == [{"ticket_id": ticket, "n": 1, "epoch": 7}]  # no second ping
    (stored,) = [t for t in site.tickets if t.ticket_id == ticket]
    assert stored.acc_call_live is False


async def test_complete_after_the_clear_is_policy_refused(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    add_staff(site, STAFF_USER)
    async with open_call(site, credential, trusted_credential, ref=REF_A) as call:
        ticket = (await escalate_warm(call))["ticket_id"]
        token = await request_grant(site, ticket)  # live for n=1, then a grant
        await set_clear(call, ticket, 1)
        completed = await call.trusted.call(
            "handoff.complete",
            {"handoff_token": token, "participant_identity": STAFF_USER},
            idempotency_key="complete-after-clear",
        )
    assert (completed.status, completed.code) == ("rejected", "policy_refused")
    (stored,) = [t for t in site.tickets if t.ticket_id == ticket]
    assert stored.handoff_status != "transferred"
