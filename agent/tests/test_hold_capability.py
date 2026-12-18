"""W8c hold capability verifier (S1-6): pure checks under a fake clock, no Frappe and no LiveKit.

Each test mints its own token with PyJWT (the Frappe issuer's shape) and verifies it against a live binding
built here. The key is a ``Secret``, so its value never shows in a repr or an assertion message.
"""

from __future__ import annotations

import base64
import json
from typing import Any

import jwt
import pytest

from receptionist.hold_capability import (
    AUDIENCE,
    CLAIM_KEYS,
    ISSUER,
    KID,
    CapabilityRefused as Refused,
    LiveBinding,
    MemoryJtiStore,
    verify,
)
from receptionist.secrets import Secret

NOW = 1_000_000.0
KEY_TEXT = "k" * 32
KEY = Secret(KEY_TEXT)
TOKEN_JTI = "j" * 22
MISSING = object()

LIVE = LiveBinding(
    session_id="SESS-1",
    room="room-1",
    ticket="TKT-1",
    staff_user="staff-user-1",
    staff_identity="staff-user-1",
    generation="GRANT-1",
    epoch=3,
    allowed_actions=frozenset({"hold"}),
)


def payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": int(NOW),
        "nbf": int(NOW),
        "exp": int(NOW) + 60,
        "jti": TOKEN_JTI,
        "kid": KID,
        "sub": "staff-user-1",
        "ticket": "TKT-1",
        "session": "SESS-1",
        "call_key": "SESS-1",
        "room": "room-1",
        "identity": "staff-user-1",
        "claim_gen": "GRANT-1",
        "action": "hold",
        "epoch": 3,
    }
    for name, value in overrides.items():
        if value is MISSING:
            base.pop(name, None)
        else:
            base[name] = value
    return base


def mint(claims: dict[str, Any], key: str = KEY_TEXT) -> str:
    return jwt.encode(claims, key, algorithm="HS256", headers={"typ": "acc-hold+jwt"})


def check(
    token: str,
    *,
    now: float = NOW,
    live: LiveBinding = LIVE,
    store: MemoryJtiStore | None = None,
    revoked: frozenset[str] = frozenset(),
) -> Any:
    return verify(
        token,
        key=KEY,
        now=now,
        live=live,
        jti_store=store if store is not None else MemoryJtiStore(clock=lambda: now),
        revoked_generations=revoked,
    )


def refused_reason(token: str, **kwargs: Any) -> str:
    with pytest.raises(Refused) as info:
        check(token, **kwargs)
    return info.value.reason


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def test_valid_token_verifies_once() -> None:
    store = MemoryJtiStore(clock=lambda: NOW)
    claims = check(mint(payload()), store=store)
    assert (claims.action, claims.epoch, claims.generation, claims.staff_user) == (
        "hold",
        3,
        "GRANT-1",
        "staff-user-1",
    )
    assert (claims.issued_at, claims.expires_at) == (int(NOW), int(NOW) + 60)


def test_replay() -> None:
    store = MemoryJtiStore(clock=lambda: NOW)
    token = mint(payload())
    check(token, store=store)
    assert refused_reason(token, store=store) == "replayed"


def test_alg_confusion() -> None:
    """I7: ``none``, HS512 and RS256 tokens are refused. Only HS256 verifies."""
    header_none = b64url(json.dumps({"alg": "none", "typ": "JWT"}).encode())
    body = b64url(json.dumps(payload()).encode())
    unsigned = f"{header_none}.{body}."
    assert refused_reason(unsigned) == "bad_signature"

    hs512 = jwt.encode(payload(), KEY_TEXT, algorithm="HS512")
    assert refused_reason(hs512) == "bad_signature"

    header_rs = b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    fake_rs = f"{header_rs}.{body}.{b64url(b'not-a-real-signature')}"
    assert refused_reason(fake_rs) == "bad_signature"


@pytest.mark.parametrize("claim", CLAIM_KEYS)
def test_each_missing_claim(claim: str) -> None:
    """I8: every claim is required on its own."""
    token = mint(payload(**{claim: MISSING}))
    assert refused_reason(token) == "malformed"


@pytest.mark.parametrize(
    ("claim", "value"),
    [
        ("session", "SESS-2"),
        ("call_key", "SESS-2"),
        ("room", "room-2"),
        ("ticket", "TKT-2"),
        ("sub", "staff-user-2"),
        ("identity", "staff-user-2"),
        ("claim_gen", "GRANT-2"),
    ],
)
def test_bindings(claim: str, value: str) -> None:
    """I13: a different session, room, ticket, user, identity or grant is refused."""
    assert refused_reason(mint(payload(**{claim: value}))) == "binding_mismatch"


def test_binding_refused_when_no_identity_is_present() -> None:
    absent = LiveBinding(
        session_id=LIVE.session_id,
        room=LIVE.room,
        ticket=LIVE.ticket,
        staff_user=LIVE.staff_user,
        staff_identity=None,
        generation=LIVE.generation,
        epoch=LIVE.epoch,
        allowed_actions=LIVE.allowed_actions,
    )
    assert refused_reason(mint(payload()), live=absent) == "binding_mismatch"


def test_epoch_stale() -> None:
    """I10: a capability for an earlier epoch is refused, as is an epoch that is not an int."""
    assert refused_reason(mint(payload(epoch=2))) == "epoch_stale"
    assert refused_reason(mint(payload(epoch=True))) == "malformed"


def test_revoked() -> None:
    """I11: a revoked generation is refused even when everything else matches."""
    assert refused_reason(mint(payload()), revoked=frozenset({"GRANT-1"})) == "revoked"


def test_action_state() -> None:
    """I12: an action the current state does not allow, or an unknown action, is refused."""
    assert refused_reason(mint(payload(action="resume"))) == "action_not_allowed"
    assert refused_reason(mint(payload(action="hang_up"))) == "action_not_allowed"
    both = LiveBinding(
        session_id=LIVE.session_id,
        room=LIVE.room,
        ticket=LIVE.ticket,
        staff_user=LIVE.staff_user,
        staff_identity=LIVE.staff_identity,
        generation=LIVE.generation,
        epoch=LIVE.epoch,
        allowed_actions=frozenset({"hold", "resume", "return_to_ai"}),
    )
    assert check(mint(payload(action="return_to_ai")), live=both).action == "return_to_ai"


def test_expiry_and_ttl_cap() -> None:
    """I14: expired tokens (past the 5 s leeway) and TTL above 120 s are refused."""
    token = mint(payload())
    assert refused_reason(token, now=NOW + 66) == "expired"
    assert check(token, now=NOW + 65) is not None  # inside the leeway
    assert refused_reason(mint(payload(nbf=int(NOW) + 30, iat=int(NOW) + 30, exp=int(NOW) + 90))) == (
        "not_yet_valid"
    )
    too_long = mint(payload(exp=int(NOW) + 121))
    assert refused_reason(too_long) == "ttl_too_long"


def test_header_typ_is_pinned() -> None:
    """A token signed with the same key but without the hold typ header is refused as malformed."""
    plain = jwt.encode(payload(), KEY_TEXT, algorithm="HS256", headers={"typ": "JWT"})
    assert refused_reason(plain) == "malformed"


def test_wrong_key_and_wrong_audience() -> None:
    assert refused_reason(mint(payload(), key="z" * 32)) == "bad_signature"
    assert refused_reason(mint(payload(aud="someone-else"))) == "wrong_audience"


def test_repr_hides_token() -> None:
    token = mint(payload())
    claims = check(token, store=MemoryJtiStore(clock=lambda: NOW))
    refusal = Refused("replayed")
    for text in (repr(claims), repr(refusal), repr(KEY), str(KEY), f"{KEY}", repr(LIVE)):
        assert token not in text
        assert KEY_TEXT not in text
    assert "replayed" in repr(refusal)


def test_memory_store_purges() -> None:
    clock = {"now": 100.0}
    store = MemoryJtiStore(clock=lambda: clock["now"])
    assert store.consume("a", 110.0) is True
    assert store.consume("a", 110.0) is False
    clock["now"] = 200.0
    assert store.consume("b", 210.0) is True
    assert len(store) == 1  # "a" is past its leeway and was dropped
