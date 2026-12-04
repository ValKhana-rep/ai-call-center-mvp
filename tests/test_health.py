"""Tests for the liveness endpoint."""

from fastapi.testclient import TestClient


def test_healthz_returns_ok(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"status": "ok"}


def test_healthz_needs_no_authentication(client: TestClient) -> None:
    response = client.get("/healthz", headers={"Authorization": "Bearer not-a-real-token"})
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_unknown_path_returns_404(client: TestClient) -> None:
    response = client.get("/does-not-exist")
    assert response.status_code == 404


def test_healthz_rejects_post(client: TestClient) -> None:
    response = client.post("/healthz")
    assert response.status_code == 405
