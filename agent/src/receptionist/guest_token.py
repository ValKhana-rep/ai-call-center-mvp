"""The guest call-token endpoint (S1-3, PACKET W3 and 2.2).

``POST /azure-haven/api/call-token`` on the worker's always-on handoff listener mints ONE guest
token for ONE reserved call. The order of work is fixed: every cheap refusal first (flag, method,
query, origin, content type, body size, JSON), then the real client address and the rate limits,
then the campaign admission and the reservation in one ``BEGIN IMMEDIATE`` transaction, and only
then the token. A reservation exists before any usable token does (addendum A-1). A guest token
can start billable work only through :func:`admit_job`, the ``on_request`` hook of the worker: a job
is accepted only when its reservation is RESERVED, its room matches and its claim deadline has not
passed, and the claim is committed before ``accept()``.

Every refusal is the same ``403 {"result":"refused"}`` with ``Cache-Control: no-store``. Nothing
here logs a path, a query, a header value, a token, an admission secret, chat text or environment
values; refusal reasons are fixed codes.
"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import json
import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol

from aiohttp import web

from receptionist.config import GuestTokenSettings, HandoffSettings
from receptionist.guest_context import ContextStore, build_context_block
from receptionist.guest_contract import (
    ADMISSION_MAX,
    AGENT_NAME,
    DISPATCH_META_VERSION,
    GLOBAL_LIMITS,
    GLOBAL_MAX_CALL_S,
    GUEST_BODY_MAX,
    GUEST_ROUTE,
    HISTORY_MAX_TURNS,
    PER_KEY_LIMITS,
    ROLE_GUEST,
    ROLE_WREN,
    TOKEN_TTL_S,
    TURN_MAX_CHARS,
    UNATTRIBUTED_KEY,
)
from receptionist.guest_ledger import Ledger, Refused, Reservation
from receptionist.handoff import livekit_minter
from receptionist.secrets import Secret

if TYPE_CHECKING:  # the worker's job types, for annotations only
    from livekit.agents import JobRequest

logger = logging.getLogger("receptionist.guest")

REFUSED_BODY: Final = b'{"result":"refused"}'
JSON_TYPE: Final = "application/json"
READ_TIMEOUT: Final = 5.0
PREFLIGHT_MAX_AGE: Final = "60"
_REQUEST_KEYS: Final = frozenset({"admission", "history"})
_TURN_KEYS: Final = frozenset({"role", "text"})
_ROLES: Final = frozenset({ROLE_GUEST, ROLE_WREN})
_JOB_KEYS: Final = frozenset({"v", "reservation_id"})
_RESERVATION_ID_LEN: Final = 32


class Untrusted(Exception):
    """The request came from a peer that may not set a client address, or the header is invalid."""


class GuestTokenMinter(Protocol):
    def mint_guest(
        self, *, identity: str, room: str, reservation_id: str, ttl: timedelta, agent_name: str
    ) -> Secret: ...


class RealIpResolver:
    """The client address the rate limits are keyed on (the Serve-hop real_ip).

    The connecting peer must be a trusted proxy. With a forwarding header configured, the rightmost
    value (the one the proxy appended) is used when it parses as an address. A request without the
    header, or with no header configured, falls into the single ``unattributed`` bucket, so the
    global limit applies. Forwarding values from any other peer are never read."""

    def __init__(self, trusted_proxies: Iterable[str], header: str | None) -> None:
        self._networks = tuple(ipaddress.ip_network(p, strict=False) for p in trusted_proxies)
        self._header = header

    def resolve(self, peer: str | None, header_values: list[str]) -> str:
        try:
            address = ipaddress.ip_address(peer or "")
        except ValueError:
            raise Untrusted("peer") from None
        if not any(address in network for network in self._networks):
            raise Untrusted("peer")
        if self._header is None or not header_values:
            return UNATTRIBUTED_KEY
        rightmost = ",".join(header_values).split(",")[-1].strip()
        try:
            return str(ipaddress.ip_address(rightmost))
        except ValueError:
            raise Untrusted("header") from None


class RateLimiter:
    """In-memory sliding windows. An attempt that passes is recorded in its key's bucket and in the
    global bucket. A refused attempt is not recorded, so a blocked client
    cannot extend its block."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._hits: dict[tuple[str, str], deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = self._clock()
        per_key = ("key", key)
        global_bucket = ("global", "")
        with self._lock:
            if not self._window_ok(per_key, now, PER_KEY_LIMITS):
                return False
            if not self._window_ok(global_bucket, now, GLOBAL_LIMITS):
                return False
            for bucket in (per_key, global_bucket):
                self._hits.setdefault(bucket, deque()).append(now)
            return True

    def _window_ok(
        self, bucket: tuple[str, str], now: float, limits: tuple[tuple[int, float], ...]
    ) -> bool:
        hits = self._hits.get(bucket)
        if not hits:
            return True
        longest = max(window for _, window in limits)
        while hits and now - hits[0] >= longest:
            hits.popleft()
        return all(
            sum(1 for stamp in hits if now - stamp < window) < limit for limit, window in limits
        )


def parse_request(data: object) -> tuple[str, list[dict[str, str]]] | None:
    """The exact request shape: ``admission`` and ``history``, nothing else; else ``None``."""
    if not isinstance(data, dict) or set(data) != _REQUEST_KEYS:
        return None
    admission = data["admission"]
    if not isinstance(admission, str) or not 1 <= len(admission) <= ADMISSION_MAX:
        return None
    history = data["history"]
    if not isinstance(history, list) or len(history) > HISTORY_MAX_TURNS:
        return None
    turns: list[dict[str, str]] = []
    for item in history:
        if not isinstance(item, dict) or set(item) != _TURN_KEYS:
            return None
        role, text = item["role"], item["text"]
        if role not in _ROLES or not isinstance(text, str) or len(text) > TURN_MAX_CHARS:
            return None
        turns.append({"role": role, "text": text})
    return admission, turns


def reservation_id_from_metadata(metadata: object) -> str | None:
    """The reservation id in a job's metadata, or ``None``. Exactly ``v`` 1 and the id."""
    if not isinstance(metadata, str):
        return None
    try:
        data = json.loads(metadata)
    except ValueError, RecursionError:
        return None
    if (
        not isinstance(data, dict)
        or set(data) != _JOB_KEYS
        or type(data["v"]) is not int
        or data["v"] != DISPATCH_META_VERSION
    ):
        return None
    rid = data["reservation_id"]
    if not isinstance(rid, str) or len(rid) != _RESERVATION_ID_LEN:
        return None
    if any(ch not in "0123456789abcdef" for ch in rid):
        return None
    return rid


class MaxDuration:
    """The watchdog for one call: when ``limit_s`` has passed it deletes the room, once.

    It is a separate path from ``ctx.shutdown`` (A-16: ``delete_room_on_close`` stays False). The
    clock is injected, so the test drives it without waiting."""

    def __init__(
        self,
        *,
        limit_s: float,
        clock: Callable[[], float],
        delete_room: Callable[[], Any],
    ) -> None:
        self._limit = limit_s
        self._clock = clock
        self._delete_room = delete_room
        self._started: float | None = None
        self._fired = False

    @property
    def fired(self) -> bool:
        return self._fired

    def start(self) -> None:
        self._started = self._clock()

    async def check(self) -> bool:
        """``True`` on the call that fires; later calls return ``False``."""
        if self._fired or self._started is None:
            return False
        if self._clock() - self._started < self._limit:
            return False
        self._fired = True
        try:
            result = self._delete_room()
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # one attempt only; the room deletion is logged, never repeated
            logger.warning("maximum call duration: room deletion failed (%s)", type(exc).__name__)
        return True

    async def watch(self, poll_s: float = 1.0) -> None:
        while not self._fired:
            if await self.check():
                return
            await asyncio.sleep(poll_s)


class GuestTokenEndpoint:
    """The HTTP adapter and the request logic for the guest endpoint."""

    def __init__(
        self,
        settings: GuestTokenSettings,
        *,
        ledger: Ledger,
        store: ContextStore,
        minter: GuestTokenMinter,
        clock: Callable[[], float] = time.time,
        enabled: bool = True,
        resolver: RealIpResolver | None = None,
        limiter: RateLimiter | None = None,
    ) -> None:
        self._settings = settings
        self.ledger = ledger
        self.store = store
        self._minter = minter
        self.clock = clock
        self._enabled = enabled
        self._resolver = resolver or RealIpResolver(
            settings.trusted_proxies, settings.real_ip_header
        )
        self._limiter = limiter or RateLimiter()

    def __repr__(self) -> str:
        return "GuestTokenEndpoint()"  # never the origin, the path or any value

    def add_routes(self, app: web.Application) -> None:
        app.router.add_route("*", GUEST_ROUTE, self.handle)

    # --- responses -----------------------------------------------------------------------------

    def _refused(self, origin: str | None, reason: str) -> web.Response:
        logger.debug("guest call-token refused (%s)", reason)
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if origin == self._settings.origin:
            headers["Access-Control-Allow-Origin"] = origin
            headers["Vary"] = "Origin"
        return web.Response(status=403, body=REFUSED_BODY, content_type=JSON_TYPE, headers=headers)

    def _cors(self, origin: str) -> dict[str, str]:
        return {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Access-Control-Allow-Origin": origin,
            "Vary": "Origin",
        }

    # --- the request ---------------------------------------------------------------------------

    async def handle(self, request: web.Request) -> web.Response:
        if not self._enabled:
            return web.Response(status=404)
        origin = request.headers.get("Origin")
        if request.method == "OPTIONS":
            if origin != self._settings.origin:
                return self._refused(origin, "preflight")
            return web.Response(
                status=204,
                headers={
                    **self._cors(origin),
                    "Access-Control-Allow-Methods": "POST",
                    "Access-Control-Allow-Headers": "Content-Type",
                    "Access-Control-Max-Age": PREFLIGHT_MAX_AGE,
                },
            )
        if request.method != "POST":
            return self._refused(origin, "method")
        if request.query_string:
            return self._refused(origin, "query")
        if origin != self._settings.origin:
            return self._refused(origin, "origin")
        content_type = (request.headers.get("Content-Type") or "").split(";", 1)[0]
        if content_type.strip().lower() != JSON_TYPE:
            return self._refused(origin, "content_type")
        if request.content_length is not None and request.content_length > GUEST_BODY_MAX:
            return self._refused(origin, "body_size")
        try:
            raw = await asyncio.wait_for(request.read(), READ_TIMEOUT)
        except Exception:  # too large, unreadable or slow: one constant refusal
            return self._refused(origin, "body_read")
        if len(raw) > GUEST_BODY_MAX:
            return self._refused(origin, "body_size")
        try:
            data = json.loads(raw)
        except ValueError, RecursionError:
            return self._refused(origin, "json")

        try:
            key = self._resolver.resolve(
                request.remote, request.headers.getall(self._settings.real_ip_header or "", [])
            )
        except Untrusted:
            return self._refused(origin, "peer")
        if not self._limiter.allow(key):
            return self._refused(origin, "rate")

        parsed = parse_request(data)
        if parsed is None:
            return self._refused(origin, "shape")
        admission, history = parsed
        # The block is built before anything is written to the ledger.
        block = build_context_block(history)
        try:
            reservation = await asyncio.to_thread(self._reserve, admission)
        except Refused as exc:
            return self._refused(origin, str(exc))
        except Exception as exc:  # the ledger is unavailable: fail closed
            logger.error("guest reservation failed (%s)", type(exc).__name__)
            return self._refused(origin, "ledger")

        try:
            token = await asyncio.to_thread(self._mint, reservation)
        except Exception as exc:
            logger.error("guest token not minted (%s)", type(exc).__name__)
            await self._release(reservation.id)
            return self._refused(origin, "mint")
        if block:
            self.store.put(reservation.id, block)
        body = json.dumps(
            {"url": self._settings.livekit_url, "token": token.reveal()}, separators=(",", ":")
        ).encode()
        return web.Response(
            status=200,
            body=body,
            content_type=JSON_TYPE,
            headers=self._cors(origin or ""),
        )

    def _reserve(self, admission: str) -> Reservation:
        now = self.clock()
        self.ledger.reconcile(now=now, startup=False)  # before each mint (PACKET 2.2)
        return self.ledger.reserve(
            admission,
            campaign=self._settings.campaign,
            max_concurrent=self._settings.max_concurrent,
            now=now,
        )

    def _mint(self, reservation: Reservation) -> Secret:
        return self._minter.mint_guest(
            identity=reservation.identity,
            room=reservation.room,
            reservation_id=reservation.id,
            ttl=timedelta(seconds=TOKEN_TTL_S),
            agent_name=AGENT_NAME,
        )

    async def _release(self, reservation_id: str) -> None:
        try:
            await asyncio.to_thread(self.ledger.release, reservation_id)
        except Exception as exc:
            logger.error("guest reservation not released (%s)", type(exc).__name__)


# --- the worker side: one active endpoint per process, used by the job hooks ----------------

_ACTIVE: GuestTokenEndpoint | None = None


def activate(endpoint: GuestTokenEndpoint | None) -> None:
    global _ACTIVE
    _ACTIVE = endpoint


def active() -> GuestTokenEndpoint | None:
    return _ACTIVE


async def admit_job(req: JobRequest) -> None:
    """``on_request`` hook: the only way to start billable work. Accepts a job only for a RESERVED
    reservation whose room, agent and claim deadline match; every other case, and every error,
    rejects with ``terminate=True``."""
    endpoint = _ACTIVE
    admitted = False
    if endpoint is not None:
        try:
            rid = reservation_id_from_metadata(req.job.metadata)
            if rid is not None:
                admitted = await asyncio.to_thread(
                    endpoint.ledger.claim,
                    rid,
                    room=req.room.name,
                    agent_name=req.agent_name,
                    job_id=req.id,
                    now=endpoint.clock(),
                )
        except Exception as exc:
            logger.warning("job not admitted (%s)", type(exc).__name__)
            admitted = False
    if not admitted:
        await req.reject(terminate=True)
        return
    await req.accept()


async def finish_guest(reservation_id: str) -> None:
    """Settle a call's reservation at shutdown. Idempotent; a no-op without an active endpoint."""
    endpoint = _ACTIVE
    if endpoint is None:
        return
    try:
        await asyncio.to_thread(endpoint.ledger.finalize, reservation_id, now=endpoint.clock())
    except Exception as exc:
        logger.error("guest reservation not settled (%s)", type(exc).__name__)


def take_guest_context(reservation_id: str) -> str | None:
    endpoint = _ACTIVE
    return None if endpoint is None else endpoint.store.take(reservation_id)


async def guest_call_limit_s(reservation_id: str) -> float | None:
    """The call's maximum duration: its scenario cap, never more than the global maximum."""
    endpoint = _ACTIVE
    if endpoint is None:
        return None
    minutes = await asyncio.to_thread(endpoint.ledger.reservation_minutes, reservation_id)
    if minutes is None:
        return None
    return float(min(minutes * 60, GLOBAL_MAX_CALL_S))


def build_guest_endpoint(
    settings: GuestTokenSettings,
    handoff: HandoffSettings,
    *,
    clock: Callable[[], float] = time.time,
) -> GuestTokenEndpoint:
    """Open the ledger, reconcile it at worker start (CLAIMED becomes ORPHANED), and make this the
    active endpoint. Called before the listener starts, so no request is served before it."""
    path = Path(settings.ledger_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ledger = Ledger(path, clock=clock)
    ledger.init()
    ledger.ensure_campaign(settings.campaign)
    counts = ledger.reconcile(now=clock(), startup=True)
    logger.info(
        "guest ledger reconciled at start (released %d, orphaned %d)",
        counts["released"],
        counts["orphaned"],
    )
    endpoint = GuestTokenEndpoint(
        settings,
        ledger=ledger,
        store=ContextStore(),
        minter=livekit_minter(handoff),
        clock=clock,
    )
    activate(endpoint)
    return endpoint
