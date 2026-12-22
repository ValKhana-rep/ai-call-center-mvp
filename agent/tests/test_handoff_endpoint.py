"""HANDOFF-01: the opt-in room-token endpoint and its settings.

Hermetic: no socket is opened (the no-network guard would refuse it). The transport-independent
request logic is driven directly, and the aiohttp handlers are driven through mocked requests.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any
from unittest import mock

import pytest
from aiohttp import web
from aiohttp.streams import StreamReader
from aiohttp.test_utils import make_mocked_request

from receptionist.config import (
    ApiCredential,
    ConfigError,
    HandoffSettings,
    load_handoff_settings,
    load_settings,
)
from receptionist.handoff_endpoint import (
    BODY_MAX,
    REFUSED_BODY,
    ROUTE,
    ROUTE_MAX_REQUESTS,
    HandoffEndpoint,
    HandoffRouter,
    Reply,
)
from receptionist.secrets import Secret
from tests.contract_fake import FakeSite
from tests.handoff_support import (
    ROOM_NAME,
    STAFF_USER,
    UNISSUED_TOKEN,
    Harness,
    handoff_call,
    live_mic,
    request_grant,
)

ORIGIN = "http://127.0.0.1:5173"
JSON = "application/json"
ENV: dict[str, str] = {
    "HANDOFF_ENDPOINT_ENABLED": "true",
    "HANDOFF_ENDPOINT_PORT": "8787",
    "HANDOFF_STAFF_ORIGIN": ORIGIN,
    "LIVEKIT_API_KEY": "MARKER-livekit-key",
    "LIVEKIT_API_SECRET": "MARKER-livekit-secret-synthetic-0123456789",
}
FULL_ENV = {
    "FRAPPE_BASE_URL": "https://frappe.invalid/",
    "FRAPPE_RECEPTIONIST_API_KEY": "rk",
    "FRAPPE_RECEPTIONIST_API_SECRET": "rs",
    "FRAPPE_TRUSTED_RUNTIME_API_KEY": "tk",
    "FRAPPE_TRUSTED_RUNTIME_API_SECRET": "ts",
    "GOOGLE_API_KEY": "synthetic-not-a-key",  # the default voice provider (gemini-live)
}


def settings(**overrides: Any) -> HandoffSettings:
    fields: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": 8787,
        "staff_origins": (ORIGIN,),
        "livekit_api_key": Secret("MARKER-livekit-key"),
        "livekit_api_secret": Secret("MARKER-livekit-secret-synthetic-0123456789"),
    }
    return HandoffSettings(**{**fields, **overrides})


def body_of(token: str) -> bytes:
    return json.dumps({"handoff_token": token}).encode()


# --- settings: disabled by default, explicit and strict when enabled ---------------------------


@pytest.mark.parametrize("flag", [None, "", "false", "0", "no", "FALSE"])
def test_the_endpoint_is_disabled_unless_explicitly_enabled(flag: str | None) -> None:
    env = {k: v for k, v in ENV.items() if k != "HANDOFF_ENDPOINT_ENABLED"}
    if flag is not None:
        env["HANDOFF_ENDPOINT_ENABLED"] = flag
    assert load_handoff_settings(env) is None
    assert load_handoff_settings({}) is None
    # The product settings carry no handoff unless it is enabled.
    assert load_settings(FULL_ENV).handoff is None
    assert load_settings({**FULL_ENV, **env}).handoff is None


def test_enabled_settings_are_exact_and_default_to_loopback() -> None:
    loaded = load_handoff_settings(ENV)
    assert loaded is not None
    assert (loaded.host, loaded.port, loaded.staff_origins) == ("127.0.0.1", 8787, (ORIGIN,))
    assert load_settings({**FULL_ENV, **ENV}).handoff == loaded
    # A private (tailnet) address is allowed by explicit setting; the origin is normalized.
    private = load_handoff_settings(
        {
            **ENV,
            "HANDOFF_ENDPOINT_HOST": "100.64.0.9",
            "HANDOFF_STAFF_ORIGIN": "HTTP://Staff.Example:5173",
        }
    )
    assert private is not None
    assert private.host == "100.64.0.9"
    assert private.staff_origins == ("http://staff.example:5173",)
    # Nothing prints the LiveKit secret.
    assert "livekit-secret" not in repr(loaded) and "livekit-secret" not in str(loaded)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("HANDOFF_ENDPOINT_ENABLED", "maybe"),
        ("HANDOFF_ENDPOINT_PORT", None),
        ("HANDOFF_ENDPOINT_PORT", "80"),
        ("HANDOFF_ENDPOINT_PORT", "70000"),
        ("HANDOFF_ENDPOINT_PORT", "eight"),
        ("HANDOFF_ENDPOINT_HOST", "0.0.0.0"),  # noqa: S104 - proving the wildcard is refused
        ("HANDOFF_ENDPOINT_HOST", "::"),
        ("HANDOFF_ENDPOINT_HOST", "example.test"),
        ("HANDOFF_STAFF_ORIGIN", None),
        ("HANDOFF_STAFF_ORIGIN", "*"),
        ("HANDOFF_STAFF_ORIGIN", "http://*.example.test"),
        ("HANDOFF_STAFF_ORIGIN", "http://127.0.0.1:5173/staff.html"),
        ("HANDOFF_STAFF_ORIGIN", "file://"),
        ("HANDOFF_STAFF_ORIGIN", "http://user@127.0.0.1:5173"),
        ("LIVEKIT_API_KEY", None),
        ("LIVEKIT_API_SECRET", None),
    ],
)
def test_enabled_but_invalid_settings_fail_naming_the_variable(
    name: str, value: str | None
) -> None:
    env = dict(ENV)
    if value is None:
        env.pop(name)
    else:
        env[name] = value
    with pytest.raises(ConfigError, match=name):
        load_handoff_settings(env)


# --- the request logic -------------------------------------------------------------------------


def endpoint_for(harness: Harness, **overrides: Any) -> HandoffEndpoint:
    return HandoffEndpoint(harness.handoff, settings(**overrides))


async def test_a_valid_token_from_the_staff_origin_gets_a_room_token_for_its_identity(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        token = await request_grant(site, await h.escalate())
        endpoint = endpoint_for(h)
        reply = await endpoint.process(origin=ORIGIN, content_type=JSON, body=body_of(token))
        assert reply.status == 200 and reply.allow_origin == ORIGIN
        payload = json.loads(reply.body)
        assert set(payload) == {"result", "room_token", "identity", "name"}
        assert payload["result"] == "ok" and payload["identity"] == STAFF_USER
        assert payload["name"] == "Sam Synthetic"
        assert payload["room_token"].startswith("MARKER-room-token-")
        assert h.minter.minted[0]["room"] == ROOM_NAME
        assert reply.extra == {"Cache-Control": "no-store"}
        # One admission per grant (round 3, H1): a second presentation of the same grant while the
        # first credential is outstanding gets the constant refusal and no second room token.
        again = await endpoint.process(
            origin=ORIGIN, content_type=JSON + "; charset=utf-8", body=body_of(token)
        )
        assert again.status == 403 and len(h.minter.minted) == 1
        # And the human who joins with it completes the handoff.
        h.room.join(STAFF_USER, live_mic())
        await asyncio.wait_for(h.done.wait(), 3)
        assert site.transfers == 1


async def test_every_refusal_is_the_same_constant_response(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        token = await request_grant(site, await h.escalate())
        endpoint = endpoint_for(h)
        oversize = b'{"handoff_token":"' + b"x" * BODY_MAX + b'"}'
        cases: dict[str, tuple[str | None, str | None, bytes | None]] = {
            "wrong origin": ("http://evil.example", JSON, body_of(token)),
            "no origin": (None, JSON, body_of(token)),
            "origin with other port": ("http://127.0.0.1:5174", JSON, body_of(token)),
            "wrong content type": (ORIGIN, "text/plain", body_of(token)),
            "no content type": (ORIGIN, None, body_of(token)),
            "no body": (ORIGIN, JSON, None),
            "oversize body": (ORIGIN, JSON, oversize),
            "not json": (ORIGIN, JSON, b"handoff_token=abc"),
            "not an object": (ORIGIN, JSON, b'["x"]'),
            "extra field": (ORIGIN, JSON, b'{"handoff_token":"x","room":"other"}'),
            "no token field": (ORIGIN, JSON, b"{}"),
            "token not a string": (ORIGIN, JSON, b'{"handoff_token":1}'),
            "unknown token": (ORIGIN, JSON, body_of(UNISSUED_TOKEN)),
            "empty token": (ORIGIN, JSON, body_of("")),
        }
        replies: dict[str, Reply] = {}
        for name, (origin, content_type, body) in cases.items():
            replies[name] = await endpoint.process(
                origin=origin, content_type=content_type, body=body
            )
        for name, reply in replies.items():
            assert (reply.status, reply.body) == (403, REFUSED_BODY), name
            assert reply.extra == {}
            # CORS headers only for the staff origin: other pages cannot read even a refusal.
            expected = ORIGIN if cases[name][0] == ORIGIN else None
            assert reply.allow_origin == expected, name
        assert h.minter.minted == []  # no room token for any of them
        # The server was asked only about the one well-formed but unknown token.
        validates = [r for r in site.requests if r.path.endswith("handoff.validate")]
        assert len(validates) == 1 and validates[0].params == {"handoff_token": UNISSUED_TOKEN}
        assert json.loads(REFUSED_BODY) == {"result": "refused"}


async def test_other_sessions_and_capped_presentations_get_the_same_refusal(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, max_presentations=2) as h:
        token = await request_grant(site, await h.escalate())
        async with handoff_call(
            site, credential, trusted_credential, ref="room-synthetic-0002"
        ) as other:
            foreign = await endpoint_for(other).process(
                origin=ORIGIN, content_type=JSON, body=body_of(token)
            )
        endpoint = endpoint_for(h)
        unknown = await endpoint.process(
            origin=ORIGIN, content_type=JSON, body=body_of(UNISSUED_TOKEN)
        )
        assert (foreign.status, foreign.body) == (unknown.status, unknown.body)
        assert (unknown.status, unknown.body) == (403, REFUSED_BODY)
        # The per-call attempt cap: a third presentation is refused even with the right token.
        await endpoint.process(
            origin=ORIGIN, content_type=JSON, body=body_of(UNISSUED_TOKEN + "-2")
        )
        capped = await endpoint.process(origin=ORIGIN, content_type=JSON, body=body_of(token))
        assert (capped.status, capped.body) == (403, REFUSED_BODY)
        assert h.minter.minted == []


async def test_a_failure_inside_the_runtime_is_the_same_refusal() -> None:
    runtime = mock.AsyncMock()
    runtime.present.side_effect = RuntimeError("synthetic: boom MARKER-handoff-0001")
    endpoint = HandoffEndpoint(runtime, settings())
    reply = await endpoint.process(origin=ORIGIN, content_type=JSON, body=body_of(UNISSUED_TOKEN))
    assert (reply.status, reply.body) == (403, REFUSED_BODY)


WEBSITE = "https://website.example"


def test_the_staff_origins_come_from_an_exact_comma_separated_list() -> None:
    env = {k: v for k, v in ENV.items() if k != "HANDOFF_STAFF_ORIGIN"}
    env["HANDOFF_STAFF_ORIGINS"] = f" {ORIGIN} , HTTPS://Website.example ,{ORIGIN}"
    loaded = load_handoff_settings(env)
    assert loaded is not None
    assert loaded.staff_origins == (ORIGIN, WEBSITE)  # trimmed, lower-cased, de-duplicated


@pytest.mark.parametrize(
    "listed",
    [
        "",  # no list: the single-origin variable is then required and missing
        f"{ORIGIN},",  # an empty entry
        "*",
        f"{ORIGIN},https://*.example.test",
        f"{ORIGIN},{WEBSITE}/path",
        f"{ORIGIN},{WEBSITE}?query=1",
        ",".join(f"https://o{i}.example.test" for i in range(9)),  # over the cap of 8
    ],
)
def test_an_invalid_origin_list_is_refused(listed: str) -> None:
    env = {k: v for k, v in ENV.items() if k != "HANDOFF_STAFF_ORIGIN"}
    env["HANDOFF_STAFF_ORIGINS"] = listed
    with pytest.raises(ConfigError):
        load_handoff_settings(env)


def test_the_single_and_the_list_variables_are_not_both_accepted() -> None:
    with pytest.raises(ConfigError, match="not both"):
        load_handoff_settings({**ENV, "HANDOFF_STAFF_ORIGINS": f"{ORIGIN},{WEBSITE}"})


def test_each_configured_origin_is_allowed_exactly_and_nothing_else() -> None:
    runtime = mock.AsyncMock()
    runtime.present.return_value = None  # every request reaches the origin check, then is refused
    endpoint = HandoffEndpoint(runtime, settings(staff_origins=(ORIGIN, WEBSITE)))
    for allowed in (ORIGIN, WEBSITE):
        assert endpoint.preflight(allowed).allow_origin == allowed
    for origin in (None, "", "*", "null", "https://website.example.evil", "http://website.example"):
        refused = endpoint.preflight(origin)
        assert (refused.status, refused.allow_origin) == (403, None)


async def test_a_listed_origin_is_echoed_and_an_unknown_origin_gets_no_cors_header() -> None:
    runtime = mock.AsyncMock()
    runtime.present.return_value = None
    endpoint = HandoffEndpoint(runtime, settings(staff_origins=(ORIGIN, WEBSITE)))
    listed = await endpoint.process(origin=WEBSITE, content_type=JSON, body=body_of(UNISSUED_TOKEN))
    assert (listed.status, listed.allow_origin) == (403, WEBSITE)
    unknown = await endpoint.process(
        origin="https://evil.example", content_type=JSON, body=body_of(UNISSUED_TOKEN)
    )
    assert (unknown.status, unknown.body, unknown.allow_origin) == (403, REFUSED_BODY, None)


def test_preflight_answers_only_the_staff_origin() -> None:
    endpoint = HandoffEndpoint(mock.AsyncMock(), settings())
    allowed = endpoint.preflight(ORIGIN)
    assert allowed.status == 204 and allowed.allow_origin == ORIGIN
    assert allowed.extra["Access-Control-Allow-Methods"] == "POST"
    assert allowed.extra["Access-Control-Allow-Headers"] == "Content-Type"
    for origin in (None, "http://evil.example", "*", "null"):
        refused = endpoint.preflight(origin)
        assert (refused.status, refused.body, refused.allow_origin) == (403, REFUSED_BODY, None)


# --- the aiohttp adapter (mocked requests; no socket) --------------------------------------------


def request(
    headers: Mapping[str, str], payload: bytes | None = None, *, method: str = "POST"
) -> web.Request:
    loop = asyncio.get_running_loop()
    stream = StreamReader(mock.Mock(_reading_paused=False), 2**16, loop=loop)
    if payload is not None:
        stream.feed_data(payload)
    stream.feed_eof()
    return make_mocked_request(
        method, ROUTE, headers=dict(headers), payload=stream, client_max_size=BODY_MAX
    )


async def test_the_adapter_serves_a_valid_request_and_sets_the_cors_and_cache_headers(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        token = await request_grant(site, await h.escalate())
        endpoint = endpoint_for(h)
        body = body_of(token)
        headers = {"Origin": ORIGIN, "Content-Type": JSON, "Content-Length": str(len(body))}
        response = await endpoint._post(request(headers, body))
        assert response.status == 200 and response.content_type == JSON
        assert response.headers["Access-Control-Allow-Origin"] == ORIGIN
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["Vary"] == "Origin"
        assert isinstance(response.body, bytes)
        assert json.loads(response.body)["identity"] == STAFF_USER


async def test_the_adapter_refuses_oversize_bodies_without_asking_the_server() -> None:
    runtime = mock.AsyncMock()
    endpoint = HandoffEndpoint(runtime, settings())
    too_big = b'{"handoff_token":"' + b"x" * (BODY_MAX + 10) + b'"}'
    headers = {"Origin": ORIGIN, "Content-Type": JSON}
    declared = await endpoint._post(
        request({**headers, "Content-Length": str(len(too_big))}, too_big)
    )
    chunked = await endpoint._post(request(headers, too_big))  # no declared length
    for response in (declared, chunked):
        assert response.status == 403 and response.body == REFUSED_BODY
        assert response.headers["Access-Control-Allow-Origin"] == ORIGIN
    runtime.present.assert_not_called()


async def test_the_adapter_refuses_the_wrong_origin_without_cors_headers() -> None:
    runtime = mock.AsyncMock()
    endpoint = HandoffEndpoint(runtime, settings())
    body = body_of(UNISSUED_TOKEN)
    headers = {
        "Origin": "http://evil.example",
        "Content-Type": JSON,
        "Content-Length": str(len(body)),
    }
    response = await endpoint._post(request(headers, body))
    assert response.status == 403 and response.body == REFUSED_BODY
    assert "Access-Control-Allow-Origin" not in response.headers
    preflight = await endpoint._options(request({"Origin": ORIGIN}, method="OPTIONS"))
    assert preflight.status == 204
    assert preflight.headers["Access-Control-Allow-Origin"] == ORIGIN
    runtime.present.assert_not_called()


def test_the_application_has_exactly_one_route_and_a_body_limit() -> None:
    app = HandoffEndpoint(mock.AsyncMock(), settings()).app()
    routes = sorted((r.method, r.resource.canonical) for r in app.router.routes() if r.resource)
    assert routes == [("OPTIONS", ROUTE), ("POST", ROUTE)]
    assert app._client_max_size == BODY_MAX == 1024


class RecordingSite:
    """Stands in for ``web.TCPSite``: records what it was asked to bind."""

    bound: list[tuple[str, int]] = []  # noqa: RUF012 - test double
    fail = False

    def __init__(self, runner: object, host: str, port: int) -> None:
        self.address = (host, port)

    async def start(self) -> None:
        if RecordingSite.fail:
            raise OSError("synthetic: address already in use")
        RecordingSite.bound.append(self.address)


async def test_the_listener_binds_only_the_configured_address_and_survives_a_busy_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(web, "TCPSite", RecordingSite)
    RecordingSite.bound, RecordingSite.fail = [], False
    endpoint = HandoffEndpoint(mock.AsyncMock(), settings(host="100.64.0.9", port=8800))
    assert await endpoint.start() is True
    assert RecordingSite.bound == [("100.64.0.9", 8800)]
    await endpoint.aclose()
    await endpoint.aclose()  # idempotent
    # Another call's job already holds the port: no listener, the call carries on.
    RecordingSite.fail = True
    busy = HandoffEndpoint(mock.AsyncMock(), settings())
    assert await busy.start() is False
    await busy.aclose()


async def test_a_malformed_handoff_token_never_consumes_the_router_window() -> None:
    """A token that is not of the server's shape is refused in process(), before the router: it
    never takes one of the router's request slots, however many arrive."""
    router = HandoffRouter(clock=lambda: 0.0)
    endpoint = HandoffEndpoint(router, settings())
    malformed = ["", "t", "unknown-token", "x" * 31, "x" * 257, "has space " + "x" * 40, "a/b" * 12]
    for token in malformed:
        for _ in range(ROUTE_MAX_REQUESTS + 1):
            reply = await endpoint.process(origin=ORIGIN, content_type=JSON, body=body_of(token))
            assert (reply.status, reply.body) == (403, REFUSED_BODY)
    assert router._admit() == []  # the window is untouched: no slot was taken


async def test_a_well_shaped_handoff_token_still_consumes_the_router_window() -> None:
    router = HandoffRouter(clock=lambda: 0.0)
    endpoint = HandoffEndpoint(router, settings())
    for _ in range(ROUTE_MAX_REQUESTS):
        reply = await endpoint.process(
            origin=ORIGIN, content_type=JSON, body=body_of(UNISSUED_TOKEN)
        )
        assert (reply.status, reply.body) == (403, REFUSED_BODY)  # refused by the router
    assert router._admit() is None  # the window is full: the well-shaped requests were counted
