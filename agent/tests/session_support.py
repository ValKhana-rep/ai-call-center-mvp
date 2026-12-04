"""Synthetic R3 fixtures: a call whose session is started by the runtime (no seeded token)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx2

from receptionist.config import ApiCredential, VoiceInfo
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
LOG = "/api/method/ai_call_center.api.calls.log_call"
VERIFY = "/api/method/ai_call_center.api.verification.verify_customer"
READ = "/api/method/ai_call_center.api.verification.read_verification_token"
COMPLETE = "/api/method/ai_call_center.api.verification.complete_verification"
KB = "/api/method/ai_call_center.api.kb.search_kb"


def seed_contacts(site: FakeSite) -> None:
    site.add_contact(CALLER_EMAIL, CONTACT)
    site.add_contact(CALLER_PHONE, CONTACT)


@dataclass
class Call:
    """One call's clients (conversational + trusted, sharing one session context) and runtime."""

    client: FrappeClient
    trusted: FrappeClient
    runtime: SessionRuntime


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
        if start:
            assert await runtime.start()
        yield Call(client, trusted, runtime)


def token_of(call: Call) -> str:
    token = call.client.session.token
    assert token is not None
    return token.reveal()
