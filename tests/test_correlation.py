"""Correlation-ID propagation tests."""

import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response

from tests.helpers import Tokens

HEADER = "X-Correlation-ID"


def _is_uuid4(value: str) -> bool:
    try:
        return uuid.UUID(value).version == 4
    except ValueError:
        return False


@pytest.mark.parametrize("valid", ["abc-123", "A.b_c-9", "x" * 128, "0"])
def test_valid_inbound_id_is_propagated(client: TestClient, valid: str) -> None:
    response = client.get("/healthz", headers={HEADER: valid})
    assert response.headers[HEADER] == valid


def test_missing_id_is_generated(client: TestClient) -> None:
    response = client.get("/healthz")
    assert _is_uuid4(response.headers[HEADER])


def test_generated_ids_are_unique(client: TestClient) -> None:
    first = client.get("/healthz").headers[HEADER]
    second = client.get("/healthz").headers[HEADER]
    assert first != second


@pytest.mark.parametrize(
    "invalid",
    ["", "x" * 129, "has space", "semi;colon", "slash/id", "<script>", "ünïcode"],
)
def test_invalid_or_oversized_id_is_regenerated(client: TestClient, invalid: str) -> None:
    response = client.get("/healthz", headers=[(HEADER.encode(), invalid.encode("utf-8"))])
    returned = response.headers[HEADER]
    assert returned != invalid
    assert _is_uuid4(returned)


def test_multiple_inbound_ids_are_regenerated(client: TestClient) -> None:
    response = client.get("/healthz", headers=[(HEADER, "one"), (HEADER, "two")])
    assert _is_uuid4(response.headers[HEADER])


def test_id_on_401_body_and_header(client: TestClient) -> None:
    response = client.get("/probe/authenticated", headers={HEADER: "corr-401"})
    assert response.status_code == 401
    assert response.headers[HEADER] == "corr-401"
    assert response.json()["correlation_id"] == "corr-401"


def test_id_on_403_body_and_header(client: TestClient, tokens: Tokens) -> None:
    response = client.get(
        "/probe/receptionist",
        headers={HEADER: "corr-403", "Authorization": f"Bearer {tokens.automation}"},
    )
    assert response.status_code == 403
    assert response.headers[HEADER] == "corr-403"
    assert response.json()["correlation_id"] == "corr-403"


def test_regenerated_id_matches_body_on_401(client: TestClient) -> None:
    response = client.get("/probe/authenticated", headers={HEADER: "bad id"})
    assert response.status_code == 401
    assert _is_uuid4(response.headers[HEADER])
    assert response.json()["correlation_id"] == response.headers[HEADER]


def test_id_on_404(client: TestClient) -> None:
    response = client.get("/does-not-exist", headers={HEADER: "corr-404"})
    assert response.status_code == 404
    assert response.headers[HEADER] == "corr-404"


@pytest.fixture
def lenient_client(app: FastAPI) -> TestClient:
    """Returns the server's 500 response instead of re-raising the exception."""
    return TestClient(app, raise_server_exceptions=False)


def _assert_internal_error(response: Response) -> dict[str, object]:
    assert response.status_code == 500
    body: dict[str, object] = response.json()
    assert body == {
        "status": "failed",
        "code": "internal_error",
        "correlation_id": body["correlation_id"],
        "retryable": False,
    }
    assert response.headers[HEADER] == body["correlation_id"]
    for leak in ("RuntimeError", "internal-detail-must-not-leak", "Traceback", "boom"):
        assert leak not in response.text
    return body


def test_unhandled_exception_returns_envelope_with_propagated_id(
    lenient_client: TestClient,
) -> None:
    response = lenient_client.get("/probe/boom", headers={HEADER: "corr-500"})
    body = _assert_internal_error(response)
    assert body["correlation_id"] == "corr-500"


def test_unhandled_exception_generates_id_when_missing(lenient_client: TestClient) -> None:
    body = _assert_internal_error(lenient_client.get("/probe/boom"))
    assert _is_uuid4(str(body["correlation_id"]))


def test_unhandled_exception_regenerates_invalid_id(lenient_client: TestClient) -> None:
    body = _assert_internal_error(lenient_client.get("/probe/boom", headers={HEADER: "bad id"}))
    assert body["correlation_id"] != "bad id"
    assert _is_uuid4(str(body["correlation_id"]))


def test_unhandled_exception_still_raised_to_server(client: TestClient) -> None:
    """The server still sees the exception (for its own logs); only the client is shielded."""
    with pytest.raises(RuntimeError):
        client.get("/probe/boom")
