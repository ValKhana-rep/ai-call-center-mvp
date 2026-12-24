"""The guest call-token endpoint (S1-3, call-token-api.md sections 1 to 4 and 6).

``POST /azure-haven/api/call-token`` on the worker's always-on handoff listener mints ONE guest
token for ONE reserved call. The order of work is fixed: every cheap refusal first (method, query,
origin, content type, body size), then the real client address, the body and its schema, then the
campaign admission's signature and claims (no ledger access). Only a request whose admission
verifies is charged against the rate limits (the global and per-client buckets), so a malformed or
unsigned request never consumes a shared bucket. Then the reservation in one ``BEGIN IMMEDIATE``
transaction, and only then the token. A reservation exists before any usable token does (addendum
A-1). A guest token can start billable work only through :func:`admit_job`, the ``on_request`` hook
of the worker: a job is accepted only when its reservation is RESERVED, its room matches, its claim
deadline has not passed and its context reference (if any) is bound to that reservation and room;
the claim is committed before ``accept()``.

Every refusal is ``{"error": "<code>"}`` with ``Cache-Control: no-store``, and the code is one of
the contract's fixed codes (call-token.error.schema.json). Nothing here logs a path, a query, a
header value, a token, an admission JWT, chat text or environment values.
"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import json
import logging
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NamedTuple, Protocol

from aiohttp import web

from receptionist.config import GuestTokenSettings, HandoffSettings
from receptionist.guest_admission import (
    AdmissionInvalid,
    admission_key_bytes,
    verify_admission,
)
from receptionist.guest_context import ContextStore, build_context_block
from receptionist.guest_contract import (
    ADMISSION_MAX,
    ADMISSION_MIN,
    ADMISSION_PATTERN,
    AGENT_NAME,
    CONTRACT_NAME,
    DISPATCH_META_VERSION,
    GLOBAL_LIMITS,
    GLOBAL_MAX_CALL_S,
    GUEST_BODY_MAX,
    GUEST_ROUTE,
    HISTORY_MAX_TURNS,
    PAGE_MAX,
    PER_KEY_LIMITS,
    RESERVATION_REF_PREFIX,
    ROLE_GUEST,
    ROLE_WREN,
    TOKEN_TTL_S,
    TURN_MAX_CHARS,
    UNATTRIBUTED_KEY,
)
from receptionist.guest_ledger import Ledger, MeasuredUsage, Refused, Reservation
from receptionist.handoff import livekit_minter
from receptionist.ids import is_ulid
from receptionist.secrets import Secret

if TYPE_CHECKING:  # the worker's job types, for annotations only
    from livekit.agents import JobRequest

logger = logging.getLogger("receptionist.guest")

JSON_TYPE: Final = "application/json"
READ_TIMEOUT: Final = 5.0
PREFLIGHT_MAX_AGE: Final = "60"
RETRY_AFTER_S: Final = 60  # the length of the per-client and global minute windows
REQUEST_VERSION: Final = 1
MAX_CHAT_DROPPED: Final = 100_000
_REQUEST_KEYS: Final = frozenset({"v", "admission", "chat", "page"})
_CHAT_KEYS: Final = frozenset({"v", "turns", "dropped_turns"})
_TURN_KEYS: Final = frozenset({"role", "text"})
_JOB_KEYS: Final = frozenset({"v", "reservation", "ctx"})
_ROLES: Final = frozenset({ROLE_GUEST, ROLE_WREN})
_PAGE: Final = re.compile(r"/[A-Za-z0-9/_.-]*")
_ADMISSION: Final = re.compile(ADMISSION_PATTERN)
_CONTEXT_REF: Final = re.compile(r"ctx-[A-Za-z0-9_-]{22}")
_CHARSETS: Final = frozenset({"utf-8", "utf8"})

# Ledger refusal reason -> (HTTP status, error code). An unknown reason is unavailable.
_LEDGER_REFUSALS: Final[dict[str, tuple[int, str]]] = {
    "admission_used": (403, "admission_used"),
    "campaign_halted": (503, "reconciliation_pending"),
    "ambiguous_pending": (503, "reconciliation_pending"),
    "concurrency": (503, "capacity"),
    "cap_calls": (503, "budget_exhausted"),
    "cap_reruns": (503, "budget_exhausted"),
    "cap_calls_per_run": (503, "budget_exhausted"),
    "cap_minutes": (503, "budget_exhausted"),
    "cap_cost": (503, "budget_exhausted"),
    "cap_stop": (503, "budget_stop"),
}


class Untrusted(Exception):
    """The request came from a peer that may not set a client address, or the header is invalid."""


class Reject(Exception):
    """One refused request: the HTTP status, the contract error code and, for 429, the wait."""

    def __init__(self, status: int, code: str, *, retry_after: int | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.retry_after = retry_after


class GuestTokenMinter(Protocol):
    def mint_guest(
        self,
        *,
        identity: str,
        room: str,
        reservation_ref: str,
        context_ref: str | None,
        ttl: timedelta,
        agent_name: str,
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


def _chat_turns(chat: Any) -> tuple[list[dict[str, str]], int]:
    """The turns and the ``dropped_turns`` count of a ``chat`` snapshot (chat-history.schema.json):
    exact keys, the role and size limits. Anything else is ``invalid_request``."""
    if not isinstance(chat, dict) or set(chat) != _CHAT_KEYS:
        raise Reject(400, "invalid_request")
    dropped = chat["dropped_turns"]
    if type(chat["v"]) is not int or chat["v"] != REQUEST_VERSION:
        raise Reject(400, "invalid_request")
    if type(dropped) is not int or not 0 <= dropped <= MAX_CHAT_DROPPED:
        raise Reject(400, "invalid_request")
    turns = chat["turns"]
    if not isinstance(turns, list) or len(turns) > HISTORY_MAX_TURNS:
        raise Reject(400, "invalid_request")
    out: list[dict[str, str]] = []
    for item in turns:
        if not isinstance(item, dict) or set(item) != _TURN_KEYS:
            raise Reject(400, "invalid_request")
        role, text = item["role"], item["text"]
        if (
            not isinstance(role, str)
            or role not in _ROLES
            or not isinstance(text, str)
            or len(text) > TURN_MAX_CHARS
        ):
            raise Reject(400, "invalid_request")
        out.append({"role": role, "text": text})
    return out, dropped


def parse_request(data: object) -> tuple[str, list[dict[str, str]], int]:
    """The request body (call-token.request.schema.json): ``v`` 1, ``admission`` (required, since
    the admission mode is ``required``), an optional ``chat`` snapshot and an optional ``page``.
    Any other field is ``unknown_field``. Returns the admission, the chat turns (empty when there
    is no chat) and the chat's ``dropped_turns`` (0 when there is no chat).
    Raises :class:`Reject`."""
    if not isinstance(data, dict):
        raise Reject(400, "invalid_request")
    if set(data) - _REQUEST_KEYS:
        raise Reject(400, "unknown_field")
    if type(data.get("v")) is not int or data.get("v") != REQUEST_VERSION:
        raise Reject(400, "invalid_request")
    if "admission" not in data:
        raise Reject(403, "admission_required")
    admission = data["admission"]
    if (
        not isinstance(admission, str)
        or not ADMISSION_MIN <= len(admission) <= ADMISSION_MAX
        or _ADMISSION.fullmatch(admission) is None
    ):
        raise Reject(400, "invalid_request")
    if "page" in data:
        page = data["page"]
        if not isinstance(page, str) or len(page) > PAGE_MAX or _PAGE.fullmatch(page) is None:
            raise Reject(400, "invalid_request")
    turns: list[dict[str, str]] = []
    dropped = 0
    if "chat" in data:
        turns, dropped = _chat_turns(data["chat"])
    return admission, turns, dropped


class GuestJob(NamedTuple):
    """The references in a job's dispatch metadata, strictly parsed."""

    reservation_id: str
    context_ref: str | None


def guest_job_from_metadata(metadata: object) -> GuestJob | None:
    """The dispatch metadata ``{"v":1,"reservation":"res-<ulid>","ctx":"ctx-<22>"|null}``, or
    ``None`` for anything else (tokens.md section 4). The metadata is untrusted input."""
    if not isinstance(metadata, str):
        return None
    try:
        data = json.loads(metadata)
    except ValueError, RecursionError:
        return None
    if not isinstance(data, dict) or set(data) != _JOB_KEYS:
        return None
    if type(data["v"]) is not int or data["v"] != DISPATCH_META_VERSION:
        return None
    reference = data["reservation"]
    if not isinstance(reference, str) or not reference.startswith(RESERVATION_REF_PREFIX):
        return None
    reservation_id = reference[len(RESERVATION_REF_PREFIX) :]
    if not is_ulid(reservation_id):
        return None
    context_ref = data["ctx"]
    if context_ref is not None and (
        not isinstance(context_ref, str) or _CONTEXT_REF.fullmatch(context_ref) is None
    ):
        return None
    return GuestJob(reservation_id, context_ref)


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
        draining: Callable[[], bool] = lambda: False,
    ) -> None:
        self._draining = draining  # read on the listener's thread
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
        self._admission_key = admission_key_bytes(settings.admission_key.reveal())

    def __repr__(self) -> str:
        return "GuestTokenEndpoint()"  # never the origins, the path or any value

    def add_routes(self, app: web.Application) -> None:
        app.router.add_route("*", GUEST_ROUTE, self.handle)

    # --- responses -----------------------------------------------------------------------------

    def _cors(self, origin: str) -> dict[str, str]:
        return {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Access-Control-Allow-Origin": origin,
            "Vary": "Origin",
        }

    def _error(
        self, status: int, code: str, origin: str | None, retry_after: int | None = None
    ) -> web.Response:
        logger.debug("guest call-token refused (%s)", code)
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if origin is not None and origin in self._settings.origins:
            headers.update(self._cors(origin))
        if retry_after is not None:
            headers["Retry-After"] = str(retry_after)
        body = json.dumps({"error": code}, separators=(",", ":")).encode()
        return web.Response(status=status, body=body, content_type=JSON_TYPE, headers=headers)

    # --- the request ---------------------------------------------------------------------------

    async def handle(self, request: web.Request) -> web.Response:
        if not self._enabled:
            return web.Response(status=404)
        origin = request.headers.get("Origin")
        allowed = origin is not None and origin in self._settings.origins
        try:
            if request.method == "OPTIONS":
                if not allowed or origin is None:
                    raise Reject(403, "origin_refused")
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
                raise Reject(405, "method_not_allowed")
            if request.query_string:
                raise Reject(400, "query_not_allowed")
            if not allowed or origin is None:
                raise Reject(403, "origin_refused")
            self._check_content_type(request)
            if request.content_length is not None and request.content_length > GUEST_BODY_MAX:
                raise Reject(413, "body_too_large")
            key = self._client_key(request)
            data = await self._read_json(request)
            admission, history, dropped = parse_request(data)
            # A malformed or unsigned request is refused here, before any shared bucket is charged:
            # only a request that carries a valid signature may use the global or per-client limit.
            self._verify(admission)
            if not self._limiter.allow(key):
                raise Reject(429, "rate_limited", retry_after=RETRY_AFTER_S)
            if self._draining():  # no worker takes the job: refused before anything is reserved
                raise Reject(503, "unavailable")
            block = self._context_block(history, dropped)
            reservation = await self._reserve_or_refuse(admission)
            return await self._mint_response(origin, reservation, block)
        except Reject as exc:
            return self._error(exc.status, exc.code, origin, exc.retry_after)

    @staticmethod
    def _check_content_type(request: web.Request) -> None:
        header = request.headers.get("Content-Type") or ""
        media, *params = (part.strip() for part in header.split(";"))
        if media.lower() != JSON_TYPE:
            raise Reject(415, "unsupported_media_type")
        for param in params:
            name, _, value = param.partition("=")
            if name.strip().lower() == "charset" and (
                value.strip().strip('"').lower() not in _CHARSETS
            ):
                raise Reject(415, "unsupported_media_type")

    def _client_key(self, request: web.Request) -> str:
        try:
            return self._resolver.resolve(
                request.remote, request.headers.getall(self._settings.real_ip_header or "", [])
            )
        except Untrusted:
            raise Reject(400, "invalid_request") from None

    @staticmethod
    async def _read_json(request: web.Request) -> object:
        try:
            raw = await asyncio.wait_for(request.read(), READ_TIMEOUT)
        except web.HTTPRequestEntityTooLarge:
            raise Reject(413, "body_too_large") from None
        except Exception:  # unreadable or slow: a malformed request
            raise Reject(400, "invalid_request") from None
        if len(raw) > GUEST_BODY_MAX:
            raise Reject(413, "body_too_large")
        try:
            return json.loads(raw)
        except ValueError, RecursionError:
            raise Reject(400, "invalid_request") from None

    def _context_block(self, history: list[dict[str, str]], dropped: int) -> str:
        """The fenced chat block. A failure drops the context and the call proceeds without it
        (call-token-api.md section 4, step 4)."""
        if not history and dropped == 0:
            return ""
        try:
            return build_context_block(history, dropped)
        except Exception as exc:
            logger.error("guest chat context dropped (%s)", type(exc).__name__)
            return ""

    def _verify(self, admission: str) -> None:
        """The HMAC check (constant time) and the claims, with no ledger access. A failure is
        ``403 admission_invalid``; it is refused before the rate limits are charged."""
        try:
            verify_admission(
                admission,
                self._admission_key,
                now=self.clock(),
                campaign=self._settings.campaign,
            )
        except AdmissionInvalid as exc:
            logger.debug("guest admission refused (%s)", exc)
            raise Reject(403, "admission_invalid") from None

    async def _reserve_or_refuse(self, admission: str) -> Reservation:
        try:
            return await asyncio.to_thread(self._reserve, admission)
        except Refused as exc:
            status, code = _LEDGER_REFUSALS.get(str(exc), (503, "unavailable"))
            raise Reject(status, code) from None
        except AdmissionInvalid as exc:  # a verification failure is never "unavailable"
            logger.debug("guest admission refused (%s)", exc)
            raise Reject(403, "admission_invalid") from None
        except Exception as exc:  # the ledger is unavailable: fail closed
            logger.error("guest reservation failed (%s)", type(exc).__name__)
            raise Reject(503, "unavailable") from None

    async def _mint_response(
        self, origin: str, reservation: Reservation, block: str
    ) -> web.Response:
        context_ref = self.store.put(reservation.id, reservation.room, block) if block else None
        try:
            token = await asyncio.to_thread(self._mint, reservation, context_ref)
        except Exception as exc:
            logger.error("guest token not minted (%s)", type(exc).__name__)
            await self._release(reservation.id)
            raise Reject(503, "unavailable") from None
        body = {
            "server_url": self._settings.livekit_url,
            "participant_token": token.reveal(),
            "room_name": reservation.room,
            "participant_identity": reservation.identity,
            "call_key": reservation.room,
            "expires_in_s": TOKEN_TTL_S,
            "max_call_s": min(reservation.max_call_s, GLOBAL_MAX_CALL_S),
            "contract": CONTRACT_NAME,
        }
        return web.Response(
            status=201,
            body=json.dumps(body, separators=(",", ":")).encode(),
            content_type=JSON_TYPE,
            headers=self._cors(origin),
        )

    def _reserve(self, admission: str) -> Reservation:
        now = self.clock()
        claims = verify_admission(
            admission, self._admission_key, now=now, campaign=self._settings.campaign
        )
        self.ledger.reconcile(now=now, startup=False)  # before each mint (PACKET 2.2)
        return self.ledger.reserve(
            claims,
            campaign=self._settings.campaign,
            max_concurrent=self._settings.max_concurrent,
            now=now,
        )

    def _mint(self, reservation: Reservation, context_ref: str | None) -> Secret:
        return self._minter.mint_guest(
            identity=reservation.identity,
            room=reservation.room,
            reservation_ref=RESERVATION_REF_PREFIX + reservation.id,
            context_ref=context_ref,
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
    reservation whose room and agent match, whose claim deadline has not passed and whose context
    reference (when present) is bound to that reservation and room; every other case, and every
    error, rejects with ``terminate=True``."""
    endpoint = _ACTIVE
    admitted = False
    if endpoint is not None:
        try:
            job = guest_job_from_metadata(req.job.metadata)
            room = req.room.name
            if job is not None and (
                job.context_ref is None
                or endpoint.store.bound(job.context_ref, job.reservation_id, room)
            ):
                admitted = await asyncio.to_thread(
                    endpoint.ledger.claim,
                    job.reservation_id,
                    room=room,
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


async def guest_connected(reservation_id: str) -> None:
    """DISPATCHED -> ACTIVE when the guest's call connects. A no-op without an active endpoint."""
    endpoint = _ACTIVE
    if endpoint is None:
        return
    try:
        await asyncio.to_thread(endpoint.ledger.mark_active, reservation_id, now=endpoint.clock())
    except Exception as exc:
        logger.error("guest call not marked active (%s)", type(exc).__name__)


async def finish_guest(reservation_id: str, usage: MeasuredUsage | None = None) -> None:
    """Settle a call's reservation once, with its measured usage aggregate (A-2), or on the full
    reservation when ``usage`` is None (fail closed). Idempotent; a no-op without an endpoint."""
    endpoint = _ACTIVE
    if endpoint is None:
        return
    try:
        await asyncio.to_thread(endpoint.ledger.settle, reservation_id, usage, now=endpoint.clock())
    except Exception as exc:
        logger.error("guest reservation not settled (%s)", type(exc).__name__)


def take_guest_context(reservation_id: str, context_ref: str | None, room: str) -> str | None:
    """The chat block of an admitted job, handed out once; ``None`` without a bound reference."""
    endpoint = _ACTIVE
    if endpoint is None or context_ref is None:
        return None
    return endpoint.store.take(context_ref, reservation_id, room)


async def guest_call_limit_s(reservation_id: str) -> float | None:
    """The call's maximum duration: its scenario cap, never more than the global maximum."""
    endpoint = _ACTIVE
    if endpoint is None:
        return None
    max_call_s = await asyncio.to_thread(endpoint.ledger.reservation_max_call_s, reservation_id)
    if max_call_s is None:
        return None
    return float(min(max_call_s, GLOBAL_MAX_CALL_S))


def build_guest_endpoint(
    settings: GuestTokenSettings,
    handoff: HandoffSettings,
    *,
    clock: Callable[[], float] = time.time,
    draining: Callable[[], bool] = lambda: False,
) -> GuestTokenEndpoint:
    """Open the ledger, reconcile it at worker start (RESERVED, DISPATCHED and ACTIVE rows become
    AMBIGUOUS), and make this the active endpoint. Called before the listener starts, so no request
    is served before it."""
    path = Path(settings.ledger_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ledger = Ledger(path, clock=clock)
    ledger.init()
    ledger.ensure_campaign(settings.campaign)
    counts = ledger.reconcile(now=clock(), startup=True)
    logger.info(
        "guest ledger reconciled at start (expired %d, ambiguous %d)",
        counts["expired"],
        counts["ambiguous"],
    )
    endpoint = GuestTokenEndpoint(
        settings,
        ledger=ledger,
        store=ContextStore(),
        minter=livekit_minter(handoff),
        clock=clock,
        draining=draining,
    )
    activate(endpoint)
    return endpoint
