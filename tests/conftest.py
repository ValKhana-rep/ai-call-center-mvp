"""Shared hermetic fixtures: synthetic tokens generated per test, no host config."""

import os
import secrets
from collections.abc import Iterator
from typing import Annotated

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient

from gateway.actor import ActorContext, Role
from gateway.app import create_app
from gateway.auth import require_actor, require_roles
from gateway.settings import ServiceCredential, Settings
from tests.helpers import Tokens, sha256_hex


@pytest.fixture(autouse=True)
def _isolate_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Remove any host GATEWAY_* variables so tests never read real config."""
    for name in list(os.environ):
        if name.upper().startswith("GATEWAY_"):
            monkeypatch.delenv(name)
    yield


@pytest.fixture
def tokens() -> Tokens:
    return Tokens(
        receptionist=secrets.token_urlsafe(32),
        automation=secrets.token_urlsafe(32),
    )


@pytest.fixture
def settings(tokens: Tokens) -> Settings:
    return Settings(
        environment="test",
        service_credentials={
            "receptionist": ServiceCredential(
                token_sha256=sha256_hex(tokens.receptionist),  # type: ignore[arg-type]
                roles=frozenset({Role.RECEPTIONIST_SERVICE}),
            ),
            "automation": ServiceCredential(
                token_sha256=sha256_hex(tokens.automation),  # type: ignore[arg-type]
                roles=frozenset({Role.AUTOMATION_SERVICE}),
            ),
        },
    )


def probe_router() -> APIRouter:
    """Test-only routes; production code has no business routes yet."""
    router = APIRouter(prefix="/probe")

    @router.get("/authenticated")
    async def authenticated(
        actor: Annotated[ActorContext, Depends(require_actor)],
    ) -> dict[str, object]:
        return {
            "actor_id": actor.actor_id,
            "actor_type": actor.actor_type,
            "roles": sorted(actor.roles),
        }

    @router.get("/receptionist")
    async def receptionist(
        actor: Annotated[ActorContext, Depends(require_roles(Role.RECEPTIONIST_SERVICE))],
    ) -> dict[str, object]:
        return {"actor_id": actor.actor_id, "roles": sorted(actor.roles)}

    @router.get("/any-service")
    async def any_service(
        actor: Annotated[
            ActorContext,
            Depends(require_roles(Role.RECEPTIONIST_SERVICE, Role.AUTOMATION_SERVICE)),
        ],
    ) -> dict[str, object]:
        return {"actor_id": actor.actor_id, "roles": sorted(actor.roles)}

    @router.get("/boom")
    async def boom() -> None:
        raise RuntimeError("synthetic failure: internal-detail-must-not-leak")

    return router


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    application = create_app(settings)
    application.include_router(probe_router())
    return application


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app)
