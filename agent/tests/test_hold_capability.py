"""W8c hold capability verifier (S1-6): pure checks under a fake clock, no Frappe and no LiveKit.

Each test mints its own token with PyJWT (the Frappe issuer's shape) and verifies it against a
live binding built here. The key is a ``Secret``, so its value never shows in a repr or an
assertion message.
"""

from __future__ import annotations

import base64
import importlib
import json
from typing import Any

import jwt
import pytest

from receptionist.hold_capability import (
    ACTIONS,
    AUDIENCE,
    CLAIM_KEYS,
    ISSUER,
    JTI_RETENTION_S,
    KID,
    TYP,
    CapabilityRefused as Refused,
    JtiStore,
    LiveBinding,
    MemoryJtiStore,
    is_room_name,
    key_from_bytes,
    normalise_key,
    verify,
)
from receptionist.secrets import Secret

NOW = 1_000_000.0
KEY_TEXT = "k" * 32
KEY = Secret(KEY_TEXT)
TOKEN_JTI = "j" * 22
MISSING = object()
ROOM = "acc-call-0123456789abcdefghjkmnpqrs"  # the call's LiveKit room name (contract pattern)
OTHER_ROOM = "acc-call-" + "tvwxyz" + "0" * 20

LIVE = LiveBinding(
    session_id="SESS-1",
    room=ROOM,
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
        "call_key": ROOM,
        "room": ROOM,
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
    return jwt.encode(claims, key, algorithm="HS256", headers={"typ": TYP, "kid": KID})


def check(
    token: str,
    *,
    now: float = NOW,
    live: LiveBinding = LIVE,
    store: MemoryJtiStore | None = None,
    revoked: frozenset[str] = frozenset(),
    revocation: float | None = None,
    key: Secret = KEY,
) -> Any:
    return verify(
        token,
        key=key,
        now=now,
        live=live,
        jti_store=store if store is not None else MemoryJtiStore(clock=lambda: now),
        revoked_generations=revoked,
        revocation_instant=revocation,
    )


def refused_reason(token: str, **kwargs: Any) -> str:
    with pytest.raises(Refused) as info:
        check(token, **kwargs)
    return info.value.reason


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def with_allowed(allowed: frozenset[str]) -> LiveBinding:
    return LiveBinding(
        session_id=LIVE.session_id,
        room=LIVE.room,
        ticket=LIVE.ticket,
        staff_user=LIVE.staff_user,
        staff_identity=LIVE.staff_identity,
        generation=LIVE.generation,
        epoch=LIVE.epoch,
        allowed_actions=allowed,
    )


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
    assert claims.room == ROOM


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
        ("call_key", OTHER_ROOM),
        ("room", OTHER_ROOM),
        ("ticket", "TKT-2"),
        ("sub", "staff-user-2"),
        ("identity", "staff-user-2"),
        ("claim_gen", "GRANT-2"),
    ],
)
def test_bindings(claim: str, value: str) -> None:
    """I13: a different session, room, call key, ticket, user, identity or grant is refused."""
    assert refused_reason(mint(payload(**{claim: value}))) == "binding_mismatch"


def test_room_and_call_key_must_be_the_room_name_pattern() -> None:
    """The room claim is the LiveKit room name in the contract form. A session name, an external
    reference or a room with a trailing newline is malformed, even when it equals the live
    binding's value."""
    named_like_session = LiveBinding(
        session_id=LIVE.session_id,
        room="SESS-1",
        ticket=LIVE.ticket,
        staff_user=LIVE.staff_user,
        staff_identity=LIVE.staff_identity,
        generation=LIVE.generation,
        epoch=LIVE.epoch,
        allowed_actions=LIVE.allowed_actions,
    )
    token = mint(payload(room="SESS-1", call_key="SESS-1"))
    assert refused_reason(token, live=named_like_session) == "malformed"
    assert refused_reason(mint(payload(room="room-1", call_key="room-1"))) == "malformed"
    assert refused_reason(mint(payload(room=ROOM + "\n", call_key=ROOM + "\n"))) == "malformed"
    assert refused_reason(mint(payload(call_key="SESS-1"))) == "malformed"
    assert is_room_name(ROOM)
    assert not is_room_name(ROOM + "\n")
    # i, l, o and u are outside the Crockford alphabet
    assert not is_room_name("acc-call-" + "i" * 26)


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


def test_issued_at_or_before_revocation_instant_is_refused() -> None:
    """H8: a token whose iat is at or before the call's revocation instant is refused, even when
    its generation is still admitted. A token issued after the instant verifies."""
    token = mint(payload())  # iat == NOW
    assert refused_reason(token, revocation=NOW) == "revoked"
    later_instant = NOW + 1.0
    earlier_instant = NOW - 1.0
    assert refused_reason(token, revocation=later_instant) == "revoked"
    assert check(token, revocation=earlier_instant).action == "hold"
    assert check(token, revocation=None).action == "hold"


def test_revocation_instant_compares_iat_not_now() -> None:
    """The instant is compared with iat: a token minted at the instant or later passes, one minted
    before it is refused, whatever the current time."""
    later = mint(payload(iat=int(NOW) + 2, nbf=int(NOW) + 2, exp=int(NOW) + 62))
    later_instant = NOW + 1.0
    assert check(later, revocation=later_instant).action == "hold"
    assert refused_reason(mint(payload()), revocation=later_instant) == "revoked"


def test_action_state() -> None:
    """I12: an action the current state does not allow, or an unknown action, is refused."""
    assert refused_reason(mint(payload(action="resume"))) == "action_not_allowed"
    assert refused_reason(mint(payload(action="hang_up"))) == "action_not_allowed"
    assert refused_reason(mint(payload(action="bogus"))) == "action_not_allowed"
    both = with_allowed(frozenset({"hold", "resume", "return_to_ai"}))
    assert check(mint(payload(action="return_to_ai")), live=both).action == "return_to_ai"


def test_hang_up_is_an_action_and_verifies_when_allowed() -> None:
    """Hang up is a separate, verified capability (call-state.md, cap.hang_up): in the contract
    enum, and accepted only in the states that allow it."""
    assert "hang_up" in ACTIONS
    assert ACTIONS == ("hold", "resume", "return_to_ai", "hang_up")
    hang_up_state = with_allowed(frozenset({"hang_up"}))
    assert check(mint(payload(action="hang_up")), live=hang_up_state).action == "hang_up"


def test_key_is_normalised_on_both_sides() -> None:
    """The key file may carry surrounding whitespace; the verifier strips it, as the issuer does."""
    padded = Secret(" \r\n" + KEY_TEXT + "\n")
    assert check(mint(payload()), key=padded).action == "hold"
    assert normalise_key(b" \r\nabc\n") == b"abc"


def test_short_key_after_normalising_is_refused() -> None:
    """A key shorter than 32 bytes once its whitespace is stripped is refused as key_unavailable.
    The refusal carries no key text."""
    short = Secret("k" * 31 + "\n")
    assert refused_reason(mint(payload(), key="k" * 31), key=short) == "key_unavailable"


def test_expiry_and_ttl_cap() -> None:
    """I14: expired tokens (past the 5 s leeway) and TTL above 120 s are refused."""
    token = mint(payload())
    assert refused_reason(token, now=NOW + 66) == "expired"
    assert check(token, now=NOW + 65) is not None  # inside the leeway
    early = mint(payload(nbf=int(NOW) + 30, iat=int(NOW) + 30, exp=int(NOW) + 90))
    assert refused_reason(early) == "not_yet_valid"
    too_long = mint(payload(exp=int(NOW) + 121))
    assert refused_reason(too_long) == "ttl_too_long"


def test_header_typ_is_pinned() -> None:
    """A token signed with the same key but with any other typ header is refused as malformed."""
    plain = jwt.encode(
        payload(), KEY_TEXT, algorithm="HS256", headers={"typ": "acc-hold+jwt", "kid": KID}
    )
    assert refused_reason(plain) == "malformed"
    assert check(mint(payload())) is not None  # the contract typ is accepted


def test_wrong_key_and_wrong_audience() -> None:
    assert refused_reason(mint(payload(), key="z" * 32)) == "bad_signature"
    assert refused_reason(mint(payload(aud="someone-else"))) == "wrong_audience"


def test_jti_store_is_shared_per_call() -> None:
    """A store satisfies the JtiStore protocol. A replay is caught only by the store that recorded
    the first use: a second, unshared store accepts the same jti, which is why each call must use
    one shared (or call-pinned) store (S1-4 wiring)."""
    assert isinstance(MemoryJtiStore(clock=lambda: NOW), JtiStore)
    token = mint(payload())
    shared = MemoryJtiStore(clock=lambda: NOW)
    check(token, store=shared)
    assert refused_reason(token, store=shared) == "replayed"
    check(token, store=MemoryJtiStore(clock=lambda: NOW))  # a different store: not caught here


def test_pyjwt_import_resolves() -> None:
    """PyJWT is a transitive dependency (livekit-api), not declared in pyproject.toml. The import
    must resolve and expose the names the verifier uses."""
    module = importlib.import_module("jwt")
    assert module is jwt
    assert callable(module.decode)
    assert callable(module.encode)
    assert issubclass(module.InvalidSignatureError, module.PyJWTError)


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


def test_jti_retention_is_exp_plus_ten_seconds() -> None:
    """hold-capability.md section 4, check 5: a jti is stored until exp + 10 s."""
    assert JTI_RETENTION_S == 10
    clock = {"now": 100.0}
    store = MemoryJtiStore(clock=lambda: clock["now"])
    assert store.consume("a", 110.0) is True
    clock["now"] = 120.0  # exp + 10: still recorded
    assert store.consume("a", 110.0) is False
    clock["now"] = 120.5  # past exp + 10: dropped
    assert store.consume("a", 110.0) is True


def test_key_loader_refuses_short_key_and_keeps_the_bytes() -> None:
    """The worker loader normalises the raw file bytes; a short key is key_unavailable. The loaded
    Secret verifies a token signed with the stripped key, and its repr carries no key text."""
    loaded = key_from_bytes(b" \r\n" + KEY_TEXT.encode("ascii") + b"\n")
    assert check(mint(payload()), key=loaded).action == "hold"
    assert repr(loaded) == "Secret(***)"
    with pytest.raises(Refused) as info:
        key_from_bytes(b"k" * 31 + b"\n")
    assert info.value.reason == "key_unavailable"
    # A non-ASCII byte is kept as is (only ASCII whitespace is stripped): the key does not verify.
    odd = key_from_bytes(b"\xa0" + KEY_TEXT.encode("ascii") + b"\n")
    assert refused_reason(mint(payload()), key=odd) == "bad_signature"
