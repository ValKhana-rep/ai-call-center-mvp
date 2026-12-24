"""Helpers for the S1-3 and S1-3a guest call-token tests. Synthetic data only; no socket is opened.

The ledger lives in ``tmp_path``, time is an injected clock, and requests are aiohttp mocked
requests. Every secret here is a MARKER value or a synthetic key that must never reach a log or a
response body. The admission key is built at runtime and never written as a token literal.
"""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Final
from unittest import mock

from aiohttp import web
from aiohttp.streams import StreamReader
from aiohttp.test_utils import make_mocked_request

from receptionist.config import GuestTokenSettings
from receptionist.guest_admission import sign_admission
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
# 32 synthetic bytes; the text is what the operator's secret file holds (base64url, no padding).
ADMISSION_KEY_RAW: Final = b"acc-s1-3a-vector-key-not-secret!"
ADMISSION_KEY_TEXT: Final = base64.urlsafe_b64encode(ADMISSION_KEY_RAW).rstrip(b"=").decode("ascii")
RUN: Final = "acc-ah-protocol-r1-20261218"
DROP: Final = object()  # admission_token(..., field=DROP) removes that claim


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
        "admission_key": Secret(ADMISSION_KEY_TEXT),
    }
    return GuestTokenSettings(**{**fields, **overrides})


def ledger_at(tmp_path: Path, clock: Clock) -> Ledger:
    ledger = Ledger(tmp_path / "guest-ledger.sqlite3", clock=clock)
    ledger.init()
    ledger.ensure_campaign(CAMPAIGN)
    return ledger


def admission_token(
    clock: Callable[[], float],
    *,
    run: str = RUN,
    round: object = 1,
    scenario: str = "AH-01",
    kind: str = "protocol",
    max_call_s: int = 360,
    key: bytes = ADMISSION_KEY_RAW,
    lifetime: int = 300,
    **overrides: object,
) -> str:
    """A signed admission (campaign-admission.claims.schema.json) with a fresh jti. ``overrides``
    replace claims; ``DROP`` removes one. The claims are not validated: tests sign bad ones."""
    iat = int(clock())
    claims: dict[str, object] = {
        "iss": "acc-harness",
        "aud": "acc-call-admission",
        "iat": iat,
        "nbf": iat,
        "exp": iat + lifetime,
        "jti": secrets.token_urlsafe(16),
        "run": run,
        "round": round,
        "scenario": scenario,
        "kind": kind,
        "max_call_s": max_call_s,
    }
    claims.update(overrides)
    for name in [name for name, value in claims.items() if value is DROP]:
        del claims[name]
    return sign_admission(claims, key)


def claims_of(token: str) -> dict[str, Any]:
    """The payload of a token, for tests that need its jti (test use only)."""
    payload = token.split(".")[1]
    raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    return dict(json.loads(raw))


def endpoint_for(
    ledger: Ledger,
    clock: Clock,
    *,
    settings: GuestTokenSettings | None = None,
    minter: Any | None = None,
    enabled: bool = True,
    resolver: RealIpResolver | None = None,
    limiter: RateLimiter | None = None,
    **extra: Any,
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
        **extra,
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
