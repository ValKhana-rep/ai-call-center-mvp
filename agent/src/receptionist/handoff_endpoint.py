"""The opt-in room-token endpoint for the browser human handoff (HANDOFF-01; docs/12 §1.10).

This is a listener inside the existing worker process, not a new service, and it exists
because nothing smaller works: the staff member's browser is not in the LiveKit room, a room token
can only be signed by the holder of the LiveKit secret (this worker), and the worker has no other
channel to a browser. It has exactly one route:

    POST /handoff/room-token   {"handoff_token": "<token>", "ticket_id": "<ticket>"}

(``ticket_id``, the ticket the grant was issued for, is optional and only routes the request.)

and answers either ``200 {"result": "ok", "room_token", "identity", "name"}`` or, for EVERY
refusal, the same ``403 {"result": "refused"}`` (wrong origin, bad content type, oversize or
malformed body, unknown/expired/consumed/other-session token, capped attempts, ended session).
It mints for exactly one call: the call whose AI session the single-use grant belongs to, for that
call's room only.

ONE LISTENER SERVES EVERY CALL (multi-call handoff). A worker process holds one listener on the
configured port (see :func:`acquire_handoff_endpoint`; it stays up for the life of the worker, which
holds the port from startup, :func:`hold_handoff_port`); each call registers its
:class:`~receptionist.handoff.HandoffRuntime` with a :class:`HandoffRouter` and unregisters when
it ends. The staff join page therefore needs no port or room knowledge: it posts its grant token,
with the ticket the grant was issued for, to the one configured URL. The router offers the request
to the calls that escalated THAT ticket as a ``warm_transfer`` and are still waiting (in practice
exactly one), so only the owning call ever asks the server to validate it. A request without a
ticket is offered to at most :data:`MAX_PROBES` waiting calls. The server validates a token against
the AI session of the call that is asking, so a grant for room X is refused by room Y's runtime
and can never mint a token for room Y. Only the owning call mints and tracks the human, so
sessions stay isolated and a failed or concurrent join in one call never touches another call or
disconnects its caller.

Deployment rule: every concurrent call must run in the SAME worker process, because the registry
lives in that process. ``agent.main`` therefore selects the thread job executor whenever the
endpoint is enabled. Several worker processes would each need their own port and a front proxy
that cannot tell which one holds a call; that is not supported. A worker started with the endpoint
enabled binds and HOLDS the port from startup (:func:`hold_handoff_port`), including while no call
is active, and the listener serves from that socket; a second worker fails to start, so calls never
run silently without a browser handoff.

It is off unless ``HANDOFF_ENDPOINT_ENABLED=true`` (see
:func:`receptionist.config.load_handoff_settings`), binds one concrete address (loopback by
default, a wildcard address is refused), allows only its configured exact browser origins (never
``*``; see :func:`receptionist.config.load_handoff_settings`), reads at
most :data:`BODY_MAX` bytes, and attempts are capped per call by
:class:`~receptionist.handoff.HandoffRuntime`. The ``Origin`` check stops other web pages from
using the endpoint through a visitor's browser; the single-use handoff token (not the origin) is
what authorizes a request. A token whose shape is not that of a server-issued grant (see
:data:`TOKEN_SHAPE`) is refused in :meth:`HandoffEndpoint.process`, before the router, so it
never consumes the router's request window. A well-shaped token still does (the router cannot
tell a random string from a grant before asking the server). There is no TLS: use loopback, or a
private tailnet address.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import re
import socket
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

from aiohttp import web

from receptionist import hold_capability as hc
from receptionist.config import HandoffSettings
from receptionist.guest_contract import GUEST_BODY_MAX
from receptionist.handoff import HandoffRuntime, Rank, RoomGrant
from receptionist.hold_capability import CapabilityRefused
from receptionist.secrets import Secret
from receptionist.supervisor import ARRIVAL_REPLY, UNAVAILABLE, StepClaim

logger = logging.getLogger("receptionist.handoff.endpoint")

ROUTE: Final = "/handoff/room-token"
BODY_MAX: Final = 1024  # bytes; a token is at most 256 characters
READ_TIMEOUT: Final = 5.0
REFUSED_BODY: Final = b'{"result":"refused"}'
JSON_TYPE: Final = "application/json"
TOKEN_AND_TICKET: Final = {"handoff_token", "ticket_id"}
ID_MAX: Final = 140  # a ticket ID, as the server's (handoff.ID_MAX)
# The shape of a grant token the server issues (secrets.token_urlsafe(32), 43 characters). A token
# of any other shape is refused here, before the router is asked, so it never consumes the router
# window. This is a shape check only: it does not verify the token (the server does that).
TOKEN_SHAPE: Final = re.compile(r"[A-Za-z0-9_-]{32,256}")


ROUTE_WINDOW_SECONDS: Final = 60.0
ROUTE_MAX_REQUESTS: Final = 30  # token presentations served per window per registered call
ROUTE_MAX_CALLS: Final = 10  # the cap scales with registered calls up to this many (anti-abuse)
MAX_PROBES: Final = 3  # backend validations one request may cause, however many calls are waiting
PROBE_TIMEOUT: Final = 10.0  # one call's validation; a stalled call never blocks the others
ROUTE_DEADLINE: Final = 10.0  # the whole of one request's routing, however many calls it tries
START_TIMEOUT: Final = 5.0

# The staff call-action route (S1-4c PR D, hold-capability.md section 4): POST /handoff/call-action
# with body {"capability": "<jwt>"}. It exists only on the listener that HANDOFF_ENDPOINT_ENABLED
# starts. Its body is exactly {} on success or {"error": "<code>"} (the enum of
# call-token.error.schema.json); nothing else is ever echoed.
CALL_ACTION_ROUTE: Final = "/handoff/call-action"
CALL_ACTION_BODY_MAX: Final = 4096  # bytes
CALL_ACTION_TIMEOUT: Final = (
    5.0  # the wait for the call's answer; a step that starts after it applies nothing
)
# The longest the route waits for the answer once the step has started. From the claim to the
# commit the step has no await, so a live call answers within milliseconds; this limit is only for
# a call whose loop stopped after the claim. It is short, but well above any scheduling delay.
CLAIM_SETTLE_LIMIT: Final = 2.0
CALL_ACTION_KEYS: Final = frozenset({"capability"})
NO_STORE_HEADERS: Final = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


class GuestRoutes(Protocol):
    """The S1-3 guest endpoint: it adds its own route to the same listener (guest_token)."""

    def add_routes(self, app: web.Application) -> None: ...


class Presenter(Protocol):
    """What :class:`HandoffEndpoint` needs: a call's runtime, or the router in front of many."""

    async def present(
        self, handoff_token: str, *, ticket_id: str | None = None
    ) -> RoomGrant | None: ...


@dataclass(frozen=True)
class Reply:
    status: int
    body: bytes
    allow_origin: str | None = None  # echoed only when the request's origin is the staff origin
    extra: dict[str, str] = field(default_factory=dict)


class HandoffEndpoint:
    """Request logic (transport independent) plus the aiohttp adapter."""

    def __init__(
        self,
        handoff: Presenter,
        settings: HandoffSettings,
        guest: GuestRoutes | None = None,
    ) -> None:
        self._handoff = handoff
        self._settings = settings
        self._guest = guest
        self._runner: web.AppRunner | None = None

    # --- logic ---------------------------------------------------------------------------------

    def _origin_ok(self, origin: str | None) -> bool:
        # Exact string membership: the configured origins are exact, lower-case and never wildcards.
        return origin is not None and origin in self._settings.staff_origins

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
        if not isinstance(data, dict) or set(data) not in ({"handoff_token"}, TOKEN_AND_TICKET):
            return self._refuse(origin)
        token = data["handoff_token"]
        ticket_id = data.get("ticket_id")
        if not isinstance(token, str) or TOKEN_SHAPE.fullmatch(token) is None:
            return self._refuse(origin)  # a malformed token never reaches the router window
        ticket_ok = ticket_id is None or (
            isinstance(ticket_id, str) and 1 <= len(ticket_id) <= ID_MAX
        )
        if not ticket_ok:
            return self._refuse(origin)
        try:
            grant = await self._handoff.present(token, ticket_id=ticket_id)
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
            except Exception:  # a broken body (a bad Content-Encoding): refused, quietly
                body = None
        return self._response(
            await self.process(
                origin=origin, content_type=request.headers.get("Content-Type"), body=body
            )
        )

    async def _options(self, request: web.Request) -> web.Response:
        return self._response(self.preflight(request.headers.get("Origin")))

    def app(self) -> web.Application:
        # The shared app takes the larger body limit; the handoff route keeps its own 1 KB check
        # (process), so a large guest body never widens a handoff request.
        limit = max(BODY_MAX, GUEST_BODY_MAX) if self._guest is not None else BODY_MAX
        router = self._handoff if isinstance(self._handoff, HandoffRouter) else None
        if router is not None:  # the route's own limit: the largest of the routes on this app
            limit = max(limit, CALL_ACTION_BODY_MAX)
        app = web.Application(client_max_size=limit)
        app.router.add_post(ROUTE, self._post)
        app.router.add_options(ROUTE, self._options)
        if router is not None:
            calls = CallActionEndpoint(router, self._settings)
            app.router.add_route("*", CALL_ACTION_ROUTE, calls.handler)
        if self._guest is not None:
            self._guest.add_routes(app)
        return app

    async def start(self) -> bool:
        """Bind the one configured address. ``False`` (and no listener) when it cannot be bound,
        for example because another call's worker job already holds the port: the call itself
        carries on without a browser handoff."""
        runner = web.AppRunner(self.app(), access_log=None)
        await runner.setup()
        try:
            held = _held.get((self._settings.host, self._settings.port))
            if held is not None:
                # The worker bound this port at startup (:func:`hold_handoff_port`): serve from
                # that very socket, so the port is never released between calls. The site gets
                # a duplicate handle: stopping the listener closes only its own handle, never the
                # held socket object the worker owns (closing that one left the server with fd -1).
                site: web.BaseSite = web.SockSite(runner, held.dup())
            else:
                site = web.TCPSite(runner, self._settings.host, self._settings.port)
            await site.start()
        except OSError as exc:
            logger.warning("handoff endpoint could not start (%s)", type(exc).__name__)
            await runner.cleanup()
            return False
        except BaseException:  # cancelled mid-bind: never leave a bound listener behind
            await runner.cleanup()
            raise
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


# One call's staff action: verify a capability for this call and queue it into the call's
# supervisor. Runs on the call's own loop with the refusal-free arguments (token, wall now, key).
CallAction = Callable[[str, float, Secret, StepClaim], Coroutine[Any, Any, tuple[int, str | None]]]


@dataclass(eq=False)
class _Entry:
    runtime: HandoffRuntime
    loop: asyncio.AbstractEventLoop
    room: str | None = None
    capability: CallAction | None = None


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

    def register(
        self,
        runtime: HandoffRuntime,
        *,
        room: str | None = None,
        capability: CallAction | None = None,
    ) -> _Entry:
        entry = _Entry(runtime, asyncio.get_running_loop(), room, capability)
        with self._lock:
            self._entries.append(entry)
        return entry

    def _entry_for_room(self, room: str) -> _Entry | None:
        with self._lock:
            return next((e for e in self._entries if e.room == room), None)

    async def call_action(
        self, token: str, *, now: float, key: Secret, timeout: float
    ) -> tuple[int, str | None]:
        """Route one staff capability to the call its VERIFIED room names (the room comes from the
        signed claims only), then verify and queue it on that call's own loop. Returns
        ``(status, code)``; ``code`` is None on success. Never raises.

        The route and the call's step share one :class:`StepClaim` with an absolute deadline. When
        the wait ends first, the route takes the claim "abandoned" and answers 503: the step then
        applies nothing and the token stays used (a 503 from the wait limit always means "not
        applied"). When the step has already started, the answer comes at its commit, which is
        before its effects, so the route answers 200 for an applied action.

        There is no firm bound on how long the call takes to reach its commit: unpublish_track has
        no limit of its own, LiveKit API calls take up to 10 s per attempt, and ledger.settle waits
        up to 2 s and then SQLite. That is why the claim exists; the wait limit is not a bound."""
        try:
            room = hc.verified_room(token, key)
        except CapabilityRefused as refusal:
            return ARRIVAL_REPLY.get(refusal.reason, UNAVAILABLE)
        entry = self._entry_for_room(room)
        if entry is None or entry.capability is None:
            try:  # a token for no registered call: its time checks still answer first
                hc.verified_room(token, key, now=now)
            except CapabilityRefused as refusal:
                return ARRIVAL_REPLY.get(refusal.reason, UNAVAILABLE)
            return 403, "capability_mismatch"
        claim = StepClaim(time.monotonic() + timeout)
        coroutine = entry.capability(token, now, key, claim)
        try:
            asyncio.run_coroutine_threadsafe(coroutine, entry.loop)
        except RuntimeError:  # the call's loop has closed: the call has ended its own loop
            coroutine.close()
            return UNAVAILABLE
        waiter = asyncio.wrap_future(claim.answer)
        try:
            done, _pending = await asyncio.wait({waiter}, timeout=timeout)
            if not done and claim.abandon():
                return UNAVAILABLE  # the wait limit, and the step had not started: not applied
            if not done:  # the step started: its commit (or its failure) answers at once
                done, _pending = await asyncio.wait({waiter}, timeout=CLAIM_SETTLE_LIMIT)
                if not done:  # the call's loop stopped after the claim: no answer, no details
                    waiter.cancel()
                    logger.error("call action unanswered after its claim")
                    return UNAVAILABLE
            return waiter.result()
        except Exception as exc:
            logger.error("call action failed (%s)", type(exc).__name__)
            return UNAVAILABLE
        finally:
            claim.abandon()  # a route cancelled before the step started applies nothing

    def unregister(self, entry: _Entry) -> None:
        with self._lock:
            if entry in self._entries:
                self._entries.remove(entry)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def _admit(self) -> list[_Entry] | None:
        """The calls to ask, or ``None`` when the request window is full. The cap is
        :data:`ROUTE_MAX_REQUESTS` per registered call (at least one, at most
        :data:`ROUTE_MAX_CALLS`), so many concurrent calls do not starve each other's staff while
        the total stays bounded."""
        now = self._clock()
        with self._lock:
            while self._recent and now - self._recent[0] > ROUTE_WINDOW_SECONDS:
                self._recent.popleft()
            cap = ROUTE_MAX_REQUESTS * min(max(1, len(self._entries)), ROUTE_MAX_CALLS)
            if len(self._recent) >= cap:
                return None
            self._recent.append(now)
            return list(self._entries)

    async def present(
        self, handoff_token: str, *, ticket_id: str | None = None
    ) -> RoomGrant | None:
        entries = self._admit()
        if not entries:
            return None
        budget = _Budget(MAX_PROBES)
        if ticket_id is not None:
            return await self._present_for_ticket(entries, handoff_token, ticket_id, budget)
        # Every call is asked concurrently, each on its own loop and with its own timeout, so one
        # stalled validation never delays the call that owns the token. Only a call that holds the
        # request's ticket (any waiting call, without one) and can take a place in the request's
        # budget ever asks the server, so the backend work of one request is bounded.
        pending = {
            asyncio.ensure_future(self._probe(e, handoff_token, ticket_id, budget)) for e in entries
        }
        try:
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if task.cancelled():  # a call's own work was cancelled: a failed candidate
                        continue
                    grant = task.result()
                    if grant is not None:
                        return grant
            return None
        finally:
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    async def _present_for_ticket(
        self, entries: list[_Entry], token: str, ticket_id: str, budget: _Budget
    ) -> RoomGrant | None:
        """A request that names its ticket goes to the calls that escalated it, the LATEST
        escalation first, one at a time. "Latest" is the server's own order (the creation and
        name of the escalation's operation, as the server's choice of a grant's session), not the
        order this worker happened to process the responses in. An earlier call that still lists
        the ticket (a live call whose caller escalated it again in another call) is asked only if
        the later ones refuse, and never uses up the request's validations before the current call
        is asked. The budget still caps the backend work of the request and the server still
        decides.

        One deadline (:data:`ROUTE_DEADLINE`) covers the whole routing. No candidate is scheduled
        once the validation budget is spent or the deadline has passed, so no loop is waited on
        then; each candidate waits for its fair share of what is left, so a stalled call cannot
        use up the time of the call that owns the grant."""
        ranked: list[tuple[Rank, int, _Entry]] = []
        for position, entry in enumerate(entries):
            rank = entry.runtime.escalation_rank(ticket_id)
            if rank is not None:
                ranked.append((rank, position, entry))
        ranked.sort(key=lambda r: r[:2], reverse=True)
        clock = asyncio.get_running_loop().time
        deadline = clock() + ROUTE_DEADLINE
        for index, (_rank, _position, entry) in enumerate(ranked):
            remaining = deadline - clock()
            if remaining <= 0 or budget.left() <= 0:
                break
            share = remaining / (len(ranked) - index)
            grant = await self._probe(entry, token, ticket_id, budget, min(share, PROBE_TIMEOUT))
            if grant is not None:
                return grant
        return None

    async def _probe(
        self,
        entry: _Entry,
        token: str,
        ticket_id: str | None,
        budget: _Budget,
        timeout: float | None = None,
    ) -> RoomGrant | None:
        try:
            return await self._ask(entry, token, ticket_id, budget, timeout or PROBE_TIMEOUT)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise  # the router itself is cancelling this probe
            return None  # the call's own work was cancelled (it ended): a failed candidate only
        except Exception as exc:  # one broken, stalled or ended call never blocks the others
            logger.warning("handoff routing skipped a call (%s)", type(exc).__name__)
            return None

    @staticmethod
    async def _offer(
        runtime: HandoffRuntime,
        token: str,
        ticket_id: str | None,
        budget: _Budget,
        decision: _Decision,
    ) -> RoomGrant | None:
        # Runs on the call's own loop: its state is only ever read and changed there.
        if not runtime.accepting(ticket_id) or not budget.take():
            return None
        return await runtime.present(
            token, routed=True, ticket_id=ticket_id, on_admitted=decision.admit
        )

    @classmethod
    async def _ask(
        cls,
        entry: _Entry,
        token: str,
        ticket_id: str | None,
        budget: _Budget,
        timeout: float = PROBE_TIMEOUT,
    ) -> RoomGrant | None:
        """Ask one call, with ``timeout`` (at most :data:`PROBE_TIMEOUT`) on the validation. The
        call and this listener (two event loops) contend for ONE :class:`_Decision`: if the call
        admits the staff member first, the outcome is final, that work is never cancelled or timed
        out and its result is waited for, so an admission that stands is always answered with its
        token; if this side gives up first (timeout or cancellation), the call can no longer admit,
        so nothing it recorded outlives a refusal."""
        decision = _Decision()
        offer = cls._offer(entry.runtime, token, ticket_id, budget, decision)
        stop: Callable[[], object]
        if asyncio.get_running_loop() is entry.loop:
            task = asyncio.ensure_future(offer)
            waiter: asyncio.Future[RoomGrant | None] = task
            stop = task.cancel
        else:
            try:
                future = asyncio.run_coroutine_threadsafe(offer, entry.loop)
            except RuntimeError:  # the call's loop is closed: it has ended
                offer.close()
                raise
            waiter = asyncio.wrap_future(future)
            stop = future.cancel
        try:
            return await asyncio.wait_for(asyncio.shield(waiter), timeout)
        except TimeoutError:
            if not decision.abandon():  # the call admitted first: collect its result
                return await asyncio.shield(waiter)
            stop()
            # Same-loop work is cancelled and awaited here; for a call on another loop `stop` only
            # marks the future cancelled, so this does not wait for the call's own coroutine, which
            # may still be running. Correctness never depends on that wait: the settled decision
            # already makes the abandoned `present` return without recording an admission.
            await asyncio.gather(waiter, return_exceptions=True)
            raise
        except asyncio.CancelledError:
            if decision.abandon():
                stop()
            raise


class _Decision:
    """Who wins between a call recording an admission and the listener giving up on it. Settled
    once, under a lock, from either thread: :meth:`admit` (the call, just before it records the
    admission) is refused after :meth:`abandon` (the listener's timeout or cancellation) won, and
    ``abandon`` is refused after ``admit`` won."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = "pending"

    def admit(self) -> bool:
        with self._lock:
            if self._state == "abandoned":
                return False
            self._state = "admitted"
            return True

    def abandon(self) -> bool:
        with self._lock:
            if self._state == "admitted":
                return False
            self._state = "abandoned"
            return True


class _Budget:
    """The validations one request may cause (shared by the calls it is offered to)."""

    def __init__(self, limit: int) -> None:
        self._left = limit
        self._lock = threading.Lock()

    def left(self) -> int:
        with self._lock:
            return self._left

    def take(self) -> bool:
        with self._lock:
            if self._left <= 0:
                return False
            self._left -= 1
            return True


class CallActionEndpoint:
    """The staff call-action route: transport checks, then the router
    (:meth:`HandoffRouter.call_action`).

    Transport refusals are checked in the order of call-token-api.md (method, query, content type,
    size, origin, body shape). Every reply is constant: ``{}`` or ``{"error": code}``, with
    ``Cache-Control: no-store`` and no CORS header (the Desk is same-origin through the HTTPS
    front).
    An origin or key that is missing or invalid answers 503 for every request, never "allow all".
    The route makes no Frappe call. It refuses to answer from any process other than the one that
    built it (a forked worker would hold no call registry): 503."""

    def __init__(
        self,
        router: HandoffRouter,
        settings: HandoffSettings,
        *,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._router = router
        self._settings = settings
        self._now = now
        self._pid = os.getpid()

    @staticmethod
    def _reply(status: int, code: str | None = None) -> Reply:
        if code is None:
            body = b"{}"
        else:
            body = json.dumps({"error": code}, separators=(",", ":")).encode()
        return Reply(status, body, None, dict(NO_STORE_HEADERS))

    @staticmethod
    def _json_type(content_type: str | None) -> bool:
        parts = [part.strip().lower() for part in (content_type or "").split(";")]
        if not parts or parts[0] != JSON_TYPE:
            return False
        return all(part.replace(" ", "") == "charset=utf-8" for part in parts[1:] if part)

    async def process(
        self,
        *,
        method: str,
        raw_path: str,
        origin: str | None,
        content_type: str | None,
        body: bytes | None,
        failure: tuple[int, str] | None = None,
    ) -> Reply:
        if method != "POST":
            return self._reply(405, "method_not_allowed")
        expected = self._settings.call_action_origin
        key = self._settings.call_action_key
        if expected is None or key is None or os.getpid() != self._pid:
            return self._reply(503, "unavailable")
        if "?" in raw_path:
            return self._reply(400, "query_not_allowed")
        if not self._json_type(content_type):
            return self._reply(415, "unsupported_media_type")
        if failure is not None:
            return self._reply(*failure)
        if body is None or len(body) > CALL_ACTION_BODY_MAX:
            return self._reply(413, "body_too_large")
        if origin != expected:
            return self._reply(403, "origin_refused")
        try:
            data = json.loads(body)
        except ValueError, RecursionError:
            return self._reply(400, "invalid_request")
        if not isinstance(data, dict) or set(data) != CALL_ACTION_KEYS:
            return self._reply(400, "invalid_request")
        token = data["capability"]
        if not isinstance(token, str) or not token:
            return self._reply(400, "invalid_request")
        try:
            status, code = await self._router.call_action(
                token, now=self._now(), key=key, timeout=CALL_ACTION_TIMEOUT
            )
        except Exception as exc:  # never an error page, never a detail: one constant refusal
            logger.error("call action unavailable (%s)", type(exc).__name__)
            return self._reply(503, "unavailable")
        return self._reply(status, code)

    async def handle(self, request: web.Request) -> Reply:
        """The aiohttp request, read with the route's own size limit. A read that fails has the
        contract's code for what failed: too large (413), a slow read (503, worker side), or a
        broken body, such as a bad Content-Encoding or a reset connection (400). No traceback."""
        body: bytes | None = None
        failure: tuple[int, str] | None = None
        declared = request.content_length
        if request.method == "POST" and declared is not None and declared > CALL_ACTION_BODY_MAX:
            # A declared body over the route's limit is refused before any read. A chunked body
            # has no declared length: it stays bounded by the shared limit and READ_TIMEOUT.
            failure = (413, "body_too_large")
        elif request.method == "POST":
            try:
                body = await asyncio.wait_for(request.read(), READ_TIMEOUT)
            except web.HTTPRequestEntityTooLarge:
                failure = (413, "body_too_large")
            except TimeoutError:
                failure = (503, "unavailable")
            except Exception:  # a broken body: never a traceback, never a detail
                failure = (400, "invalid_request")
        return await self.process(
            method=request.method,
            raw_path=request.raw_path,
            origin=request.headers.get("Origin"),
            content_type=request.headers.get("Content-Type"),
            body=body,
            failure=failure,
        )

    async def handler(self, request: web.Request) -> web.Response:
        reply = await self.handle(request)
        return web.Response(
            status=reply.status,
            body=reply.body,
            content_type=JSON_TYPE,
            headers=reply.extra,
        )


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
    call's loop), the router, and a count of registered calls. Stops with the last call, unless the
    worker holds the port (:func:`hold_handoff_port`): then it stays up for the worker's life."""

    def __init__(self, settings: HandoffSettings, guest: GuestRoutes | None = None) -> None:
        self.settings = settings
        self.router = HandoffRouter()
        self._endpoint = HandoffEndpoint(self.router, settings, guest)
        self._loop: asyncio.AbstractEventLoop | None = None
        # Resolved once by the call that starts the host; calls that arrive meanwhile await it.
        self.started: concurrent.futures.Future[bool] = concurrent.futures.Future()
        # ``closing`` is set (under ``_hosts_lock``) when the last call leaves; the host stays in
        # ``_hosts`` until its listener has fully closed, and ``closed`` then resolves, so a new
        # call waits for that instead of binding the port while the old socket is still open.
        self.closing = False
        self.closed: concurrent.futures.Future[None] = concurrent.futures.Future()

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
        try:
            started = await asyncio.shield(
                asyncio.wrap_future(
                    asyncio.run_coroutine_threadsafe(self._endpoint.start(), self._loop)
                )
            )
        except BaseException:  # cancelled or failed: close whatever the listener bound
            await asyncio.shield(self.stop())
            raise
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

    async def release(self, entry: _Entry | None) -> None:
        """Withdraw ``entry`` (``None``: a call that never registered) and stop the listener when
        no call is left. Idempotent for a host that is already closing."""
        with _hosts_lock:
            if entry is not None:
                self.router.unregister(entry)
            if len(self.router) or self.closing or _hosts.get(_key(self.settings)) is not self:
                return
            if (self.settings.host, self.settings.port) in _held:
                return  # the worker holds this port for its whole life: the listener stays up
            self.closing = True
        try:
            await self.stop()
        finally:
            with _hosts_lock:
                if _hosts.get(_key(self.settings)) is self:
                    del _hosts[_key(self.settings)]
            self.closed.set_result(None)


_hosts: dict[tuple[str, int, str], _Host] = {}
_hosts_lock = threading.Lock()


def _key(settings: HandoffSettings) -> tuple[str, int, str]:
    return (settings.host, settings.port, ",".join(settings.staff_origins))


async def _start_host(host: _Host, key: tuple[str, int, str]) -> bool:
    """Start ``host`` and settle the registry, always: it runs as its own task, so the call that
    began it being cancelled never leaves ``started`` unresolved or the registry half-updated."""
    started = False
    try:
        started = await host.start()
        return started
    finally:
        with _hosts_lock:
            if not started and _hosts.get(key) is host:
                del _hosts[key]
        host.started.set_result(started)


async def acquire_handoff_endpoint(
    runtime: HandoffRuntime,
    settings: HandoffSettings,
    *,
    closed: Callable[[], bool] = lambda: False,
    room: str | None = None,
    capability: CallAction | None = None,
) -> HandoffRegistration | None:
    """Register ``runtime`` on this process's shared listener, starting it for the first call.

    ``None`` (and no registration) when the listener cannot be bound, for example because another
    worker process holds the port: the call itself carries on without a browser handoff. Also
    ``None`` when ``closed()`` is true by the time the registration would be created (the call is
    shutting down), so a call that ended while it waited never leaves an entry behind.

    Every wait on a listener transition is shielded: one call being cancelled never cancels the
    transition other calls are waiting for."""
    key = _key(settings)
    while True:
        with _hosts_lock:
            host = _hosts.get(key)
            fresh = host is None
            if host is None:
                host = _hosts[key] = _Host(settings)
            closing = host.closing
        if closing:  # the previous listener is still closing: wait until its port is free
            await asyncio.shield(asyncio.wrap_future(host.closed))
            continue
        if fresh:
            start = asyncio.ensure_future(_start_host(host, key))
            try:
                started = await asyncio.shield(start)
            except asyncio.CancelledError:
                # Cancelled while starting: the start still runs to its end (and settles the
                # registry); a listener that is up and that no call has joined is closed again.
                settled = True
                try:
                    await asyncio.shield(start)
                except Exception:  # the start failed: it has already cleaned up after itself
                    settled = False
                if settled:
                    await host.release(None)
                raise
            if not started:
                return None
        elif not await asyncio.shield(asyncio.wrap_future(host.started)):
            return None
        abandoned = False
        with _hosts_lock:  # register under the lock `release` takes: a closing host is never joined
            if _hosts.get(key) is host and not host.closing:
                if not closed():
                    entry = host.router.register(runtime, room=room, capability=capability)
                    return HandoffRegistration(host, entry)
                abandoned = True
        if abandoned:  # the call ended meanwhile: close the listener if nobody else uses it
            await host.release(None)
            return None


class HandoffPortInUse(RuntimeError):
    """The configured handoff port is held by another process (a second worker)."""


_held: dict[tuple[str, int], socket.socket] = {}


def hold_handoff_port(settings: HandoffSettings) -> None:
    """Bind and hold the endpoint's port for the whole life of this worker process.

    Fails loudly, at worker startup (before the worker registers with LiveKit), when another
    process already holds the port. Several worker processes are not supported (the call registry
    lives in one process); a second one would otherwise run every call silently without browser
    handoff. The socket stays bound and listening for the life of the process, also while no call
    is active: the listener, once the first call has started it, serves from that very socket and
    then stays up (no call is registered: every request is refused), so no second worker can take
    the port at any time. A staff request that arrives before the first call waits in the kernel's
    queue until that call starts the listener, and is then refused."""
    key = (settings.host, settings.port)
    family = socket.AF_INET6 if ":" in settings.host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if key in _held:
            raise OSError("already held by this process")
        if sys.platform != "win32":  # as the listener does; on Windows it would allow hijacking
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(key)
        sock.listen(16)
    except OSError as exc:
        sock.close()
        raise HandoffPortInUse(
            f"HANDOFF_ENDPOINT_ENABLED=true but {settings.host}:{settings.port} cannot be bound "
            f"({type(exc).__name__}): another worker process probably holds it. Run exactly one "
            "worker process per handoff port, or disable the endpoint."
        ) from None
    _held[key] = sock


def start_worker_listener(settings: HandoffSettings, guest: GuestRoutes | None = None) -> None:
    """Start the handoff listener when the worker starts, before any call exists (S1-2).

    The port is held and the listener is bound here, so it is always on and every request is
    refused until a call registers (the router has no entries). This reuses the same host, request
    handling and registration as the first-call path (:func:`acquire_handoff_endpoint`); the only
    change is when the listener starts. Because the port is held, the listener stays up when the
    last call leaves.

    Raises :class:`HandoffPortInUse` when the port is held by another process or the listener cannot
    start, so a worker never runs without its always-on listener. Not for use inside a running event
    loop: it runs its own short-lived loop, and the listener runs on its own thread."""
    hold_handoff_port(settings)  # raises HandoffPortInUse
    key = _key(settings)
    host = _Host(settings, guest)
    with _hosts_lock:
        _hosts[key] = host
    started = asyncio.run(_start_host(host, key))
    if not started:
        with _hosts_lock:
            sock = _held.pop((settings.host, settings.port), None)
        if sock is not None:
            sock.close()
        raise HandoffPortInUse(
            f"the handoff listener could not start on {settings.host}:{settings.port}"
        )
    logger.info("handoff listener started with the worker (no calls registered)")
