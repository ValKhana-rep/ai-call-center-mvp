"""S1-3 and S1-3a: the guest call-token endpoint (call-token-api.md sections 1 to 6, tokens.md 4).

Hermetic: mocked aiohttp requests (no socket), a SQLite ledger in ``tmp_path``, an injected clock,
campaign admissions signed with the synthetic test key, and every token decoded with
``livekit.api.TokenVerifier``.
"""

from __future__ import annotations

import base64
import json
import logging
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

import jwt
import pytest
from livekit import api
from livekit.protocol.agent_dispatch import JRP_NEVER

from receptionist.guest_contract import (
    AGENT_NAME,
    CHAT_FOOTER,
    CHAT_HEADER,
    CONTRACT_NAME,
    GUEST_BODY_MAX,
    ROLE_ATTR,
    ROOM_PREFIX,
)
from receptionist.guest_ledger import EXPIRED, RESERVED, MeasuredUsage
from receptionist.guest_token import (
    RateLimiter,
    RealIpResolver,
    Untrusted,
    activate,
    finish_guest,
    guest_call_limit_s,
    guest_connected,
    guest_job_from_metadata,
)
from receptionist.handoff import LiveKitTokenMinter
from receptionist.ids import is_ulid
from receptionist.secrets import Secret
from tests.guest_support import (
    ADMISSION_KEY_TEXT,
    CAMPAIGN,
    HISTORY_TEXT,
    LIVEKIT_KEY,
    LIVEKIT_SECRET,
    LIVEKIT_URL,
    ORIGIN,
    OTHER_ORIGIN,
    OUTSIDE_PEER,
    TRUSTED_PEER,
    Clock,
    admission_token,
    body_of,
    claims_of,
    endpoint_for,
    ledger_at,
    make_settings,
    post,
    real_minter,
    reservation_rows,
)

STAFF_ROOM = "room-synthetic-0001"
RUN_TWO = "acc-ah-protocol-r2-20261218"
RUN_THREE = "acc-ah-protocol-r3-20261218"
# Not a JWT: the shape check refuses it as invalid_request (400), before any verification.
NOT_A_JWT = "MARKER-admission-0001"
# JWT-shaped but unsigned or forged: verification refuses it (403 admission_invalid).
JWT_SHAPED = "aaaaaaaa.bbbbbbbb.cccccccc"
CONTRACT_KEYS = {
    "server_url",
    "participant_token",
    "room_name",
    "participant_identity",
    "call_key",
    "expires_in_s",
    "max_call_s",
    "contract",
}


def raw(response: Any) -> bytes:
    """The response body as bytes (aiohttp types it as bytes | Payload | None)."""
    body = response.body
    assert isinstance(body, bytes | bytearray), body
    return bytes(body)


def room_config(token: str) -> Any:
    config = verifier().verify(token).room_config
    assert config is not None
    return config


def verifier() -> api.TokenVerifier:
    return api.TokenVerifier(LIVEKIT_KEY, LIVEKIT_SECRET)


def error_of(response: Any) -> dict[str, str]:
    """The contract error body: ``{"error": code}`` and nothing else."""
    body = json.loads(response.body)
    assert set(body) == {"error"}
    return dict(body)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def unsigned_token(header: dict[str, str], claims: dict[str, Any]) -> str:
    """A token with the given header and an arbitrary (wrong) signature segment."""
    head = _b64(json.dumps(header, separators=(",", ":")).encode())
    body = _b64(json.dumps(claims, separators=(",", ":")).encode())
    return f"{head}.{body}.{_b64(b'x' * 32)}"


async def mint_one(tmp_path: Path, clock: Clock, run: str = "acc-ah-protocol-r1-20261218") -> Any:
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock)
    response = await endpoint.handle(post(body_of(admission_token(clock, run=run))))
    assert response.status == 201, response.body
    return response, json.loads(raw(response))


_CAP_SETTERS = {
    "max_calls": "UPDATE campaign SET max_calls = ? WHERE name = ?",
}


def cap(ledger: Any, column: str, value: int) -> None:
    conn = sqlite3.connect(ledger._path)
    try:
        conn.execute(_CAP_SETTERS[column], (value, CAMPAIGN))
        conn.commit()
    finally:
        conn.close()


# --- the response: the contract's 201 body -----------------------------------------------------


async def test_the_201_body_is_the_contract_and_nothing_else(tmp_path: Path) -> None:
    clock = Clock()
    response, payload = await mint_one(tmp_path, clock)
    assert response.headers["Cache-Control"] == "no-store"
    assert set(payload) == CONTRACT_KEYS
    assert payload["server_url"] == LIVEKIT_URL
    assert payload["room_name"] == payload["call_key"]
    assert payload["room_name"].startswith(ROOM_PREFIX) and is_ulid(
        payload["room_name"][len(ROOM_PREFIX) :]
    )
    assert payload["participant_identity"].startswith("guest-")
    assert is_ulid(payload["participant_identity"][len("guest-") :])
    assert payload["expires_in_s"] == 120
    assert payload["max_call_s"] == 360  # the admission's max_call_s (AH-01 is a 6-minute call)
    assert payload["contract"] == CONTRACT_NAME


# --- the token: claims shape and the staff token -----------------------------------------------


async def test_token_claims_shape(tmp_path: Path) -> None:
    clock = Clock()
    _, payload = await mint_one(tmp_path, clock)
    claims = verifier().verify(payload["participant_token"])
    video = claims.video
    assert video is not None
    assert video.room_join is True and video.room == payload["room_name"]
    assert video.can_publish is True and video.can_publish_sources == ["microphone"]
    assert video.can_subscribe is True and video.can_publish_data is True
    assert video.can_update_own_metadata is False
    assert not video.hidden
    assert not (video.room_admin or video.room_create or video.room_list or video.room_record)
    assert claims.identity == payload["participant_identity"]
    assert claims.name == "Guest"
    assert claims.attributes == ROLE_ATTR
    raw = jwt.decode(payload["participant_token"], options={"verify_signature": False})
    assert raw["exp"] - raw["nbf"] <= 120

    room_config = claims.room_config
    assert room_config is not None
    assert room_config.name == payload["room_name"]
    assert room_config.max_participants == 3
    assert room_config.empty_timeout == 30
    assert room_config.departure_timeout == 660  # finalize_window_ms + 60 s (tokens.md section 4)
    assert len(room_config.agents) == 1
    dispatch = room_config.agents[0]
    assert dispatch.agent_name == AGENT_NAME
    assert dispatch.restart_policy == JRP_NEVER
    reservation = json.loads(dispatch.metadata)
    assert reservation == {
        "v": 1,
        "reservation": "res-" + payload["room_name"][len(ROOM_PREFIX) :],
        "ctx": None,
    }
    assert guest_job_from_metadata(dispatch.metadata) is not None


async def test_each_call_gets_its_own_room_and_identity(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock, settings=make_settings(max_concurrent=2))
    first = raw(await endpoint.handle(post(body_of(admission_token(clock)))))
    second = raw(await endpoint.handle(post(body_of(admission_token(clock, run=RUN_TWO)))))
    first_body, second_body = json.loads(first), json.loads(second)
    assert first_body["room_name"] != second_body["room_name"]
    assert first_body["participant_identity"] != second_body["participant_identity"]


def test_staff_token_cannot_publish_before_the_grant(tmp_path: Path) -> None:
    minter = LiveKitTokenMinter(Secret(LIVEKIT_KEY), Secret(LIVEKIT_SECRET))
    token = minter.mint(
        identity="staff-synthetic",
        name="Sam Synthetic",
        room=STAFF_ROOM,
        ttl=timedelta(seconds=300),
    )
    claims = verifier().verify(token.reveal())
    assert claims.video is not None
    assert claims.video.can_publish is False and claims.video.can_publish_sources == []
    assert claims.video.can_publish_data is False  # the caller channel RPCs stay closed to staff
    assert claims.video.can_update_own_metadata is False
    assert claims.room_config is None and not claims.attributes


async def test_reservation_is_committed_before_the_token_is_minted(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    admission = admission_token(clock)
    seen: dict[str, Any] = {}
    real = real_minter()

    class CheckingMinter:
        def mint_guest(self, **kwargs: Any) -> Secret:
            rows = reservation_rows(ledger)  # a second connection: only committed rows are visible
            seen["states"] = [row["state"] for row in rows]
            seen["reservation"] = kwargs["reservation_ref"]
            return real.mint_guest(**kwargs)

    endpoint = endpoint_for(ledger, clock, minter=CheckingMinter())
    response = await endpoint.handle(post(body_of(admission)))
    assert response.status == 201
    assert seen["states"] == [RESERVED]
    assert seen["reservation"] == "res-" + reservation_rows(ledger)[0]["id"]


async def test_a_failed_mint_releases_the_reservation_and_is_unavailable(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    admission = admission_token(clock)

    class BrokenMinter:
        def mint_guest(self, **_: Any) -> Secret:
            raise RuntimeError("synthetic mint failure")

    endpoint = endpoint_for(ledger, clock, minter=BrokenMinter())
    response = await endpoint.handle(post(body_of(admission)))
    assert response.status == 503 and error_of(response) == {"error": "unavailable"}
    assert [row["state"] for row in reservation_rows(ledger)] == [EXPIRED]


# --- admission in the endpoint (S1-3a: the JWT is verified before the ledger) -------------------


async def test_a_second_use_of_one_admission_is_admission_used(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    admission = admission_token(clock)
    endpoint = endpoint_for(ledger, clock)
    assert (await endpoint.handle(post(body_of(admission)))).status == 201
    second = await endpoint.handle(post(body_of(admission)))
    assert second.status == 403 and error_of(second) == {"error": "admission_used"}
    assert len(reservation_rows(ledger)) == 1


async def test_an_expired_admission_is_admission_invalid(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    admission = admission_token(clock)
    clock.advance(305)  # exp is iat + 300; the leeway is 5 s
    endpoint = endpoint_for(ledger, clock)
    response = await endpoint.handle(post(body_of(admission)))
    assert response.status == 403 and error_of(response) == {"error": "admission_invalid"}
    assert reservation_rows(ledger) == []


async def test_a_bad_signature_is_admission_invalid_and_reserves_nothing(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    forged = admission_token(clock, key=b"y" * 32)
    endpoint = endpoint_for(ledger, clock)
    response = await endpoint.handle(post(body_of(forged)))
    assert response.status == 403 and error_of(response) == {"error": "admission_invalid"}
    assert reservation_rows(ledger) == []


async def test_alg_none_is_admission_invalid(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    claims = claims_of(admission_token(clock))
    unsigned = unsigned_token({"alg": "none", "typ": "JWT"}, claims)
    endpoint = endpoint_for(ledger, clock)
    response = await endpoint.handle(post(body_of(unsigned)))
    assert response.status == 403 and error_of(response) == {"error": "admission_invalid"}
    assert reservation_rows(ledger) == []


async def test_a_verification_failure_is_never_unavailable(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    claims = claims_of(admission_token(clock))
    endpoint = endpoint_for(ledger, clock)
    response = await endpoint.handle(post(body_of(unsigned_token({"alg": "HS512"}, claims))))
    assert response.status == 403
    assert error_of(response) == {"error": "admission_invalid"}


async def test_a_non_jwt_admission_is_invalid_request(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock)
    response = await endpoint.handle(post(body_of(NOT_A_JWT)))
    assert response.status == 400 and error_of(response) == {"error": "invalid_request"}
    assert reservation_rows(ledger) == []


async def test_an_admission_for_another_campaign_is_admission_invalid(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    other = endpoint_for(ledger, clock, settings=make_settings(campaign="other-campaign"))
    response = await other.handle(post(body_of(admission_token(clock))))
    assert response.status == 403 and error_of(response) == {"error": "admission_invalid"}


async def test_the_concurrency_cap_is_capacity_and_the_budget_is_budget_exhausted(
    tmp_path: Path,
) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock)
    assert (await endpoint.handle(post(body_of(admission_token(clock))))).status == 201
    busy = await endpoint.handle(post(body_of(admission_token(clock, run=RUN_TWO))))
    assert busy.status == 503 and error_of(busy) == {"error": "capacity"}

    # A roomier endpoint isolates the budget refusal from the concurrency cap (checked first).
    cap(ledger, "max_calls", 1)
    roomy = endpoint_for(ledger, clock, settings=make_settings(max_concurrent=5))
    spent = await roomy.handle(post(body_of(admission_token(clock, run=RUN_THREE))))
    assert spent.status == 503 and error_of(spent) == {"error": "budget_exhausted"}


async def test_a_third_rerun_is_budget_exhausted(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock, settings=make_settings(max_concurrent=10))
    for _ in range(2):
        ok = await endpoint.handle(post(body_of(admission_token(clock, kind="rerun"))))
        assert ok.status == 201
    third = await endpoint.handle(post(body_of(admission_token(clock, kind="rerun"))))
    assert third.status == 503 and error_of(third) == {"error": "budget_exhausted"}
    assert len(reservation_rows(ledger)) == 2


async def test_the_201_max_call_s_is_the_claims_value(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock)
    response = await endpoint.handle(post(body_of(admission_token(clock, max_call_s=420))))
    assert response.status == 201
    assert json.loads(raw(response))["max_call_s"] == 420
    reservation_id = reservation_rows(ledger)[0]["id"]
    activate(endpoint)
    try:
        assert await guest_call_limit_s(reservation_id) == 420.0
    finally:
        activate(None)


# --- the wire contract: request shape (sections 1 and 2) ----------------------------------------


@pytest.mark.parametrize(
    ("label", "request_kwargs", "status", "code"),
    [
        ("origin", {"headers": {"Origin": OTHER_ORIGIN}}, 403, "origin_refused"),
        ("no_origin", {"headers": {"Origin": ""}}, 403, "origin_refused"),
        (
            "content_type",
            {"headers": {"Content-Type": "text/plain"}},
            415,
            "unsupported_media_type",
        ),
        (
            "charset",
            {"headers": {"Content-Type": "application/json; charset=latin-1"}},
            415,
            "unsupported_media_type",
        ),
        ("query", {"path": "/azure-haven/api/call-token?x=1"}, 400, "query_not_allowed"),
        ("method_get", {"method": "GET"}, 405, "method_not_allowed"),
        (
            "oversize",
            {"body": b"{" + b" " * GUEST_BODY_MAX + b"}"},
            413,
            "body_too_large",
        ),
        ("bad_json", {"body": b"{not json"}, 400, "invalid_request"),
        (
            "unknown_field",
            {"body": json.dumps({"v": 1, "admission": NOT_A_JWT, "x": 1}).encode()},
            400,
            "unknown_field",
        ),
        (
            "room_field",
            {"body": json.dumps({"v": 1, "admission": NOT_A_JWT, "room_name": "x"}).encode()},
            400,
            "unknown_field",
        ),
        (
            "bad_role",
            {
                "body": json.dumps(
                    {
                        "v": 1,
                        "admission": NOT_A_JWT,
                        "chat": {
                            "v": 1,
                            "turns": [{"role": "system", "text": "a"}],
                            "dropped_turns": 0,
                        },
                    }
                ).encode()
            },
            400,
            "invalid_request",
        ),
        (
            "too_many_dropped",
            {
                "body": json.dumps(
                    {
                        "v": 1,
                        "admission": NOT_A_JWT,
                        "chat": {"v": 1, "turns": [], "dropped_turns": 100_001},
                    }
                ).encode()
            },
            400,
            "invalid_request",
        ),
        ("no_admission", {"body": json.dumps({"v": 1}).encode()}, 403, "admission_required"),
        (
            "wrong_version",
            {"body": json.dumps({"v": 2, "admission": NOT_A_JWT}).encode()},
            400,
            "invalid_request",
        ),
        (
            "bad_page",
            {"body": json.dumps({"v": 1, "admission": NOT_A_JWT, "page": "/x?y=1"}).encode()},
            400,
            "invalid_request",
        ),
    ],
)
async def test_every_refusal_is_its_contract_status_and_code(
    tmp_path: Path, label: str, request_kwargs: dict[str, Any], status: int, code: str
) -> None:
    # Every admission here is NOT_A_JWT (a 400 at the shape check) unless the case refuses earlier.
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock)
    kwargs = dict(request_kwargs)
    if "body" not in kwargs:
        kwargs["body"] = body_of(NOT_A_JWT, [{"role": "guest", "text": HISTORY_TEXT}])
    response = await endpoint.handle(post(**kwargs))
    assert response.status == status, label
    assert error_of(response) == {"error": code}, label
    assert response.headers["Cache-Control"] == "no-store", label
    assert HISTORY_TEXT not in raw(response).decode()
    assert reservation_rows(ledger) == [], label


async def test_the_endpoint_is_off_unless_enabled(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock, enabled=False)
    response = await endpoint.handle(post(body_of(admission_token(clock))))
    assert response.status == 404
    assert reservation_rows(ledger) == []


async def test_a_success_returns_the_contract_and_holds_the_chat_under_a_reference(
    tmp_path: Path,
) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    admission = admission_token(clock)
    endpoint = endpoint_for(ledger, clock)
    response = await endpoint.handle(
        post(body_of(admission, [{"role": "guest", "text": HISTORY_TEXT}]))
    )
    assert response.status == 201
    assert response.headers["Cache-Control"] == "no-store"
    assert set(json.loads(raw(response))) == CONTRACT_KEYS
    assert HISTORY_TEXT not in raw(response).decode()
    # The chat block is bound to the token's ctx reference, the reservation and the room.
    payload = json.loads(raw(response))
    dispatch = room_config(payload["participant_token"]).agents[0]
    job = guest_job_from_metadata(dispatch.metadata)
    assert job is not None and job.context_ref is not None
    assert endpoint.store.bound(job.context_ref, job.reservation_id, payload["room_name"])
    assert endpoint.store.bound(job.context_ref, job.reservation_id, "room-other") is False
    block = endpoint.store.take(job.context_ref, job.reservation_id, payload["room_name"])
    assert block is not None and HISTORY_TEXT in block
    assert block.startswith(CHAT_HEADER) and block.endswith(CHAT_FOOTER)
    assert endpoint.store.take(job.context_ref, job.reservation_id, payload["room_name"]) is None


async def test_a_request_without_chat_carries_no_context_reference(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock)
    response = await endpoint.handle(post(body_of(admission_token(clock))))
    assert response.status == 201
    payload = json.loads(raw(response))
    dispatch = room_config(payload["participant_token"]).agents[0]
    job = guest_job_from_metadata(dispatch.metadata)
    assert job is not None and job.context_ref is None


async def test_preflight_answers_only_the_configured_origin(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock)
    good = await endpoint.handle(post(None, method="OPTIONS"))
    assert good.status == 204 and good.headers["Access-Control-Allow-Origin"] == ORIGIN
    assert "Access-Control-Allow-Credentials" not in good.headers
    bad = await endpoint.handle(post(None, method="OPTIONS", headers={"Origin": OTHER_ORIGIN}))
    assert bad.status == 403 and error_of(bad) == {"error": "origin_refused"}
    assert "Access-Control-Allow-Origin" not in bad.headers


async def test_every_configured_origin_is_allowed_and_no_other(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    settings = make_settings(origins=(ORIGIN, OTHER_ORIGIN))
    endpoint = endpoint_for(ledger, clock, settings=settings)
    response = await endpoint.handle(
        post(body_of(admission_token(clock)), headers={"Origin": OTHER_ORIGIN})
    )
    assert response.status == 201
    assert response.headers["Access-Control-Allow-Origin"] == OTHER_ORIGIN


# --- real client address and rate limits -------------------------------------------------------


def test_a_peer_outside_the_trusted_list_is_refused_and_a_forged_header_is_ignored() -> None:
    resolver = RealIpResolver(("127.0.0.1/32",), "X-Real-IP")
    with pytest.raises(Untrusted):
        resolver.resolve(OUTSIDE_PEER, ["198.51.100.1"])
    assert resolver.resolve(TRUSTED_PEER, []) == "unattributed"  # no header: global bucket only


def test_the_rightmost_header_value_is_the_client_for_a_trusted_peer() -> None:
    resolver = RealIpResolver(("127.0.0.1/32",), "X-Real-IP")
    assert resolver.resolve(TRUSTED_PEER, ["198.51.100.7, 198.51.100.8"]) == "198.51.100.8"
    with pytest.raises(Untrusted):
        resolver.resolve(TRUSTED_PEER, ["not-an-address"])


def test_each_client_has_its_own_bucket_and_the_global_limit_holds() -> None:
    clock = Clock()
    limiter = RateLimiter(clock=clock)
    assert [limiter.allow("198.51.100.1") for _ in range(3)] == [True, True, True]
    assert limiter.allow("198.51.100.1") is False  # 3 a minute per client
    assert limiter.allow("198.51.100.2") is True  # its own bucket
    clock.advance(61)
    assert limiter.allow("198.51.100.1") is True  # the minute window has slid
    for index in range(4, 9):  # the global minute allowance is 6 in all: one used, five more
        assert limiter.allow(f"198.51.100.{index}") is True
    assert limiter.allow("198.51.100.99") is False


async def test_a_client_over_its_limit_is_rate_limited_without_reserving(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock)
    statuses = [
        (await endpoint.handle(post(body_of(admission_token(clock))))).status for _ in range(3)
    ]
    assert 429 not in statuses  # the first three signed requests are within the client's limit
    before = reservation_rows(ledger)
    limited = await endpoint.handle(post(body_of(admission_token(clock))))
    assert limited.status == 429 and error_of(limited) == {"error": "rate_limited"}
    assert limited.headers["Retry-After"] == "60"
    assert reservation_rows(ledger) == before  # the fourth admission was never consumed


async def test_malformed_and_unsigned_requests_never_consume_a_rate_bucket(tmp_path: Path) -> None:
    """Far more refusals than the global (6) and per-client (3) allowances, each refused before
    any bucket is charged: a valid request afterwards is still admitted, not rate limited."""
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock)
    refusals = []
    for _ in range(10):
        refusals.append(await endpoint.handle(post(body_of(JWT_SHAPED))))  # unsigned: 403
        refusals.append(await endpoint.handle(post(body_of(NOT_A_JWT))))  # malformed: 400
    assert [r.status for r in refusals] == [403, 400] * 10
    assert all(error_of(r)["error"] in {"admission_invalid", "invalid_request"} for r in refusals)
    admitted = await endpoint.handle(post(body_of(admission_token(clock))))
    assert admitted.status == 201, error_of(admitted)
    assert len(reservation_rows(ledger)) == 1


# --- settlement and the connected hook ---------------------------------------------------------


async def test_finish_guest_settles_measured_usage(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock)
    response = await endpoint.handle(post(body_of(admission_token(clock, max_call_s=60))))
    reservation_id = reservation_rows(ledger)[0]["id"]
    assert response.status == 201
    ledger.claim(
        reservation_id,
        room=reservation_rows(ledger)[0]["room"],
        agent_name=AGENT_NAME,
        job_id="j",
        now=clock(),
    )
    usage = MeasuredUsage.from_fields(
        {
            "llm_in": "1000",
            "llm_in_audio": "1000",
            "llm_in_text": "0",
            "llm_out": "0",
            "llm_out_audio": "0",
            "llm_out_text": "0",
            "llm_out_reasoning": "0",
        },
        model_sessions=1,
    )
    activate(endpoint)
    try:
        await guest_connected(reservation_id)
        assert reservation_rows(ledger)[0]["state"] == "active"
        await finish_guest(reservation_id, usage)
    finally:
        activate(None)
    row = reservation_rows(ledger)[0]
    assert row["state"] == "settled" and row["settle_basis"] == "measured"
    assert row["actual_cost_micros"] == 3 * 1000 + 20_000


async def test_finish_guest_without_usage_settles_reserved(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock)
    await endpoint.handle(post(body_of(admission_token(clock, max_call_s=60))))
    row = reservation_rows(ledger)[0]
    ledger.claim(row["id"], room=row["room"], agent_name=AGENT_NAME, job_id="j", now=clock())
    activate(endpoint)
    try:
        await finish_guest(row["id"])
    finally:
        activate(None)
    settled = reservation_rows(ledger)[0]
    assert settled["settle_basis"] == "reserved"
    assert settled["actual_cost_micros"] == row["reserved_cost_micros"]


# --- no secret, token, admission or history text in the logs ------------------------------------


async def test_no_secret_or_history_reaches_the_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    admission = admission_token(clock)
    jti = claims_of(admission)["jti"]
    signature = admission.split(".")[2]
    endpoint = endpoint_for(ledger, clock)
    ok = await endpoint.handle(post(body_of(admission, [{"role": "guest", "text": HISTORY_TEXT}])))
    replay = await endpoint.handle(post(body_of(admission)))
    refused = await endpoint.handle(post(body_of(JWT_SHAPED)))
    assert (ok.status, replay.status, refused.status) == (201, 403, 403)
    token = json.loads(raw(ok))["participant_token"]
    logs = caplog.text
    for secret in (admission, signature, jti, ADMISSION_KEY_TEXT, LIVEKIT_SECRET, HISTORY_TEXT):
        assert secret not in logs
    assert token not in logs
    for response in (replay, refused):
        for secret in (admission, signature, jti, ADMISSION_KEY_TEXT, HISTORY_TEXT):
            assert secret not in raw(response).decode()
    assert admission not in raw(ok).decode() and jti not in raw(ok).decode()
