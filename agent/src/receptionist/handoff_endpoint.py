"""The opt-in room-token endpoint for the browser human handoff (HANDOFF-01; docs/12 §1.10).

This is a listener inside the existing worker job process, not a new service, and it exists
because nothing smaller works: the staff member's browser is not in the LiveKit room, a room token
can only be signed by the holder of the LiveKit secret (this worker), and the worker has no other
channel to a browser. It has exactly one route:

    POST /handoff/room-token   {"handoff_token": "<token>"}

and answers either ``200 {"result": "ok", "room_token", "identity", "name"}`` or, for EVERY
refusal, the same ``403 {"result": "refused"}`` (wrong origin, bad content type, oversize or
malformed body, unknown/expired/consumed/other-session token, capped attempts, ended session).
It is bound to this one call: it validates against this call's AI session and mints a token for
this call's room only.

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
import json
import logging
from dataclasses import dataclass, field
from typing import Final

from aiohttp import web

from receptionist.config import HandoffSettings
from receptionist.handoff import HandoffRuntime

logger = logging.getLogger("receptionist.handoff.endpoint")

ROUTE: Final = "/handoff/room-token"
BODY_MAX: Final = 1024  # bytes; a token is at most 256 characters
READ_TIMEOUT: Final = 5.0
REFUSED_BODY: Final = b'{"result":"refused"}'
JSON_TYPE: Final = "application/json"


@dataclass(frozen=True)
class Reply:
    status: int
    body: bytes
    allow_origin: str | None = None  # echoed only when the request's origin is the staff origin
    extra: dict[str, str] = field(default_factory=dict)


class HandoffEndpoint:
    """Request logic (transport independent) plus the aiohttp adapter."""

    def __init__(self, handoff: HandoffRuntime, settings: HandoffSettings) -> None:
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
