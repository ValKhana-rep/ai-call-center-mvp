"""S1-4c F1 (security review of PR C, item A): ``session.end_session`` is sent exactly once.

``end_session`` is unkeyed, so the client cannot retry it safely. The runtime decides from what it
knows: a cancel BEFORE the request reached the transport leaves the end unsent, so the shutdown's
close sends it once; a cancel WHILE the request is in flight or after it left is an unknown outcome,
and the end is not sent again (the server's session expiry closes a session whose end was lost).

The trusted client is the real ``FrappeClient`` over the fake site, wrapped so a test can hold the
end before it is sent; a transport spy counts the end requests that reach the transport.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast

import httpx2
import pytest

from receptionist.config import ApiCredential
from receptionist.frappe_client import FrappeClient, SessionContext
from receptionist.session_runtime import END_METHOD, SessionRuntime
from tests.conftest import BASE_URL
from tests.contract_fake import FakeSite


class EndSpy(httpx2.AsyncBaseTransport):
    """Counts the end requests that reach the transport; can hold one in flight."""

    def __init__(self, inner: httpx2.AsyncBaseTransport) -> None:
        self._inner = inner
        self.ends = 0
        self.in_flight = asyncio.Event()
        self.hold: asyncio.Event | None = None

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if "end_session" in request.url.path:
            self.ends += 1
            self.in_flight.set()
            if self.hold is not None:
                await self.hold.wait()
        return await self._inner.handle_async_request(request)


class GatedTrusted:
    """The trusted client, with the end held before it is sent when a test asks for it."""

    def __init__(self, inner: FrappeClient) -> None:
        self._inner = inner
        self.before_end: asyncio.Event | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def call(self, method: str, params: Any = None, **kwargs: Any) -> Any:
        if method == END_METHOD and self.before_end is not None:
            await self.before_end.wait()
        return await self._inner.call(method, params, **kwargs)


@asynccontextmanager
async def started(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> AsyncIterator[tuple[SessionRuntime, GatedTrusted, EndSpy]]:
    context = SessionContext()
    spy = EndSpy(site.transport())
    async with (
        FrappeClient(BASE_URL, credential, session=context, transport=site.transport()) as client,
        FrappeClient(
            BASE_URL, trusted_credential, session=context, transport=spy
        ) as trusted_client,
    ):
        trusted = GatedTrusted(trusted_client)
        runtime = SessionRuntime(
            client,
            cast(FrappeClient, trusted),  # the wrapper answers every client call the runtime makes
            external_session_ref="room-synthetic-end-once",
            clock=lambda: site.now,
        )
        assert await runtime.start()
        yield runtime, trusted, spy


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def test_a_cancel_before_the_end_is_sent_leaves_it_for_the_shutdown_to_send_once(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with started(site, credential, trusted_credential) as (runtime, trusted, spy):
        trusted.before_end = asyncio.Event()  # the request has not left yet
        task = asyncio.ensure_future(runtime.close())
        await _settle()
        task.cancel()  # the finalize deadline: cancelled before the request left
        with pytest.raises(asyncio.CancelledError):
            await task
        assert spy.ends == 0
        assert str(runtime.state) == "active"  # nothing settled: the end is still to be sent
        trusted.before_end = None
        outcome = await runtime.close()  # the shutdown step
        assert outcome is not None
        assert spy.ends == 1  # sent once, by the shutdown
        assert runtime.state == "ended"


async def test_a_cancel_while_the_end_is_in_flight_is_not_sent_again(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with started(site, credential, trusted_credential) as (runtime, _trusted, spy):
        spy.hold = asyncio.Event()  # the request reaches the transport and stays there
        task = asyncio.ensure_future(runtime.close())
        await asyncio.wait_for(spy.in_flight.wait(), 2)
        task.cancel()  # the request has left: its answer is unknown
        with pytest.raises(asyncio.CancelledError):
            await task
        spy.hold = None
        await runtime.close()  # the shutdown step: nothing is sent again
        assert spy.ends == 1
        assert runtime.state == "ended"


async def test_repeated_closes_send_the_end_once(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with started(site, credential, trusted_credential) as (runtime, _trusted, spy):
        first = await runtime.close()
        second = await runtime.close()
        third = await runtime.close()
        assert first == second == third
        assert spy.ends == 1


async def test_concurrent_closes_send_the_end_once(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with started(site, credential, trusted_credential) as (runtime, trusted, spy):
        trusted.before_end = asyncio.Event()
        first = asyncio.ensure_future(runtime.close())
        second = asyncio.ensure_future(runtime.close())
        await _settle()
        trusted.before_end.set()
        await asyncio.wait_for(asyncio.gather(first, second), 2)
        assert spy.ends == 1
