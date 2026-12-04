"""Shared fixtures. Synthetic data only; no network (the Frappe API is an in-process fake)."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from receptionist.config import ApiCredential
from receptionist.frappe_client import FrappeClient, SessionContext
from receptionist.secrets import Secret
from tests.contract_fake import (
    AI_RECEPTIONIST,
    AI_TRUSTED_RUNTIME,
    Article,
    FakeSessionState,
    FakeSite,
)

BASE_URL = "https://frappe.invalid"
# Synthetic markers: each must never appear in logs, tool schemas, tool results or exceptions.
RECEPTIONIST_KEY = "MARKER-receptionist-key"
RECEPTIONIST_SECRET = "MARKER-receptionist-secret"
SESSION_TOKEN = "MARKER-ai-session-token"
TRUSTED_KEY = "MARKER-trusted-runtime-key"
TRUSTED_SECRET = "MARKER-trusted-runtime-secret"
# Prefix of every confirmation token the contract fake issues (contract_fake.CONFIRMATION_PREFIX).
CONFIRMATION_MARKER = "MARKER-confirmation-"
# Secret part of every session credential the fake issues, original and rotated
# (contract_fake.SESSION_SECRET_PREFIX), and every challenge ID (contract_fake.CHALLENGE_PREFIX).
# Verification codes are 6 digits: leak tests check each issued code separately.
SESSION_SECRET_MARKER = "MARKER-session-secret-"
CHALLENGE_MARKER = "MARKER-challenge-"
# HANDOFF-01: the handoff grant secret the fake issues (contract_fake.HANDOFF_TOKEN_PREFIX), the
# room token the test minter returns, and the worker's LiveKit credentials: none may reach a log,
# a tool result, the model's chat context or the call-log summary.
HANDOFF_MARKER = "MARKER-handoff-"
ROOM_TOKEN_MARKER = "MARKER-room-token-"
LIVEKIT_KEY = "MARKER-livekit-key"
LIVEKIT_SECRET = "MARKER-livekit-secret-synthetic-0123456789"
MARKERS = (
    RECEPTIONIST_KEY,
    RECEPTIONIST_SECRET,
    SESSION_TOKEN,
    TRUSTED_KEY,
    TRUSTED_SECRET,
    CONFIRMATION_MARKER,
    SESSION_SECRET_MARKER,
    CHALLENGE_MARKER,
    HANDOFF_MARKER,
    ROOM_TOKEN_MARKER,
    LIVEKIT_KEY,
    LIVEKIT_SECRET,
)

ARTICLES = [
    Article(
        "KB-0001",
        "Opening hours",
        "We are open Monday to Friday from 9 am to 5 pm and closed on public holidays.",
    ),
    Article("KB-0002", "Parking", "Free parking is available behind the building."),
    Article("KB-0003", "Draft pricing", "Unpublished draft about opening hours.", status="Draft"),
    # Published, but its current text is not the approved revision (OC-14).
    Article(
        "KB-0004", "Holiday hours", "Edited, not yet reapproved holiday hours.", approved=False
    ),
]


@pytest.fixture
def site() -> FakeSite:
    fake = FakeSite(articles=list(ARTICLES))
    fake.add_principal(RECEPTIONIST_KEY, RECEPTIONIST_SECRET, "ai-receptionist", AI_RECEPTIONIST)
    fake.add_principal(TRUSTED_KEY, TRUSTED_SECRET, "ai-trusted-runtime", AI_TRUSTED_RUNTIME)
    fake.sessions[SESSION_TOKEN] = FakeSessionState()  # anonymous until verified (R3)
    return fake


@pytest.fixture
def credential() -> ApiCredential:
    return ApiCredential(
        principal="ai-receptionist",
        api_key=Secret(RECEPTIONIST_KEY),
        api_secret=Secret(RECEPTIONIST_SECRET),
    )


@pytest.fixture
async def client(site: FakeSite, credential: ApiCredential) -> AsyncIterator[FrappeClient]:
    async with FrappeClient(
        BASE_URL,
        credential,
        session=SessionContext(Secret(SESSION_TOKEN)),
        transport=site.transport(),
    ) as frappe:
        yield frappe


@pytest.fixture
def trusted_credential() -> ApiCredential:
    return ApiCredential(
        principal="ai-trusted-runtime",
        api_key=Secret(TRUSTED_KEY),
        api_secret=Secret(TRUSTED_SECRET),
    )


@pytest.fixture
async def trusted(
    site: FakeSite, trusted_credential: ApiCredential, client: FrappeClient
) -> AsyncIterator[FrappeClient]:
    """The trusted-runtime principal's client, sharing the conversation's session."""
    async with FrappeClient(
        BASE_URL, trusted_credential, session=client.session, transport=site.transport()
    ) as frappe:
        yield frappe


class NetworkBlockedError(RuntimeError):
    pass


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test is hermetic: any outbound IP connection or DNS lookup fails the test."""
    import socket
    import sys

    real_connect = socket.socket.connect

    def guarded_connect(self: socket.socket, address: object) -> None:
        if self.family in (socket.AF_INET, socket.AF_INET6):
            raise NetworkBlockedError("network access attempted in a hermetic test")
        real_connect(self, address)  # type: ignore[arg-type]

    def guarded_getaddrinfo(*args: object, **kwargs: object) -> object:
        raise NetworkBlockedError("DNS lookup attempted in a hermetic test")

    if sys.platform == "win32":
        # Windows uses a private loopback listener for its event loop socketpair.
        def local_socketpair() -> tuple[socket.socket, socket.socket]:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                real_connect(client, listener.getsockname())
                server, _ = listener.accept()
                return server, client
            except BaseException:
                client.close()
                raise
            finally:
                listener.close()

        monkeypatch.setattr(socket, "socketpair", local_socketpair)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)


@pytest.fixture(autouse=True)
def _restore_sdk_rpc_tracing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker neutralizes the SDK's RPC tracing installer for its process; tests that do so
    (or that need the real installer as a control) get the original back afterwards."""
    from livekit.agents.telemetry import rpc as rpc_tracing

    monkeypatch.setattr(rpc_tracing, "install", rpc_tracing.install)
