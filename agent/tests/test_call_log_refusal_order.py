"""S1-4c F1 (security review of PR C, item B): the call log's end on a policy refusal.

A ``policy_refused`` answer to ``calls.end_call_log`` is retried with the SAME key in this order:
the full body; without the ticket; with the ticket but without the receiver; without both. At most
three extra sends. Each field is audited by name the first time it is dropped. A permanent refusal
(``call_already_ended``) keeps its present result and is not retried with fewer fields.

The trusted client is the real ``FrappeClient``. A transport wrapper forwards to the fake site and,
for the end request only, makes the site answer ``policy_refused`` while a chosen field is present.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx2
import pytest

from receptionist.call_log import CallLogWriter
from receptionist.config import ApiCredential
from receptionist.frappe_client import FrappeClient, SessionContext
from receptionist.session_runtime import SessionRuntime
from tests.conftest import BASE_URL
from tests.contract_fake import FakeSite
from tests.session_support import Call

END_PATH = "/api/method/ai_call_center.api.calls.end_call_log"
END_METHOD_KEY = "ai_call_center.api.calls.end_call_log"
REF = "room-synthetic-0001"
STAFF = "robin.synthetic@example.test"


class EndTransport(httpx2.AsyncBaseTransport):
    """Forwards to the fake site. The end request is answered ``code`` while ``refuse`` says so."""

    def __init__(
        self,
        site: FakeSite,
        refuse: Callable[[dict[str, Any]], bool],
        code: str,
        uncertain: Callable[[dict[str, Any]], bool] | None = None,
    ) -> None:
        self._site = site
        self._inner = httpx2.MockTransport(site.handle)
        self._refuse = refuse
        self._code = code
        self.uncertain = uncertain or (lambda _body: False)  # a body whose answer is lost
        self.sent: list[tuple[dict[str, Any], str]] = []

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path == END_PATH:
            body = json.loads(request.content)
            self.sent.append((body, request.headers["idempotency-key"]))
            if self.uncertain(body):
                raise httpx2.ReadTimeout("synthetic timeout")
            if self._refuse(body):
                self._site.method_errors[END_METHOD_KEY] = self._code
                try:
                    return await self._inner.handle_async_request(request)
                finally:
                    self._site.method_errors.pop(END_METHOD_KEY, None)
        return await self._inner.handle_async_request(request)


@asynccontextmanager
async def call_with(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    spy: EndTransport,
    *,
    staff: str | None = STAFF,
) -> AsyncIterator[tuple[Call, CallLogWriter]]:
    context = SessionContext()
    async with (
        FrappeClient(BASE_URL, credential, session=context, transport=site.transport()) as client,
        FrappeClient(BASE_URL, trusted_credential, session=context, transport=spy) as trusted,
    ):
        runtime = SessionRuntime(client, trusted, external_session_ref=REF, clock=lambda: site.now)
        assert await runtime.start()
        runtime.evidence.tickets.append("HD-OTHER")  # an earlier session's ticket: the first field
        writer = CallLogWriter(
            trusted,
            runtime,
            call_key=REF,
            clock=lambda: site.now,
            audit=audits.append,
            end_reason=lambda: "guest_hangup",
            staff_user=lambda: staff,
        )
        writer.start()
        for _ in range(5):
            await asyncio.sleep(0)
        yield Call(client, trusted, runtime, writer), writer


audits: list[str] = []


def _bodies(spy: EndTransport) -> list[dict[str, Any]]:
    return [body for body, _key in spy.sent]


def _has(body: dict[str, Any], *fields: str) -> bool:
    return all(field in body for field in fields)


async def test_a_refusal_of_every_body_is_retried_in_the_order_and_sends_four_times(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    audits.clear()
    spy = EndTransport(site, lambda body: True, "policy_refused")
    async with call_with(site, credential, trusted_credential, spy) as (_call, writer):
        await writer.end(disconnected=False)
    bodies = _bodies(spy)
    assert len(bodies) == 4  # the full body and three fallbacks, at most
    assert _has(bodies[0], "ticket_id", "staff_user")  # the full body
    assert not _has(bodies[1], "ticket_id") and _has(bodies[1], "staff_user")  # without ticket
    assert _has(bodies[2], "ticket_id") and not _has(bodies[2], "staff_user")  # ticket, no receiver
    assert not _has(bodies[3], "ticket_id", "staff_user")  # without both
    assert {key for _body, key in spy.sent} == {f"end-{REF}"}  # the same key every time
    assert audits.count("call_log.ticket_dropped") == 1  # each field audited once, by name
    assert audits.count("call_log.staff_dropped") == 1
    assert writer.state == "refused"


async def test_a_refusal_that_clears_with_the_ticket_dropped_stops_there(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    audits.clear()
    spy = EndTransport(site, lambda body: "ticket_id" in body, "policy_refused")
    async with call_with(site, credential, trusted_credential, spy, staff=None) as (_call, writer):
        await writer.end(disconnected=False)
    bodies = _bodies(spy)
    assert len(bodies) == 2  # no receiver on this call: the body without the ticket is the last
    assert not _has(bodies[1], "ticket_id")
    assert writer.state == "ended"
    assert audits.count("call_log.ticket_dropped") == 1
    assert audits.count("call_log.staff_dropped") == 0


async def test_a_refusal_that_clears_only_without_the_receiver_is_reached_in_order(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    audits.clear()
    spy = EndTransport(site, lambda body: "staff_user" in body, "policy_refused")
    async with call_with(site, credential, trusted_credential, spy) as (_call, writer):
        await writer.end(disconnected=False)
    bodies = _bodies(spy)
    # The fake site also refuses the receiver (no consumed grant) and the ticket (not this
    # session's): the order runs to the last body, which the site accepts.
    assert len(bodies) == 4
    assert _has(bodies[2], "ticket_id") and not _has(bodies[2], "staff_user")
    assert not _has(bodies[3], "ticket_id", "staff_user")
    assert writer.state == "ended"
    assert audits.count("call_log.ticket_dropped") == 1
    assert audits.count("call_log.staff_dropped") == 1


async def test_a_refusal_of_a_body_without_a_ticket_drops_only_the_receiver(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    audits.clear()
    spy = EndTransport(site, lambda body: True, "policy_refused")
    async with call_with(site, credential, trusted_credential, spy) as (call, writer):
        call.runtime.evidence.tickets.clear()  # no ticket of this call: nothing to drop first
        await writer.end(disconnected=False)
    bodies = _bodies(spy)
    assert len(bodies) == 2  # with the receiver, then without it
    assert _has(bodies[0], "staff_user") and not _has(bodies[0], "ticket_id")
    assert not _has(bodies[1], "staff_user")
    assert audits.count("call_log.staff_dropped") == 1
    assert audits.count("call_log.ticket_dropped") == 0


async def test_a_permanent_refusal_keeps_its_present_result_and_is_not_retried_smaller(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    audits.clear()
    spy = EndTransport(site, lambda body: True, "session_expired")
    async with call_with(site, credential, trusted_credential, spy) as (_call, writer):
        await writer.end(disconnected=False)
    assert len(_bodies(spy)) == 1  # no fallback body for a permanent refusal
    assert audits.count("call_log.ticket_dropped") == 0
    assert audits.count("call_log.staff_dropped") == 0
    assert writer.state == "lost"  # the present result of a terminal refusal


async def test_an_uncertain_send_on_a_fallback_body_is_retried_with_that_body_and_the_same_key(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    from receptionist.call_log import CallLogNotConfirmed

    audits.clear()
    spy = EndTransport(
        site,
        lambda body: "ticket_id" in body,
        "policy_refused",
        uncertain=lambda body: "ticket_id" not in body,
    )
    # A ticket and no receiver: the fallback body is the one without the ticket.
    async with call_with(site, credential, trusted_credential, spy, staff=None) as (_call, writer):
        with pytest.raises(CallLogNotConfirmed):
            await writer.end(disconnected=False)  # the fallback body's answer is lost
        spy.uncertain = lambda _body: False  # the finalizer's next call gets an answer
        await writer.end(disconnected=False)
    bodies = _bodies(spy)
    assert len(bodies) == 3  # full (refused), the fallback (lost), the fallback again (answered)
    assert bodies[2] == bodies[1] and "ticket_id" not in bodies[2]  # not the next body early
    assert {key for _body, key in spy.sent} == {f"end-{REF}"}
    assert writer.state == "ended"
