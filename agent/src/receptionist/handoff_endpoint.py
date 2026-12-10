"""The opt-in room-token endpoint for the browser human handoff (HANDOFF-01; docs/12 §1.10).

This is a listener inside the existing worker process, not a new service, and it exists
because nothing smaller works: the staff member's browser is not in the LiveKit room, a room token
can only be signed by the holder of the LiveKit secret (this worker), and the worker has no other
channel to a browser. It has exactly one route:

    POST /handoff/room-token   {"handoff_token": "<token>"}

and answers either ``200 {"result": "ok", "room_token", "identity", "name"}`` or, for EVERY
refusal, the same ``403 {"result": "refused"}`` (wrong origin, bad content type, oversize or
malformed body, unknown/expired/consumed/other-session token, capped attempts, ended session).
It mints for exactly one call: the call whose AI session the single-use grant belongs to, for that
call's room only.

ONE LISTENER SERVES EVERY CALL (multi-call handoff). A worker process holds one listener on the
configured port (see :func:`acquire_handoff_endpoint`); each call registers its
:class:`~receptionist.handoff.HandoffRuntime` with a :class:`HandoffRouter` and unregisters when
it ends. The staff join page therefore needs no port or room knowledge: it posts its grant token to
the one configured URL. The router offers the token to the calls that have escalated a
``warm_transfer`` and are still waiting, one after the other. The server validates a token against
the AI session of the call that is asking, so a grant for room X is refused by room Y's runtime
and can never mint a token for room Y. Only the owning call mints and tracks the human, so
sessions stay isolated and a failed or concurrent join in one call never touches another call or
disconnects its caller.

Deployment rule: every concurrent call must run in the SAME worker process, because the registry
lives in that process. ``agent.main`` therefore selects the thread job executor whenever the
endpoint is enabled. Several worker processes would each need their own port and a front proxy
that cannot tell which one holds a call; that is not supported (the second process finds the port
taken, logs it and its calls continue without a browser handoff).

It is off unless ``HANDOFF_ENDPOINT_ENABLED=true`` (see
:func:`receptionist.config.load_handoff_settings`), binds one concrete address (loopback by
default, a wildcard address is refused), allows exactly one browser origin (never ``*``), reads at
most :data:`BODY_MAX` bytes, and attempts are capped per call by
:class:`~receptionist.handoff.HandoffRuntime`. The ``Origin`` check stops other web pages from
using the endpoint through a visitor's browser; the single-use handoff token (not the origin) is
what authorizes a request. There is no TLS: use loopback, or a private tailnet address.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Final, Protocol

from aiohttp import web

from receptionist.config import HandoffSettings
from receptionist.handoff import HandoffRuntime, RoomGrant

logger = logging.getLogger("receptionist.handoff.endpoint")

ROUTE: Final = "/handoff/room-token"
BODY_MAX: Final = 1024  # bytes; a token is at most 256 characters
READ_TIMEOUT: Final = 5.0
REFUSED_BODY: Final = b'{"result":"refused"}'
JSON_TYPE: Final = "application/json"


ROUTE_WINDOW_SECONDS: Final = 60.0
ROUTE_MAX_REQUESTS: Final = 30  # token presentations the shared endpoint serves per window
START_TIMEOUT: Final = 5.0


class Presenter(Protocol):
    """What :class:`HandoffEndpoint` needs: a call's runtime, or the router in front of many."""

    async def present(self, handoff_token: str) -> RoomGrant | None: ...


@dataclass(frozen=True)
class Reply:
    status: int
    body: bytes
    allow_origin: str | None = None  # echoed only when the request's origin is the staff origin
    extra: dict[str, str] = field(default_factory=dict)


class HandoffEndpoint:
    """Request logic (transport independent) plus the aiohttp adapter."""

    def __init__(self, handoff: Presenter, settings: HandoffSettings) -> None:
        self._handoff = handoff
        self._settings = settings
        self._runner: web.AppRunner | None = None

    # --- logic ---------------------------------------------------------------------------------

    def _origin_ok(self, origin: str | None) -> bool:
        return origin is not None and origin == self._settings.staff_origin

    def _refuse(self, origin: str | None) -> Reply:
        allowed = origin if self._origin_ok(origin) else None
        return Reply(403, REFUSED_BODY, allowed)

    def preflight(self, origin: str | None) -> Reply:
        if not self._origin_ok(origin):
            return self._refuse(origin)
        return Reply(
            204,
            b"",
            origin,
            {
                "Access-Control-Allow-Methods": "POST",
                "Access-Control-Allow-Headers": "Content-Type",
                "Access-Control-Max-Age": "60",
            },
        )

    async def process(
        self, *, origin: str | None, content_type: str | None, body: bytes | None
    ) -> Reply:
        """One POST: ``body`` is ``None`` when it was too large or could not be read."""
        if not self._origin_ok(origin) or body is None or len(body) > BODY_MAX:
            return self._refuse(origin)
        if (content_type or "").split(";", 1)[0].strip().lower() != JSON_TYPE:
            return self._refuse(origin)
        try:
            data = json.loads(body)
        except ValueError, RecursionError:
            return self._refuse(origin)
        if not isinstance(data, dict) or set(data) != {"handoff_token"}:
            return self._refuse(origin)
        token = data["handoff_token"]
        if not isinstance(token, str):
            return self._refuse(origin)
        try:
            grant = await self._handoff.present(token)
        except Exception as exc:  # never an error page: one constant refusal
            logger.error("handoff presentation failed (%s)", type(exc).__name__)
            return self._refuse(origin)
        if grant is None:
            return self._refuse(origin)
        payload = {
            "result": "ok",
            "room_token": grant.room_token.reveal(),
            "identity": grant.identity,
            "name": grant.name,
        }
        return Reply(
            200,
            json.dumps(payload, separators=(",", ":")).encode(),
            origin,
            {"Cache-Control": "no-store"},
        )

    # --- aiohttp adapter -----------------------------------------------------------------------

    @staticmethod
    def _response(reply: Reply) -> web.Response:
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", **reply.extra}
        if reply.allow_origin is not None:
            headers["Access-Control-Allow-Origin"] = reply.allow_origin
            headers["Vary"] = "Origin"
        return web.Response(
            status=reply.status,
            body=reply.body or None,
            content_type=JSON_TYPE if reply.body else None,
            headers=headers,
        )

    async def _post(self, request: web.Request) -> web.Response:
        origin = request.headers.get("Origin")
        body: bytes | None = None
        if request.content_length is None or request.content_length <= BODY_MAX:
            try:
                body = await asyncio.wait_for(request.read(), READ_TIMEOUT)
            except TimeoutError, web.HTTPRequestEntityTooLarge, ConnectionError:
                body = None
        return self._response(
            await self.process(
                origin=origin, content_type=request.headers.get("Content-Type"), body=body
            )
        )

    async def _options(self, request: web.Request) -> web.Response:
        return self._response(self.preflight(request.headers.get("Origin")))

    def app(self) -> web.Application:
        app = web.Application(client_max_size=BODY_MAX)
        app.router.add_post(ROUTE, self._post)
        app.router.add_options(ROUTE, self._options)
        return app

    async def start(self) -> bool:
        """Bind the one configured address. ``False`` (and no listener) when it cannot be bound,
        for example because another call's worker job already holds the port: the call itself
        carries on without a browser handoff."""
        runner = web.AppRunner(self.app(), access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, self._settings.host, self._settings.port).start()
        except OSError as exc:
            logger.warning("handoff endpoint could not start (%s)", type(exc).__name__)
            await runner.cleanup()
            return False
        self._runner = runner
        logger.info(
            "handoff endpoint listening",
            extra={"host": self._settings.host, "port": self._settings.port},
        )
        return True

    async def aclose(self) -> None:
        runner, self._runner = self._runner, None
        if runner is not None:
            await runner.cleanup()

    def __repr__(self) -> str:
        return f"HandoffEndpoint(host={self._settings.host!r}, port={self._settings.port})"


# --- one listener for every call of this worker process -------------------------------------------


@dataclass(eq=False)
class _Entry:
    runtime: HandoffRuntime
    loop: asyncio.AbstractEventLoop


class HandoffRouter:
    """Routes a presented grant token to the call that owns it (thread-safe registry).

    Thread-safe because the listener runs on its own event loop while each call may run on
    another (the thread job executor). A call's runtime is only ever driven on that call's own
    loop. Every refusal, including "no call owns this token", is ``None``.

    Cost bound: a request tries only calls that have escalated a ``warm_transfer`` and are still
    waiting (``accepting``), and the router serves at most :data:`ROUTE_MAX_REQUESTS` requests
    per :data:`ROUTE_WINDOW_SECONDS`, so a guesser cannot turn the endpoint into a Frappe load
    generator or drain any call's own presentation cap."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._entries: list[_Entry] = []
        self._lock = threading.Lock()
        self._clock = clock
        self._recent: deque[float] = deque()

    def register(self, runtime: HandoffRuntime) -> _Entry:
        entry = _Entry(runtime, asyncio.get_running_loop())
        with self._lock:
            self._entries.append(entry)
        return entry

    def unregister(self, entry: _Entry) -> None:
        with self._lock:
            if entry in self._entries:
                self._entries.remove(entry)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def _admit(self) -> list[_Entry] | None:
        """The calls to ask, or ``None`` when the request window is full."""
        now = self._clock()
        with self._lock:
            while self._recent and now - self._recent[0] > ROUTE_WINDOW_SECONDS:
                self._recent.popleft()
            if len(self._recent) >= ROUTE_MAX_REQUESTS:
                return None
            self._recent.append(now)
            return list(self._entries)

    async def present(self, handoff_token: str) -> RoomGrant | None:
        entries = self._admit()
        if entries is None:
            return None
        for entry in entries:
            try:
                if not entry.runtime.accepting():
                    continue
                grant = await self._ask(entry, handoff_token)
            except Exception as exc:  # one broken or ended call never blocks the others
                logger.warning("handoff routing skipped a call (%s)", type(exc).__name__)
                continue
            if grant is not None:
                return grant
        return None

    @staticmethod
    async def _ask(entry: _Entry, token: str) -> RoomGrant | None:
        if asyncio.get_running_loop() is entry.loop:
            return await entry.runtime.present(token, routed=True)
        future = asyncio.run_coroutine_threadsafe(
            entry.runtime.present(token, routed=True), entry.loop
        )
        return await asyncio.wrap_future(future)


class HandoffRegistration:
    """One call's seat on the shared listener. :meth:`aclose` withdraws it (idempotent)."""

    def __init__(self, host: _Host, entry: _Entry) -> None:
        self._host: _Host | None = host
        self._entry = entry

    async def aclose(self) -> None:
        host, self._host = self._host, None
        if host is not None:
            await host.release(self._entry)


class _Host:
    """The process's listener: a dedicated thread with its own event loop (so it outlives any one
    call's loop), the router, and a count of registered calls. Stops with the last call."""

    def __init__(self, settings: HandoffSettings) -> None:
        self.settings = settings
        self.router = HandoffRouter()
        self._endpoint = HandoffEndpoint(self.router, settings)
        self._loop: asyncio.AbstractEventLoop | None = None
        # Resolved once by the call that starts the host; calls that arrive meanwhile await it.
        self.started: concurrent.futures.Future[bool] = concurrent.futures.Future()

    async def start(self) -> bool:
        ready = threading.Event()
        holder: list[asyncio.AbstractEventLoop] = []

        def run() -> None:
            loop = asyncio.new_event_loop()
            holder.append(loop)
            asyncio.set_event_loop(loop)
            ready.set()
            try:
                loop.run_forever()
            finally:
                loop.close()

        thread = threading.Thread(target=run, name="handoff-endpoint", daemon=True)
        thread.start()
        await asyncio.get_running_loop().run_in_executor(None, ready.wait, START_TIMEOUT)
        if not holder:
            return False
        self._loop = holder[0]
        started = await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(self._endpoint.start(), self._loop)
        )
        if not started:
            self._stop_loop()
        return started

    def _stop_loop(self) -> None:
        loop, self._loop = self._loop, None
        if loop is not None:
            loop.call_soon_threadsafe(loop.stop)

    async def stop(self) -> None:
        loop = self._loop
        if loop is not None:
            try:
                await asyncio.wrap_future(
                    asyncio.run_coroutine_threadsafe(self._endpoint.aclose(), loop)
                )
            finally:
                self._stop_loop()

    async def release(self, entry: _Entry) -> None:
        with _hosts_lock:
            self.router.unregister(entry)
            if len(self.router) or _hosts.get(_key(self.settings)) is not self:
                return
            del _hosts[_key(self.settings)]
        await self.stop()


_hosts: dict[tuple[str, int, str], _Host] = {}
_hosts_lock = threading.Lock()


def _key(settings: HandoffSettings) -> tuple[str, int, str]:
    return (settings.host, settings.port, settings.staff_origin)


async def acquire_handoff_endpoint(
    runtime: HandoffRuntime, settings: HandoffSettings
) -> HandoffRegistration | None:
    """Register ``runtime`` on this process's shared listener, starting it for the first call.

    ``None`` (and no registration) when the listener cannot be bound, for example because another
    worker process holds the port: the call itself carries on without a browser handoff."""
    key = _key(settings)
    with _hosts_lock:
        host = _hosts.get(key)
        fresh = host is None
        if host is None:
            host = _hosts[key] = _Host(settings)
    if fresh:
        try:
            started = await host.start()
        except BaseException:
            started = False
            raise
        finally:
            with _hosts_lock:
                if not started and _hosts.get(key) is host:
                    del _hosts[key]
            host.started.set_result(started)
        if not started:
            return None
    elif not await asyncio.wrap_future(host.started):
        return None
    with _hosts_lock:  # register under the lock `release` takes, so a stopping host is never joined
        if _hosts.get(key) is host:
            return HandoffRegistration(host, host.router.register(runtime))
    return await acquire_handoff_endpoint(runtime, settings)  # the last call stopped it: start anew
