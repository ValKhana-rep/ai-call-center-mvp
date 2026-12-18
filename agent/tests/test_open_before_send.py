"""Round 4: "open before send, close only on settle". A keyed write is marked open in the key
ledger and in the call-log evidence BEFORE the first send, so a cancellation after the fake has
committed (no outcome object ever comes back) cannot make either of them forget it."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx2
import pytest

from receptionist.booking import BookingRuntime
from receptionist.config import ApiCredential
from receptionist.contract import PUBLISHED_METHODS, CallOutcome
from receptionist.frappe_client import FrappeClient, SessionContext
from receptionist.secrets import Secret
from receptionist.session_runtime import SessionEvidence
from receptionist.tools import KeyLedger, create_ticket
from tests.booking_support import BOOK, seed_booking, verify
from tests.conftest import BASE_URL, SESSION_TOKEN
from tests.contract_fake import FakeSite
from tests.wire_support import Hold, held_clients

SLOT = "slot-20261202-1400-sunrise-sound-bath"
TICKET = "/api/method/ai_call_center.api.ticket.create_ticket"
PROBE = "testonly.journal_probe"


def loads(text: str) -> dict[str, Any]:
    result: dict[str, Any] = json.loads(text)
    return result


def refusal_envelope(code: str = "policy_refused") -> httpx2.Response:
    return httpx2.Response(
        403, json={"message": {"status": "rejected", "code": code, "retryable": False}}
    )


@asynccontextmanager
async def wired(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    *,
    client_hold: Hold | None = None,
) -> AsyncIterator[tuple[FrappeClient, BookingRuntime, KeyLedger, SessionEvidence]]:
    async with held_clients(site, credential, trusted_credential, client_hold=client_hold) as (
        client,
        trusted,
    ):
        evidence = SessionEvidence()
        client.add_send_observer(evidence.begin)  # as SessionRuntime wires it
        client.add_observer(evidence.observe)
        ledger = KeyLedger()
        seed_booking(site)
        verify(client, site)
        yield (
            client,
            BookingRuntime(client, ledger, trusted, clock=lambda: site.now),
            ledger,
            evidence,
        )


async def cancel_while_held(task: asyncio.Task[Any], hold: Hold) -> None:
    await hold.entered.wait()  # the fake has committed; the reply is still on the wire
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def test_a_ticket_creation_cancelled_after_the_fake_committed_keeps_its_key(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    hold = Hold(site, ".ticket.create_ticket")
    async with wired(site, credential, trusted_credential, client_hold=hold) as (
        client,
        _runtime,
        ledger,
        evidence,
    ):
        first = asyncio.create_task(create_ticket(client, ledger, "faq", "an issue", "a summary"))
        await cancel_while_held(first, hold)
        assert len(site.tickets) == 1
        assert evidence.outcome(disconnected=False) == "unknown"  # open: it may have committed
        site.raw_response = refusal_envelope()
        second = loads(await create_ticket(client, ledger, "faq", "an issue", "a summary"))
        assert second["status"] == "rejected"
        assert evidence.outcome(disconnected=False) == "unknown"  # still open, not `unresolved`
        site.raw_response = None
        third = loads(await create_ticket(client, ledger, "faq", "an issue", "a summary"))
        assert third["status"] == "committed"  # the stored commit, replayed
        assert len(site.tickets) == 1  # no second ticket
        keys = {r.headers["idempotency-key"] for r in site.requests if r.path == TICKET}
        assert len(keys) == 1  # the ORIGINAL key every time
        assert evidence.outcome(disconnected=False) == "escalated"  # settled by the replay


async def test_a_booking_cancelled_after_the_fake_committed_keeps_its_key(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    hold = Hold(site, ".booking.book")
    async with wired(site, credential, trusted_credential, client_hold=hold) as (
        _client,
        runtime,
        _ledger,
        evidence,
    ):
        await runtime.tools.propose_booking("book", slot_id=SLOT)
        assert runtime.confirmation is not None
        view = runtime.confirmation.pending()
        assert view is not None
        assert await runtime.confirmation.record(view.ref, approved=True) == "confirmed"
        first = asyncio.create_task(runtime.tools.book(SLOT))
        await cancel_while_held(first, hold)
        assert sum(a.slot_id == SLOT for a in site.appointments.values()) == 1
        assert evidence.outcome(disconnected=False) == "unknown"
        site.raw_response = refusal_envelope()
        assert loads(await runtime.tools.book(SLOT))["status"] == "rejected"
        assert evidence.outcome(disconnected=False) == "unknown"
        site.raw_response = None
        third = loads(await runtime.tools.book(SLOT))
        assert third["status"] == "committed"
        assert sum(a.slot_id == SLOT for a in site.appointments.values()) == 1
        assert len({r.headers["idempotency-key"] for r in site.requests if r.path == BOOK}) == 1
        assert evidence.outcome(disconnected=False) == "resolved_by_ai"


async def test_a_refusal_on_an_open_booking_is_no_sticky_failure_and_the_replay_decides(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with wired(site, credential, trusted_credential) as (_client, runtime, _ledger, evidence):
        await runtime.tools.propose_booking("book", slot_id=SLOT)
        assert runtime.confirmation is not None
        view = runtime.confirmation.pending()
        assert view is not None
        assert await runtime.confirmation.record(view.ref, approved=True) == "confirmed"
        site.fail_after.extend([httpx2.ReadError("lost"), httpx2.ReadError("lost")])
        assert loads(await runtime.tools.book(SLOT))["status"] == "unknown"  # both replies lost
        site.raw_response = refusal_envelope()
        assert loads(await runtime.tools.book(SLOT))["status"] == "rejected"
        site.raw_response = None
        assert loads(await runtime.tools.book(SLOT))["status"] == "committed"  # the stored commit
        assert evidence.outcome(disconnected=False) == "resolved_by_ai"  # not `unresolved`
        assert sum(a.slot_id == SLOT for a in site.appointments.values()) == 1


def test_a_first_send_refusal_closes_the_operation_but_a_cancelled_first_send_does_not() -> None:
    # The rule: a definite server answer to the FIRST send of an operation closes it (that
    # attempt did not commit; the failure is real); an attempt that produced no answer
    # (cancellation, exception, timeout) keeps it open, and every later non-settling answer
    # leaves it open without a sticky failure.
    evidence = SessionEvidence()
    evidence.begin("booking.book", "k-1")
    evidence.observe(
        CallOutcome(
            method="booking.book", status="rejected", code="forbidden", idempotency_key="k-1"
        )
    )
    assert evidence.outcome(disconnected=False) == "unresolved"  # closed, failure recorded
    evidence = SessionEvidence()
    evidence.begin("booking.book", "k-2")  # sent; no answer ever arrives (cancelled)
    assert evidence.outcome(disconnected=False) == "unknown"
    evidence.begin("booking.book", "k-2")  # the next call of the same operation
    evidence.observe(
        CallOutcome(
            method="booking.book", status="rejected", code="forbidden", idempotency_key="k-2"
        )
    )
    assert evidence.outcome(disconnected=False) == "unknown"  # still open, no sticky failure


def test_the_ledger_marks_the_operation_open_before_the_send() -> None:
    ledger = KeyLedger()
    params = {"title": "x"}
    key = ledger.key_for(PROBE, params)  # sent; the call never returns
    assert ledger.key_for(PROBE, params) == key  # the next identical call
    ledger.settle(  # a non-retryable refusal of that retry says nothing about the first send
        PROBE, params, CallOutcome(method=PROBE, status="rejected", code="forbidden")
    )
    assert ledger.key_for(PROBE, params) == key
    ledger.settle(PROBE, params, CallOutcome(method=PROBE, status="committed"))
    assert ledger.key_for(PROBE, params) != key  # the settling answer spent the key


@pytest.mark.parametrize("retryable", [True, False])
def test_a_first_send_refusal_keeps_the_key_only_when_retryable(retryable: bool) -> None:
    ledger = KeyLedger()
    params = {"title": "x"}
    key = ledger.key_for(PROBE, params)
    ledger.settle(
        PROBE,
        params,
        CallOutcome(
            method=PROBE,
            status="rejected",
            code="rate_limited" if retryable else "forbidden",
            retryable=retryable,
        ),
    )
    assert (ledger.key_for(PROBE, params) == key) is retryable


KEYED_METHODS = sorted(name for name, spec in PUBLISHED_METHODS.items() if spec.keyed)


@pytest.mark.parametrize("method", KEYED_METHODS)
async def test_every_keyed_method_is_opened_before_its_first_send(
    method: str, credential: ApiCredential
) -> None:
    # The sweep: whatever keyed method is called, send observers have run (with the key that is
    # sent) before the request reaches the transport; a cancellation then leaves it open.
    events: list[tuple[str, str | None]] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        events.append(("sent", request.headers.get("idempotency-key")))
        raise asyncio.CancelledError

    context = SessionContext(Secret(SESSION_TOKEN))
    async with FrappeClient(
        BASE_URL, credential, session=context, transport=httpx2.MockTransport(handler)
    ) as client:
        client.add_send_observer(lambda name, key: events.append((f"open {name}", key)))
        with pytest.raises(asyncio.CancelledError):
            await client.call(method, {})
    assert [name for name, _ in events] == [f"open {method}", "sent"]
    assert events[0][1] is not None and events[0][1] == events[1][1]
