"""Helpers for the S1-3 guest call-token tests. Synthetic data only; no socket is opened.

The ledger lives in ``tmp_path``, time is an injected clock, and requests are aiohttp mocked
requests. Every secret here is a MARKER value that must never reach a log or a response body.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest import mock

from aiohttp import web
from aiohttp.streams import StreamReader
from aiohttp.test_utils import make_mocked_request

from receptionist.config import GuestTokenSettings
from receptionist.guest_context import ContextStore
from receptionist.guest_contract import CAMPAIGN_DEFAULT, GUEST_BODY_MAX, GUEST_ROUTE
from receptionist.guest_ledger import Ledger
from receptionist.guest_token import GuestTokenEndpoint, RateLimiter, RealIpResolver
from receptionist.handoff import LiveKitTokenMinter
from receptionist.secrets import Secret

ORIGIN = "https://site.example.test"  # synthetic
OTHER_ORIGIN = "https://other.example.test"
LIVEKIT_URL = "wss://livekit.example.test"  # synthetic
LIVEKIT_KEY = "MARKER-livekit-key"
LIVEKIT_SECRET = "MARKER-livekit-secret-synthetic-0123456789"
CAMPAIGN = CAMPAIGN_DEFAULT
TRUSTED_PEER = "127.0.0.1"
OUTSIDE_PEER = "203.0.113.9"  # documentation range
JSON = "application/json"
HISTORY_TEXT = "MARKER-history-text-do-not-leak"


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_settings(**overrides: Any) -> GuestTokenSettings:
    fields: dict[str, Any] = {
        "origins": (ORIGIN,),
        "trusted_proxies": ("127.0.0.1/32", "::1/128"),
        "real_ip_header": None,
        "max_concurrent": 1,
        "campaign": CAMPAIGN,
        "ledger_path": "unused-in-tests",
        "livekit_url": LIVEKIT_URL,
    }
    return GuestTokenSettings(**{**fields, **overrides})


def ledger_at(tmp_path: Path, clock: Clock) -> Ledger:
    ledger = Ledger(tmp_path / "guest-ledger.sqlite3", clock=clock)
    ledger.init()
    ledger.ensure_campaign(CAMPAIGN)
    return ledger


def admit(
    ledger: Ledger,
    tmp_path: Path,
    *,
    scenario: str = "AH-01",
    run: str = "run-1",
    campaign: str = CAMPAIGN,
    name: str | None = None,
) -> str:
    """One admission; returns its secret (read back from the mode-600 file the CLI writes)."""
    out = tmp_path / (name or f"admission-{len(list(tmp_path.glob('admission-*')))}.txt")
    ledger.admit(campaign=campaign, run=run, scenario=scenario, out=out)
    return out.read_text(encoding="utf-8").strip()


def endpoint_for(
    ledger: Ledger,
    clock: Clock,
    *,
    settings: GuestTokenSettings | None = None,
    minter: Any | None = None,
    enabled: bool = True,
    resolver: RealIpResolver | None = None,
    limiter: RateLimiter | None = None,
) -> GuestTokenEndpoint:
    return GuestTokenEndpoint(
        settings or make_settings(),
        ledger=ledger,
        store=ContextStore(clock=clock),
        minter=minter or real_minter(),
        clock=clock,
        enabled=enabled,
        resolver=resolver,
        limiter=limiter or RateLimiter(clock=clock),
    )


def real_minter() -> LiveKitTokenMinter:
    return LiveKitTokenMinter(Secret(LIVEKIT_KEY), Secret(LIVEKIT_SECRET))


def body_of(admission: str, history: list[dict[str, str]] | None = None) -> bytes:
    """A contract request (call-token.request.schema.json); ``chat`` only when history is given."""
    data: dict[str, Any] = {"v": 1, "admission": admission}
    if history is not None:
        data["chat"] = {"v": 1, "turns": history, "dropped_turns": 0}
    return json.dumps(data).encode()


def post(
    body: bytes | None,
    *,
    headers: Mapping[str, str] | None = None,
    method: str = "POST",
    path: str = GUEST_ROUTE,
    peer: str | None = TRUSTED_PEER,
) -> web.Request:
    base: dict[str, str] = {"Origin": ORIGIN, "Content-Type": JSON}
    if body is not None:
        base["Content-Length"] = str(len(body))
    base.update(headers or {})
    loop = asyncio.get_running_loop()
    stream = StreamReader(mock.Mock(_reading_paused=False), 2**17, loop=loop)
    if body is not None:
        stream.feed_data(body)
    stream.feed_eof()
    # The peer address is the protocol peername: the only way a mocked request carries one.
    protocol = mock.Mock(peername=(peer, 40000) if peer is not None else None)
    return make_mocked_request(
        method,
        path,
        headers=base,
        payload=stream,
        client_max_size=GUEST_BODY_MAX,
        protocol=protocol,
    )


def reservation_rows(ledger: Ledger) -> list[Mapping[str, Any]]:
    """Every reservation row, for asserting what was and was not written (test use only)."""
    import sqlite3

    conn = sqlite3.connect(ledger._path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM reservation ORDER BY created_at")]
    finally:
        conn.close()
