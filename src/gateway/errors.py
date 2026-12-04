"""Error envelope (docs/03, docs/12 §2) for gateway-raised errors."""

from collections.abc import Mapping

from fastapi import Request
from fastapi.responses import JSONResponse

from gateway.correlation import get_correlation_id


class GatewayError(Exception):
    """An error rendered as ``{status, code, correlation_id, retryable}``."""

    def __init__(
        self,
        status_code: int,
        code: str,
        *,
        status: str = "rejected",
        retryable: bool = False,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.status = status
        self.retryable = retryable
        self.headers = dict(headers or {})


async def gateway_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Render a :class:`GatewayError` with no stack trace or internal detail."""
    if not isinstance(exc, GatewayError):  # registered only for GatewayError
        raise exc
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "status": exc.status,
            "code": exc.code,
            "correlation_id": get_correlation_id(request),
            "retryable": exc.retryable,
        },
        headers=exc.headers,
    )


async def internal_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Render any unhandled exception as a generic 500 envelope.

    The exception type, message and stack trace are never included.
    """
    del exc  # deliberately unused: nothing about it reaches the client
    return JSONResponse(
        status_code=500,
        content={
            "status": "failed",
            "code": "internal_error",
            "correlation_id": get_correlation_id(request),
            "retryable": False,
        },
    )
