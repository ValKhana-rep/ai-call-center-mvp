"""Hold capability verifier (W8c, S1-6): pure, no Frappe import, stdlib and PyJWT only.

Frappe issues a one-use HS256 token (``ai_call_center.hold_capability``) for a hold, resume or return-to-AI
action. The worker calls :func:`verify` inside the per-call lock, then applies the transition and writes
the metadata epoch in the same critical section (call-state.md, S1-4). Nothing here reads the clock,
the environment or a store: ``now``, the live call state, the revoked generations and the ``jti`` store
are injected, so the checks are deterministic under a fake clock.

Refusals raise :class:`CapabilityRefused` with a fixed reason code. The token, the key and the claim values
never appear in an exception, ``repr`` or log line.
"""

from __future__ import annotations

import hmac
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, Protocol

import jwt

from receptionist.secrets import Secret

# --- contract constants: must equal ai_call_center/hold_capability_contract.py (parity test) -----------

ISSUER: Final = "acc-frappe"
AUDIENCE: Final = "acc-receptionist-call-action"
ALG: Final = "HS256"
TYP: Final = "acc-hold+jwt"
KID: Final = "hold-1"
ACTIONS: Final = ("hold", "resume", "return_to_ai")
CLAIM_KEYS: Final = (
    "iss",
    "aud",
    "iat",
    "nbf",
    "exp",
    "jti",
    "kid",
    "sub",
    "ticket",
    "session",
    "call_key",
    "room",
    "identity",
    "claim_gen",
    "action",
    "epoch",
)
TTL_DEFAULT_S: Final = 60
TTL_MAX_S: Final = 120
LEEWAY_S: Final = 5

# --- verifier-only -------------------------------------------------------------------------------------

REASONS: Final = (
    "malformed",
    "bad_signature",
    "wrong_audience",
    "expired",
    "not_yet_valid",
    "ttl_too_long",
    "action_not_allowed",
    "binding_mismatch",
    "revoked",
    "epoch_stale",
    "replayed",
)

_STRING_CLAIMS: Final = (
    "jti",
    "kid",
    "sub",
    "ticket",
    "session",
    "call_key",
    "room",
    "identity",
    "claim_gen",
    "action",
)
_INT_CLAIMS: Final = ("iat", "nbf", "exp", "epoch")


class CapabilityRefused(Exception):
    """A capability was refused. ``reason`` is one of :data:`REASONS`; nothing else is carried."""

    def __init__(self, reason: str) -> None:
        if reason not in REASONS:
            raise ValueError("unknown refusal reason")
        super().__init__(reason)
        self.reason = reason

    def __repr__(self) -> str:
        return f"CapabilityRefused({self.reason!r})"


@dataclass(frozen=True)
class LiveBinding:
    """The live call state the token must match. Built by the worker from its current state."""

    session_id: str
    room: str
    ticket: str
    staff_user: str
    staff_identity: str | None  # currently present admitted staff identity, None if absent
    generation: str  # admitted grant id
    epoch: int
    allowed_actions: frozenset[str]  # hold: transferred; resume: staff_hold; return_to_ai: both


@dataclass(frozen=True)
class Claims:
    """The verified claims the worker acts on. Never holds the token."""

    jti: str
    action: str
    session_id: str
    room: str
    ticket: str
    staff_user: str
    identity: str
    generation: str
    epoch: int
    issued_at: int
    expires_at: int

    def __repr__(self) -> str:
        return (
            f"Claims(action={self.action!r}, epoch={self.epoch}, "
            f"generation={self.generation!r}, expires_at={self.expires_at})"
        )


class JtiStore(Protocol):
    def consume(self, jti: str, exp: float) -> bool:
        """Atomically mark ``jti`` as used. ``False`` if it was seen before."""
        ...


class MemoryJtiStore:
    """Per-process one-use store. Entries are dropped once the token is past its leeway window: after
    that :func:`verify` refuses it as expired before it reaches the store."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def consume(self, jti: str, exp: float) -> bool:
        with self._lock:
            self._purge()
            if jti in self._seen:
                return False
            self._seen[jti] = exp
            return True

    def _purge(self) -> None:
        now = self._clock()
        for jti in [j for j, exp in self._seen.items() if exp + LEEWAY_S < now]:
            del self._seen[jti]

    def __len__(self) -> int:
        with self._lock:
            return len(self._seen)


def _refuse(reason: str) -> CapabilityRefused:
    return CapabilityRefused(reason)


def _decode(token: str, key: bytes) -> dict[str, Any]:
    try:
        payload = jwt.decode(
            token,
            key,
            algorithms=[ALG],
            audience=AUDIENCE,
            issuer=ISSUER,
            options={
                "require": list(CLAIM_KEYS),
                "verify_exp": False,
                "verify_iat": False,
                "verify_nbf": False,
            },
        )
    except jwt.InvalidAudienceError:
        raise _refuse("wrong_audience") from None
    except jwt.InvalidAlgorithmError:
        raise _refuse("bad_signature") from None
    except jwt.InvalidSignatureError:
        raise _refuse("bad_signature") from None
    except jwt.InvalidTokenError:  # missing claim, wrong issuer, undecodable
        raise _refuse("malformed") from None
    if not isinstance(payload, dict):
        raise _refuse("malformed")
    # The signature is verified above, so the header is trusted here; only the pinned typ is checked.
    if jwt.get_unverified_header(token).get("typ") != TYP:
        raise _refuse("malformed")
    return payload


def _check_types(payload: dict[str, Any]) -> None:
    for key in _INT_CLAIMS:
        value = payload.get(key)
        if type(value) is not int:  # bool is an int subclass: refused by the exact type check
            raise _refuse("malformed")
    for key in _STRING_CLAIMS:
        value = payload.get(key)
        if not isinstance(value, str) or not value:
            raise _refuse("malformed")


def _same(a: str, b: str | None) -> bool:
    if b is None:
        return False
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def verify(
    token: str,
    *,
    key: Secret,
    now: float,
    live: LiveBinding,
    jti_store: JtiStore,
    revoked_generations: frozenset[str],
) -> Claims:
    """Verify one capability and consume its ``jti``. Raises :class:`CapabilityRefused` on any failure.

    Call inside the same per-call lock that applies the transition and writes the metadata epoch."""
    if not isinstance(token, str) or not token:
        raise _refuse("malformed")
    payload = _decode(token, key.reveal().encode("utf-8"))
    _check_types(payload)

    if payload["kid"] != KID:
        raise _refuse("malformed")
    iat = int(payload["iat"])
    nbf = int(payload["nbf"])
    exp = int(payload["exp"])
    if iat > now + LEEWAY_S or nbf > now + LEEWAY_S:
        raise _refuse("not_yet_valid")
    if now > exp + LEEWAY_S:
        raise _refuse("expired")
    if exp - iat <= 0 or exp - iat > TTL_MAX_S:
        raise _refuse("ttl_too_long")

    action = str(payload["action"])
    if action not in ACTIONS or action not in live.allowed_actions:
        raise _refuse("action_not_allowed")

    if payload["aud"] != AUDIENCE:  # already enforced by PyJWT; kept explicit for the reader
        raise _refuse("wrong_audience")
    bindings = (
        (str(payload["session"]), live.session_id),
        (str(payload["call_key"]), live.session_id),
        (str(payload["room"]), live.room),
        (str(payload["ticket"]), live.ticket),
        (str(payload["sub"]), live.staff_user),
        (str(payload["identity"]), live.staff_identity),
        (str(payload["claim_gen"]), live.generation),
    )
    for claimed, expected in bindings:
        if not _same(claimed, expected):
            raise _refuse("binding_mismatch")

    generation = str(payload["claim_gen"])
    if generation in revoked_generations:
        raise _refuse("revoked")

    epoch = int(payload["epoch"])
    if epoch != live.epoch:
        raise _refuse("epoch_stale")

    jti = str(payload["jti"])
    if not jti_store.consume(jti, float(exp)):
        raise _refuse("replayed")

    return Claims(
        jti=jti,
        action=action,
        session_id=live.session_id,
        room=live.room,
        ticket=live.ticket,
        staff_user=live.staff_user,
        identity=str(payload["identity"]),
        generation=generation,
        epoch=epoch,
        issued_at=iat,
        expires_at=exp,
    )
