"""FastAPI application factory."""

from fastapi import FastAPI
from starlette.types import ASGIApp

from gateway.auth import Authenticator
from gateway.correlation import CorrelationIdMiddleware
from gateway.errors import GatewayError, gateway_error_handler, internal_error_handler
from gateway.settings import Settings, load_settings


class GatewayApp(FastAPI):
    """FastAPI with :class:`CorrelationIdMiddleware` as the outermost ASGI layer.

    Starlette places ``ServerErrorMiddleware`` outside every middleware added
    with ``add_middleware``, so a 500 it renders would bypass correlation.
    Wrapping the whole built stack puts the ``X-Correlation-ID`` header on every
    response the application sends, including unhandled-exception 500s.
    """

    def build_middleware_stack(self) -> ASGIApp:
        return CorrelationIdMiddleware(super().build_middleware_stack())


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the gateway application.

    ``settings`` defaults to :func:`load_settings` (``GATEWAY_*`` environment
    variables); invalid or missing configuration raises a sanitized
    :class:`~gateway.settings.SettingsConfigurationError` here.
    Run with ``uvicorn --factory --app-dir src gateway.app:create_app``.
    """
    if settings is None:
        settings = load_settings()

    docs_enabled = settings.expose_api_docs
    application = GatewayApp(
        title="ai-call-center-gateway",
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )
    application.state.settings = settings
    application.state.authenticator = Authenticator(settings)
    application.add_exception_handler(GatewayError, gateway_error_handler)
    # Exception (or 500) handlers are installed on ServerErrorMiddleware.
    application.add_exception_handler(Exception, internal_error_handler)

    @application.get("/healthz")
    def healthz() -> dict[str, str]:
        """Liveness probe: no auth, no downstream calls, no host/version details."""
        return {"status": "ok"}

    return application
