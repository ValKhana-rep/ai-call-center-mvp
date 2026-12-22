"""Synthetic R3 fixtures: a call whose session is started by the runtime (no seeded token)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx2

from receptionist.call_log import CallLogWriter
from receptionist.config import ApiCredential, VoiceInfo
from receptionist.contract import SessionOutcome
from receptionist.frappe_client import FrappeClient, SessionContext
from receptionist.session_runtime import SessionRuntime
from tests.conftest import BASE_URL
from tests.contract_fake import FakeSite

CONTACT = "CONT-SYN-0001"  # the same synthetic Contact as tests.booking_support
CALLER_EMAIL = "caller.synthetic@example.test"
UNKNOWN_EMAIL = "nobody.synthetic@example.test"
CALLER_PHONE = "+1 (876) 555-0100"

START = "/api/method/ai_call_center.api.session.start_session"
END = "/api/method/ai_call_center.api.session.end_session"
START_LOG = "/api/method/ai_call_center.api.calls.start_call_log"
END_LOG = "/api/method/ai_call_center.api.calls.end_call_log"
VERIFY = "/api/method/ai_call_center.api.verification.verify_customer"
COMPLETE = "/api/method/ai_call_center.api.verification.complete_verification"
KB = "/api/method/ai_call_center.api.kb.search_kb"


def seed_contacts(site: FakeSite) -> None:
    site.add_contact(CALLER_EMAIL, CONTACT)
    site.add_contact(CALLER_PHONE, CONTACT)


@dataclass
class Call:
    """One call's clients (conversational + trusted, sharing one session context), runtime and
    call log writer (not started: a test that needs the connect calls ``writer.start()``)."""

    client: FrappeClient
    trusted: FrappeClient
    runtime: SessionRuntime
    writer: CallLogWriter


async def connect_log(call: Call) -> None:
    """The call log's start at connect, awaited here so the start request is not left in flight
    (a scripted failure in a test then hits the request under test, not the start)."""
    call.writer.start()
    await call.writer._await_start()  # the test helper waits for the tracked start task


async def finish(call: Call, *, disconnected: bool = False) -> SessionOutcome:
    """The call's true end, as the finalization runs it: the call log end, then end_session."""
    await call.writer.end(disconnected=disconnected)
    return await call.runtime.close(disconnected=disconnected)


@asynccontextmanager
async def open_call(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    *,
    ref: str = "room-synthetic-0001",
    start: bool = True,
    voice: VoiceInfo | None = None,
    client_transport: httpx2.AsyncBaseTransport | None = None,
) -> AsyncIterator[Call]:
    context = SessionContext()
    async with (
        FrappeClient(
            BASE_URL,
            credential,
            session=context,
            transport=client_transport or site.transport(),
        ) as client,
        FrappeClient(
            BASE_URL, trusted_credential, session=context, transport=site.transport()
        ) as trusted,
    ):
        runtime = SessionRuntime(
            client, trusted, external_session_ref=ref, clock=lambda: site.now, voice=voice
        )
        writer = CallLogWriter(trusted, runtime, call_key=ref, clock=lambda: site.now)
        if start:
            assert await runtime.start()
        yield Call(client, trusted, runtime, writer)


def token_of(call: Call) -> str:
    token = call.client.session.token
    assert token is not None
    return token.reveal()
