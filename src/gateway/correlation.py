"""Correlation-ID middleware.

An inbound ``X-Correlation-ID`` is kept only if it is a single header matching
``^[A-Za-z0-9._-]{1,128}$``; otherwise a UUID4 is generated. The ID is stored
in the request state and always returned in the response header.
"""

import re
import uuid

from fastapi import Request
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

HEADER_NAME = "X-Correlation-ID"
_HEADER_KEY = HEADER_NAME.lower().encode("latin-1")
_VALID_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_STATE_KEY = "correlation_id"


def _resolve(scope: Scope) -> str:
    values: list[bytes] = [value for key, value in scope["headers"] if key.lower() == _HEADER_KEY]
    if len(values) == 1:
        candidate = values[0].decode("latin-1")
        if _VALID_ID.fullmatch(candidate) is not None:
            return candidate
    return str(uuid.uuid4())


class CorrelationIdMiddleware:
    """Pure ASGI middleware that assigns and echoes the correlation ID."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        correlation_id = _resolve(scope)
        scope.setdefault("state", {})[_STATE_KEY] = correlation_id

        async def send_with_header(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)[HEADER_NAME] = correlation_id
            await send(message)

        await self.app(scope, receive, send_with_header)


def get_correlation_id(request: Request) -> str:
    """Return the request's correlation ID (usable as a FastAPI dependency)."""
    value = getattr(request.state, _STATE_KEY, None)
    if isinstance(value, str):
        return value
    # Not reached when the middleware is installed; never return an empty ID.
    generated = str(uuid.uuid4())
    setattr(request.state, _STATE_KEY, generated)
    return generated
