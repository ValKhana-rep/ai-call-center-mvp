"""H and H2: a draining worker answers no new guest. Also in the drain the SDK starts by itself
when it gives up on LiveKit: ``server.draining`` is true there and our listener, on its own
thread, is still served."""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path
from typing import Any

import pytest
from livekit.agents import AgentServer, JobContext

from tests.guest_support import (
    Clock,
    admission_token,
    body_of,
    endpoint_for,
    ledger_at,
    post,
    reservation_rows,
)
from tests.test_guest_token import error_of


async def test_a_draining_worker_answers_503_and_reserves_nothing(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    draining = [False]
    endpoint = endpoint_for(ledger, clock, draining=lambda: draining[0])
    assert (await endpoint.handle(post(body_of(admission_token(clock))))).status == 201
    draining[0] = True
    before = len(reservation_rows(ledger))
    response = await endpoint.handle(post(body_of(admission_token(clock))))
    assert response.status == 503 and error_of(response) == {"error": "unavailable"}
    assert len(reservation_rows(ledger)) == before


async def _job(_ctx: JobContext) -> None:
    return None


_RESOLVE = socket.getaddrinfo  # read at import, before the hermetic guard replaces it


async def test_the_drain_after_giving_up_on_livekit_is_a_drain_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def loopback_only(host: Any, *args: Any, **kwargs: Any) -> Any:
        assert host in ("127.0.0.1", None), host
        return _RESOLVE(host, *args, **kwargs)

    # The worker's own health server needs it; every outbound connection stays blocked, which
    # is how LiveKit is lost here.
    monkeypatch.setattr(socket, "getaddrinfo", loopback_only)
    server = AgentServer(
        ws_url="ws://127.0.0.1:9",
        api_key="synthetic-key",
        api_secret="synthetic-secret-of-enough-length-for-a-test",
        max_retry=0,
        host="127.0.0.1",
        port=0,
        num_idle_processes=0,
    )
    server.rtc_session(_job)
    # As the SDK's command line does: the run fails, and then it drains (cli/cli.py).
    async with asyncio.timeout(20):
        try:
            await server.run(devmode=True, unregistered=False)
        except RuntimeError as exc:
            assert "failed to connect to livekit" in str(exc)
        else:
            raise AssertionError("the run did not give up")
        assert not server.draining
        await server.drain()
    assert server.draining
    await server.aclose()
