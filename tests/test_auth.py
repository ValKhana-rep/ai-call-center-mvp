"""401/403 boundary tests for service bearer-token authentication."""

import hmac
import secrets

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from pydantic import SecretStr

from gateway.app import create_app
from gateway.auth import Authenticator, require_roles
from gateway.settings import ServiceCredential, Settings
from tests.conftest import probe_router
from tests.helpers import Tokens, sha256_hex

AUTHENTICATED = "/probe/authenticated"
RECEPTIONIST_ONLY = "/probe/receptionist"


def _assert_rejected(response: Response, status_code: int, code: str) -> None:
    assert response.status_code == status_code
    body = response.json()
    assert set(body) == {"status", "code", "correlation_id", "retryable"}
    assert body["status"] == "rejected"
    assert body["code"] == code
    assert body["retryable"] is False
    assert body["correlation_id"]
    assert response.headers["X-Correlation-ID"] == body["correlation_id"]


def _assert_401(response: Response) -> None:
    _assert_rejected(response, 401, "unauthenticated")
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_missing_authorization_header(client: TestClient) -> None:
    _assert_401(client.get(AUTHENTICATED))


@pytest.mark.parametrize(
    "header",
    [
        "Basic dXNlcjpwYXNz",
        "Token abc",
        "Bearer",
        "Bearer ",
        "Bearer  ",
        "",
        "Bearertoken",
    ],
)
def test_malformed_or_empty_bearer(client: TestClient, header: str) -> None:
    _assert_401(client.get(AUTHENTICATED, headers={"Authorization": header}))


def test_wrong_scheme_with_valid_token(client: TestClient, tokens: Tokens) -> None:
    response = client.get(AUTHENTICATED, headers={"Authorization": f"Basic {tokens.receptionist}"})
    _assert_401(response)


def test_unknown_token(client: TestClient) -> None:
    unknown = secrets.token_urlsafe(32)
    response = client.get(AUTHENTICATED, headers={"Authorization": f"Bearer {unknown}"})
    _assert_401(response)
    assert unknown not in response.text


def test_presenting_the_hash_instead_of_token_is_rejected(
    client: TestClient, tokens: Tokens
) -> None:
    digest = sha256_hex(tokens.receptionist)
    _assert_401(client.get(AUTHENTICATED, headers={"Authorization": f"Bearer {digest}"}))


def test_oversized_header_rejected(client: TestClient) -> None:
    _assert_401(client.get(AUTHENTICATED, headers={"Authorization": "Bearer " + "a" * 5000}))


def test_duplicate_authorization_headers_rejected(client: TestClient, tokens: Tokens) -> None:
    response = client.get(
        AUTHENTICATED,
        headers=[
            ("Authorization", f"Bearer {tokens.receptionist}"),
            ("Authorization", f"Bearer {tokens.automation}"),
        ],
    )
    _assert_401(response)


def test_401_does_not_echo_token(client: TestClient, tokens: Tokens) -> None:
    near_miss = tokens.receptionist + "x"
    response = client.get(AUTHENTICATED, headers={"Authorization": f"Bearer {near_miss}"})
    _assert_401(response)
    assert near_miss not in response.text
    assert all(near_miss not in value for value in response.headers.values())


def test_valid_token_resolves_server_side_actor(client: TestClient, tokens: Tokens) -> None:
    response = client.get(AUTHENTICATED, headers={"Authorization": f"Bearer {tokens.automation}"})
    assert response.status_code == 200
    assert response.json() == {
        "actor_id": "automation",
        "actor_type": "service",
        "roles": ["automation_service"],
    }


def test_bearer_scheme_is_case_insensitive(client: TestClient, tokens: Tokens) -> None:
    response = client.get(AUTHENTICATED, headers={"Authorization": f"bearer {tokens.receptionist}"})
    assert response.status_code == 200


def test_permitted_role_returns_200(client: TestClient, tokens: Tokens) -> None:
    response = client.get(
        RECEPTIONIST_ONLY, headers={"Authorization": f"Bearer {tokens.receptionist}"}
    )
    assert response.status_code == 200
    assert response.json() == {"actor_id": "receptionist", "roles": ["receptionist_service"]}


def test_wrong_role_returns_403(client: TestClient, tokens: Tokens) -> None:
    response = client.get(
        RECEPTIONIST_ONLY, headers={"Authorization": f"Bearer {tokens.automation}"}
    )
    _assert_rejected(response, 403, "forbidden")
    assert "WWW-Authenticate" not in response.headers
    assert tokens.automation not in response.text


def test_unauthenticated_on_role_route_is_401_not_403(client: TestClient) -> None:
    _assert_401(client.get(RECEPTIONIST_ONLY))


@pytest.mark.parametrize(
    "spoof_headers",
    [
        {"X-Role": "receptionist_service"},
        {"X-Roles": "receptionist_service"},
        {"X-Actor-Roles": "receptionist_service"},
        {"X-Actor-Id": "receptionist"},
    ],
)
def test_client_supplied_role_headers_ignored(
    client: TestClient, tokens: Tokens, spoof_headers: dict[str, str]
) -> None:
    headers = {"Authorization": f"Bearer {tokens.automation}", **spoof_headers}
    _assert_rejected(client.get(RECEPTIONIST_ONLY, headers=headers), 403, "forbidden")

    response = client.get(AUTHENTICATED, headers=headers)
    assert response.json()["actor_id"] == "automation"
    assert response.json()["roles"] == ["automation_service"]


def test_role_query_and_body_ignored(client: TestClient, tokens: Tokens) -> None:
    response = client.request(
        "GET",
        RECEPTIONIST_ONLY,
        params={"role": "receptionist_service"},
        json={"roles": ["receptionist_service"]},
        headers={"Authorization": f"Bearer {tokens.automation}"},
    )
    _assert_rejected(response, 403, "forbidden")


def test_require_roles_needs_a_role() -> None:
    with pytest.raises(ValueError, match="at least one role"):
        require_roles()


def test_require_roles_rejects_unknown_role() -> None:
    with pytest.raises(ValueError):
        require_roles("superuser")  # type: ignore[arg-type]


def test_any_of_roles_route_admits_each_role_and_rejects_others(
    settings: Settings, tokens: Tokens
) -> None:
    """``require_roles(A, B)`` admits holders of A or of B and rejects a third principal."""
    outsider = secrets.token_urlsafe(32)
    # A principal holding none of the permitted roles. Validated settings require at
    # least one role and Phase 0 has only two, so build this credential unvalidated.
    roleless = ServiceCredential.model_construct(
        token_sha256=SecretStr(sha256_hex(outsider)), roles=frozenset()
    )
    three = Settings(
        environment="test",
        service_credentials={**settings.service_credentials, "outsider": roleless},
    )
    application = create_app(three)
    application.include_router(probe_router())
    client = TestClient(application)

    for actor_id, token, role in (
        ("receptionist", tokens.receptionist, "receptionist_service"),
        ("automation", tokens.automation, "automation_service"),
    ):
        response = client.get("/probe/any-service", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
        assert response.json() == {"actor_id": actor_id, "roles": [role]}

    # The outsider authenticates (not 401) but holds neither role.
    assert (
        client.get(
            "/probe/authenticated", headers={"Authorization": f"Bearer {outsider}"}
        ).status_code
        == 200
    )
    response = client.get("/probe/any-service", headers={"Authorization": f"Bearer {outsider}"})
    _assert_rejected(response, 403, "forbidden")


@pytest.mark.parametrize("which", ["first", "last", "unknown"])
def test_every_configured_digest_is_compared(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tokens: Tokens, which: str
) -> None:
    """No early exit: the comparison count equals the credential count, match or not."""
    calls = 0
    real_compare = hmac.compare_digest

    def counting_compare(a: bytes, b: bytes) -> bool:
        nonlocal calls
        calls += 1
        return real_compare(a, b)

    # gateway.auth calls hmac.compare_digest by attribute lookup, so this is seen there.
    monkeypatch.setattr(hmac, "compare_digest", counting_compare)
    authenticator = Authenticator(settings)
    configured = list(settings.service_credentials)
    assert configured == ["receptionist", "automation"]  # "first" really is first

    token = {
        "first": tokens.receptionist,
        "last": tokens.automation,
        "unknown": secrets.token_urlsafe(32),
    }[which]
    actor = authenticator.authenticate(token)

    assert calls == len(configured)
    expected = {"first": "receptionist", "last": "automation", "unknown": None}[which]
    assert (actor.actor_id if actor else None) == expected


def test_authenticator_repr_hides_hashes(client: TestClient, tokens: Tokens) -> None:
    rendered = repr(client.app.state.authenticator)  # type: ignore[attr-defined]
    assert sha256_hex(tokens.receptionist) not in rendered
    assert sha256_hex(tokens.automation) not in rendered
