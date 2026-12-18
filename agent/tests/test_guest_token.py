"""S1-3: the guest call-token endpoint (PACKET W3 and 2.2).

Hermetic: mocked aiohttp requests (no socket), a SQLite ledger in ``tmp_path``, an injected clock,
and every token decoded with ``livekit.api.TokenVerifier``.
"""

from __future__ import annotations

import json
import logging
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
    GUEST_BODY_MAX,
    ROLE_ATTR,
    ROOM_PREFIX,
)
from receptionist.guest_ledger import RESERVED
from receptionist.ids import is_ulid
from receptionist.guest_token import RateLimiter, RealIpResolver, Untrusted
from receptionist.handoff import LiveKitTokenMinter
from receptionist.secrets import Secret
from tests.guest_support import (
    HISTORY_TEXT,
    LIVEKIT_KEY,
    LIVEKIT_SECRET,
    ORIGIN,
    OTHER_ORIGIN,
    OUTSIDE_PEER,
    TRUSTED_PEER,
    Clock,
    admit,
    body_of,
    endpoint_for,
    ledger_at,
    make_settings,
    post,
    real_minter,
    reservation_rows,
)

REFUSED = b'{"result":"refused"}'
STAFF_ROOM = "room-synthetic-0001"


def verifier() -> api.TokenVerifier:
    return api.TokenVerifier(LIVEKIT_KEY, LIVEKIT_SECRET)


async def mint_one(
    tmp_path: Path, clock: Clock, name: str = "one.txt"
) -> tuple[Any, dict[str, str]]:
    ledger = ledger_at(tmp_path, clock)
    secret = admit(ledger, tmp_path, name=name)
    endpoint = endpoint_for(ledger, clock)
    response = await endpoint.handle(post(body_of(secret)))
    assert response.status == 200, response.body
    return response, json.loads(response.body)


# --- the token: claims shape and the staff token -----------------------------------------------


async def test_token_claims_shape(tmp_path: Path) -> None:
    clock = Clock()
    _, payload = await mint_one(tmp_path, clock)
    assert set(payload) == {"url", "token"}
    claims = verifier().verify(payload["token"])
    video = claims.video
    assert video is not None
    assert video.room_join is True and video.room.startswith(ROOM_PREFIX)
    assert video.can_publish is True and video.can_publish_sources == ["microphone"]
    assert video.can_subscribe is True and video.can_publish_data is True
    assert video.can_update_own_metadata is False
    assert not video.hidden
    assert not (video.room_admin or video.room_create or video.room_list or video.room_record)
    assert claims.identity.startswith("guest-") and is_ulid(claims.identity[len("guest-") :])
    assert claims.name == "Guest"
    assert claims.attributes == ROLE_ATTR
    raw = jwt.decode(payload["token"], options={"verify_signature": False})
    assert raw["exp"] - raw["nbf"] <= 120

    room_config = claims.room_config
    assert room_config is not None
    assert room_config.max_participants == 2
    assert room_config.departure_timeout == 660  # finalize_window_ms + 60 s (tokens.md section 4)
    assert len(room_config.agents) == 1
    dispatch = room_config.agents[0]
    assert dispatch.agent_name == AGENT_NAME
    assert dispatch.restart_policy == JRP_NEVER
    assert json.loads(dispatch.metadata) == {
        "v": 1,
        "reservation_id": video.room[len(ROOM_PREFIX) :],
    }


async def test_each_call_gets_its_own_room_and_identity(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock, settings=make_settings(max_concurrent=2))
    first = verifier().verify(
        json.loads(
            (await endpoint.handle(post(body_of(admit(ledger, tmp_path, name="a.txt"))))).body
        )["token"]
    )
    second = verifier().verify(
        json.loads(
            (
                await endpoint.handle(
                    post(body_of(admit(ledger, tmp_path, run="r2", name="b.txt")))
                )
            ).body
        )["token"]
    )
    assert first.video.room != second.video.room
    assert first.identity != second.identity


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
    secret = admit(ledger, tmp_path, name="order.txt")
    seen: dict[str, Any] = {}
    real = real_minter()

    class CheckingMinter:
        def mint_guest(self, **kwargs: Any) -> Secret:
            rows = reservation_rows(ledger)  # a second connection: only committed rows are visible
            seen["states"] = [row["state"] for row in rows]
            seen["reservation"] = kwargs["reservation_id"]
            return real.mint_guest(**kwargs)

    endpoint = endpoint_for(ledger, clock, minter=CheckingMinter())
    response = await endpoint.handle(post(body_of(secret)))
    assert response.status == 200
    assert seen["states"] == [RESERVED]
    assert seen["reservation"] == reservation_rows(ledger)[0]["id"]


async def test_a_failed_mint_releases_the_reservation_and_refuses(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    secret = admit(ledger, tmp_path, name="fail.txt")

    class BrokenMinter:
        def mint_guest(self, **_: Any) -> Secret:
            raise RuntimeError("synthetic mint failure")

    endpoint = endpoint_for(ledger, clock, minter=BrokenMinter())
    response = await endpoint.handle(post(body_of(secret)))
    assert response.status == 403 and response.body == REFUSED
    assert [row["state"] for row in reservation_rows(ledger)] == ["RELEASED"]


# --- admission in the endpoint ------------------------------------------------------------------


async def test_a_second_use_of_one_admission_is_refused(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    secret = admit(ledger, tmp_path, name="twice.txt")
    endpoint = endpoint_for(ledger, clock)
    assert (await endpoint.handle(post(body_of(secret)))).status == 200
    second = await endpoint.handle(post(body_of(secret)))
    assert second.status == 403 and second.body == REFUSED


async def test_an_expired_admission_is_refused(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    secret = admit(ledger, tmp_path, name="stale.txt")
    clock.advance(3601)
    endpoint = endpoint_for(ledger, clock)
    response = await endpoint.handle(post(body_of(secret)))
    assert response.status == 403 and response.body == REFUSED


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


async def test_a_client_over_its_limit_is_refused_without_reserving(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock)
    for _ in range(3):
        assert (await endpoint.handle(post(body_of("bogus-admission")))).status == 403
    limited = await endpoint.handle(post(body_of(admit(ledger, tmp_path, name="rl.txt"))))
    assert limited.status == 403 and limited.body == REFUSED
    assert reservation_rows(ledger) == []  # the admission was never consumed


# --- request hygiene ---------------------------------------------------------------------------


def _valid_body(admission: str = "MARKER-admission") -> bytes:
    return body_of(admission, [{"role": "guest", "text": HISTORY_TEXT}])


@pytest.mark.parametrize(
    ("label", "request_kwargs"),
    [
        ("origin", {"headers": {"Origin": OTHER_ORIGIN}}),
        ("content_type", {"headers": {"Content-Type": "text/plain"}}),
        ("query", {"path": "/azure-haven/api/call-token?x=1"}),
        ("method_get", {"method": "GET"}),
        ("oversize", {"body": b"{" + b" " * GUEST_BODY_MAX + b"}"}),
        ("bad_json", {"body": b"{not json"}),
        ("extra_key", {"body": json.dumps({"admission": "x", "history": [], "x": 1}).encode()}),
        (
            "bad_role",
            {
                "body": json.dumps(
                    {"admission": "x", "history": [{"role": "system", "text": "a"}]}
                ).encode()
            },
        ),
        ("no_admission", {"body": json.dumps({"history": []}).encode()}),
    ],
)
async def test_every_refusal_has_the_same_constant_body(
    tmp_path: Path, label: str, request_kwargs: dict[str, Any]
) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock)
    kwargs = dict(request_kwargs)
    if "body" not in kwargs:
        kwargs["body"] = _valid_body()
    response = await endpoint.handle(post(**kwargs))
    assert response.status == 403, label
    assert response.body == REFUSED, label
    assert response.headers["Cache-Control"] == "no-store", label
    assert HISTORY_TEXT not in response.body.decode()


async def test_the_endpoint_is_off_unless_enabled(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock, enabled=False)
    response = await endpoint.handle(post(_valid_body()))
    assert response.status == 404
    assert reservation_rows(ledger) == []


async def test_a_success_returns_only_url_and_token_and_no_history(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    secret = admit(ledger, tmp_path, name="ok.txt")
    endpoint = endpoint_for(ledger, clock)
    response = await endpoint.handle(
        post(body_of(secret, [{"role": "guest", "text": HISTORY_TEXT}]))
    )
    assert response.status == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert set(json.loads(response.body)) == {"url", "token"}
    assert HISTORY_TEXT not in response.body.decode()
    # The chat block is held server-side under the reservation, for one take.
    reservation_id = reservation_rows(ledger)[0]["id"]
    block = endpoint.store.take(reservation_id)
    assert block is not None and HISTORY_TEXT in block
    assert block.startswith(CHAT_HEADER) and block.endswith(CHAT_FOOTER)
    assert endpoint.store.take(reservation_id) is None


async def test_preflight_answers_only_the_configured_origin(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock)
    good = await endpoint.handle(post(None, method="OPTIONS"))
    assert good.status == 204 and good.headers["Access-Control-Allow-Origin"] == ORIGIN
    bad = await endpoint.handle(post(None, method="OPTIONS", headers={"Origin": OTHER_ORIGIN}))
    assert bad.status == 403 and bad.body == REFUSED


# --- no secret, token, admission or history text in the logs ------------------------------------


async def test_no_secret_or_history_reaches_the_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    secret = admit(ledger, tmp_path, name="log.txt")
    endpoint = endpoint_for(ledger, clock)
    ok = await endpoint.handle(post(body_of(secret, [{"role": "guest", "text": HISTORY_TEXT}])))
    refused = await endpoint.handle(post(body_of("MARKER-wrong-admission")))
    token = json.loads(ok.body)["token"]
    captured = caplog.text
    assert secret not in captured and token not in captured
    assert LIVEKIT_SECRET not in captured and HISTORY_TEXT not in captured
    assert "MARKER-wrong-admission" not in captured
    assert refused.status == 403
