"""OpenAPI and interactive docs are off unless explicitly enabled."""

import pytest
from fastapi.testclient import TestClient

from gateway.app import create_app
from gateway.settings import Settings

DOC_PATHS = ["/openapi.json", "/docs", "/redoc"]


@pytest.mark.parametrize("path", DOC_PATHS)
def test_docs_disabled_by_default(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 404


@pytest.mark.parametrize("path", DOC_PATHS)
def test_docs_enabled_when_setting_on(settings: Settings, path: str) -> None:
    enabled = settings.model_copy(update={"expose_api_docs": True})
    response = TestClient(create_app(enabled)).get(path)
    assert response.status_code == 200
