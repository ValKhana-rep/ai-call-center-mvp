"""Round 5: a reply closes only the state of the key that produced it (A, B), and a headerless
verification call that meets `session_expired` ends the local session context (C)."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx2

from receptionist.booking import BookingRuntime
from receptionist.config import ApiCredential
from receptionist.contract import CallOutcome
from receptionist.frappe_client import FrappeClient, SessionContext
from receptionist.secrets import Secret
from receptionist.session_runtime import SessionEvidence
from receptionist.tools import KeyLedger, create_ticket
from receptionist.verification import VerificationRuntime
from tests.booking_support import PROPOSE, seed_booking, verify
from tests.conftest import BASE_URL, SESSION_TOKEN
from tests.contract_fake import FakeSite
from tests.session_support import (
    CALLER_EMAIL,
    COMPLETE,
    END_LOG,
    Call,
    connect_log,
    finish,
    open_call,
    seed_contacts,
)
from tests.test_verification import deliver, entry_of
from tests.wire_support import Hold, held_clients

TICKET = "/api/method/ai_call_center.api.ticket.create_ticket"


SLOT_1400 = "slot-20261202-1400-sunrise-sound-bath"
SLOT_1500 = "slot-20261202-1500-sunrise-sound-bath"


def loads(text: str) -> dict[str, Any]:
    result: dict[str, Any] = json.loads(text)
    return result


class Gates:
    """Holds the reply of chosen requests (0-based, by path suffix) once the fake processed them."""

    def __init__(self, site: FakeSite, suffix: str, hold: set[int]) -> None:
        self._site, self._suffix, self._hold = site, suffix, hold
        self._seen = 0
        self.entered = {n: asyncio.Event() for n in hold}
        self.release = {n: asyncio.Event() for n in hold}

    def transport(self) -> httpx2.MockTransport:
        async def handler(request: httpx2.Request) -> httpx2.Response:
            response = self._site.handle(request)
            if request.url.path.endswith(self._suffix):
                index, self._seen = self._seen, self._seen + 1
                if index in self._hold:
                    self.entered[index].set()
                    await self.release[index].wait()
            return response

        return httpx2.MockTransport(handler)


async def test_a_late_reply_for_an_older_key_does_not_evict_the_current_key(
    site: FakeSite, credential: ApiCredential
) -> None:
    gates = Gates(site, ".ticket.create_ticket", {0, 2})
    async with FrappeClient(
        BASE_URL,
        credential,
        session=SessionContext(Secret(SESSION_TOKEN)),
        transport=gates.transport(),
    ) as client:
        ledger = KeyLedger()
        args = (client, ledger, "faq", "an issue", "a summary")
        first = asyncio.create_task(create_ticket(*args))  # K1, reply delayed
        await gates.entered[0].wait()
        assert loads(await create_ticket(*args))["status"] == "committed"  # replays K1: settled
        third = asyncio.create_task(create_ticket(*args))  # a new identical request: K2
        await gates.entered[2].wait()
        assert len(site.tickets) == 2
        gates.release[0].set()  # the late reply for K1 arrives while K2 is in flight
        assert loads(await first)["status"] == "committed"
        third.cancel()  # K2 was committed; its reply is lost to a cancellation
        with contextlib.suppress(asyncio.CancelledError):
            await third
        assert loads(await create_ticket(*args))["status"] == "committed"  # must replay K2
        assert len(site.tickets) == 2
        keys = [r.headers["idempotency-key"] for r in site.requests if r.path == TICKET]
        assert len(set(keys)) == 2
        assert keys[-1] == keys[2]


def test_a_late_non_settling_reply_for_an_already_settled_key_is_no_failure() -> None:
    evidence = SessionEvidence()
    evidence.begin("ticket.create_ticket", "k-1")
    evidence.observe(
        CallOutcome(method="ticket.create_ticket", status="committed", idempotency_key="k-1")
    )
    evidence.observe(  # the late answer of an overlapping send of the same, already settled key
        CallOutcome(
            method="ticket.create_ticket",
            status="rejected",
            code="rate_limited",
            retryable=True,
            idempotency_key="k-1",
        )
    )
    assert evidence.outcome(disconnected=False) == "escalated"
    assert not evidence.unresolved


async def test_a_stale_propose_reply_settles_its_own_key(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    hold = Hold(site, ".booking.propose_booking")  # the FIRST propose reply is held
    async with held_clients(site, credential, trusted_credential, client_hold=hold) as (
        client,
        trusted,
    ):
        seed_booking(site)
        verify(client, site)
        runtime = BookingRuntime(client, KeyLedger(), trusted, clock=lambda: site.now)
        first = asyncio.create_task(runtime.tools.propose_booking("book", slot_id=SLOT_1400))
        await hold.entered.wait()  # the fake committed it under K1
        other = loads(await runtime.tools.propose_booking("book", slot_id=SLOT_1500))
        assert other["status"] == "committed"  # a newer proposal: the first reply is now stale
        hold.release()
        assert loads(await first)["status"] == "unknown"  # never published
        again = loads(await runtime.tools.propose_booking("book", slot_id=SLOT_1400))
        assert again["status"] == "committed"
        keys = [r.headers["idempotency-key"] for r in site.requests if r.path == PROPOSE]
        assert keys[0] != keys[2]  # K1 settled by its own reply: a new proposal gets a new key


@asynccontextmanager
async def verifying(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> AsyncIterator[tuple[Call, VerificationRuntime]]:
    seed_contacts(site)
    async with open_call(site, credential, trusted_credential, ref="room-synthetic-0005") as call:
        await connect_log(call)
        yield call, VerificationRuntime(call.client, call.trusted, clock=lambda: site.now)


async def test_a_lost_completion_reply_then_session_expired_ends_the_session_locally(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with verifying(site, credential, trusted_credential) as (call, runtime):
        await runtime.tools.verify_customer(CALLER_EMAIL)
        code = deliver(site)
        site.raw_response = httpx2.Response(
            401,
            json={"message": {"status": "rejected", "code": "session_expired", "retryable": False}},
        )
        site.fail_after.append(httpx2.ReadError("lost"))  # attempt 1 is lost, attempt 2 gets 401
        assert await entry_of(runtime).submit(code) == "session_ended"
        assert call.trusted.session.ended
        site.raw_response = None
        sent = len(site.requests)
        await finish(call)
        assert [r.path for r in site.requests[sent:]] == []  # no end_call_log, no end_session
        assert not any(r.path == END_LOG for r in site.requests[sent:])


async def test_a_session_ended_while_a_completion_was_on_the_wire_does_not_raise(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with verifying(site, credential, trusted_credential) as (call, runtime):
        await runtime.tools.verify_customer(CALLER_EMAIL)
        code = deliver(site)
        real_call = call.trusted.call

        async def ending(method: str, params: Any = None, **kwargs: Any) -> Any:
            outcome = await real_call(method, params, **kwargs)
            if method == "verification.complete_verification":
                call.trusted.session.end()  # the session ended while the reply was on the wire
            return outcome

        call.trusted.call = ending  # type: ignore[method-assign]
        assert await entry_of(runtime).submit(code) == "session_ended"
        assert any(r.path == COMPLETE for r in site.requests)
