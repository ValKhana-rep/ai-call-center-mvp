"""Wire-level holds: the fake site has already processed the request when the response is held,
the interval in which a reply is lost or late (not merely a call that has not been sent yet)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx2

from receptionist.config import ApiCredential
from receptionist.frappe_client import FrappeClient, SessionContext
from receptionist.secrets import Secret
from tests.conftest import BASE_URL, SESSION_TOKEN
from tests.contract_fake import FakeSite


class Hold:
    """Holds the response of the ``nth`` (0-based) request whose path ends with ``suffix`` until
    :meth:`release`; the fake has processed that request before it is held."""

    def __init__(self, site: FakeSite, suffix: str, *, nth: int = 0) -> None:
        self._site = site
        self._suffix = suffix
        self._nth = nth
        self._seen = 0
        self.entered = asyncio.Event()
        self._release = asyncio.Event()

    def release(self) -> None:
        self._release.set()

    def transport(self) -> httpx2.MockTransport:
        async def handler(request: httpx2.Request) -> httpx2.Response:
            response = self._site.handle(request)
            if request.url.path.endswith(self._suffix):
                index, self._seen = self._seen, self._seen + 1
                if index == self._nth:
                    self.entered.set()
                    await self._release.wait()
            return response

        return httpx2.MockTransport(handler)


@asynccontextmanager
async def held_clients(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    *,
    client_hold: Hold | None = None,
    trusted_hold: Hold | None = None,
) -> AsyncIterator[tuple[FrappeClient, FrappeClient]]:
    """The conversational and trusted-runtime clients (one shared session), optionally with a
    held response on either."""
    context = SessionContext(Secret(SESSION_TOKEN))
    async with (
        FrappeClient(
            BASE_URL,
            credential,
            session=context,
            transport=client_hold.transport() if client_hold else site.transport(),
        ) as client,
        FrappeClient(
            BASE_URL,
            trusted_credential,
            session=context,
            transport=trusted_hold.transport() if trusted_hold else site.transport(),
        ) as trusted,
    ):
        yield client, trusted
