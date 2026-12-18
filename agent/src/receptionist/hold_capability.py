"""Hold capability verifier (W8c, S1-6): pure, no Frappe import, stdlib and PyJWT only.

Frappe issues a one-use HS256 token (``ai_call_center.hold_capability``) for a hold, resume,
return-to-AI or hang-up action. The worker calls :func:`verify` inside the per-call lock, then
applies
the transition and writes the metadata epoch in the same critical section (call-state.md, S1-4).
Nothing here reads the clock, the environment or a store: ``now``, the live call state, the revoked
generations, the call's revocation instant and the ``jti`` store are injected, so the checks are
deterministic under a fake clock.

Contract facts this module enforces (``docs/receptionist/contracts/hold-capability.md``,
``tokens.md``):

* ``room`` and ``call_key`` are both the LiveKit room name of the call, ``acc-call-<ulid>``, and
  must match :data:`ROOM_PATTERN` exactly (``fullmatch``, so a trailing newline is not
  accepted). The verifier binds them to ``LiveBinding.room``, the room the worker is serving:
  never to the AI Session's ``external_session_ref`` or to the session name.
* The key is loaded by :func:`key_from_bytes` from the raw key file bytes, normalised by
  :func:`normalise_key` (ASCII whitespace stripped from both ends, exactly as the Frappe issuer does
  when it reads the key file), so a key file with a trailing newline verifies on both sides. A key
  shorter than 32 bytes after normalising is refused.
* A token whose ``iat`` is at or before the call's revocation instant is refused as ``revoked``
  (hold-capability.md section 5, check 4).
* Two steps, as the supervisor's queue needs them. :func:`verify` checks the token on arrival and
  returns its :class:`Claims` without consuming the ``jti``. The supervisor queues those claims
  (``exp`` included) and calls :func:`consume` in its serial step, which rechecks the call's state
  in the contract order (expiry, admission, connection, revocation, epoch, replay) and marks the
  ``jti`` consumed only then.
* A call that has already ended is answered ``call_ended`` (E02) before any expiry, claim or epoch
  check, at arrival and at consume time.
* The ``jti`` store is part of the call's state. Every consume of one call must use the same store,
  or a store pinned to that call; otherwise a capability could be replayed through a second store.
  The worker side (S1-4) owns that wiring and backs :class:`JtiStore` with the S1-3 SQLite
  ledger. :class:`MemoryJtiStore` is for tests and single-process use.

Refusals raise :class:`CapabilityRefused` with a fixed reason code. The token, the key and the claim
values never appear in an exception, ``repr`` or log line.
"""

from __future__ import annotations

import hmac
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, Protocol, runtime_checkable

# PyJWT is not a direct dependency of the worker. It arrives transitively through livekit-api
# (agent/uv.lock), which the worker already requires; it is not declared in agent/pyproject.toml.
# Do not add it there without a lock refresh. tests/test_hold_capability.py asserts this import.
import jwt

from receptionist.secrets import Secret

# --- contract constants: must equal ai_call_center/hold_capability_contract.py (parity test) ------

ISSUER: Final = "acc-frappe"
AUDIENCE: Final = "acc-receptionist-call-action"
ALG: Final = "HS256"
TYP: Final = "JWT"
KID: Final = "hold-1"
ACTIONS: Final = ("hold", "resume", "return_to_ai", "hang_up")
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
MIN_KEY_BYTES: Final = 32
# A jti stays recorded until exp + 10 s (hold-capability.md section 4, check 5).
JTI_RETENTION_S: Final = 10
# The room name without anchors; use fullmatch. Schema form: "^" + ROOM_PATTERN + "$".
ROOM_PATTERN: Final = "acc-call-[0-9a-hjkmnp-tv-z]{26}"
_ROOM_RE: Final = re.compile(ROOM_PATTERN)

# --- verifier-only --------------------------------------------------------------------------------

REASONS: Final = (
    "malformed",
    "bad_signature",
    "key_unavailable",
    "wrong_audience",
    "expired",
    "not_yet_valid",
    "ttl_too_long",
    "action_not_allowed",
    "binding_mismatch",
    "revoked",
    "epoch_stale",
    "replayed",
    "call_ended",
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


def normalise_key(raw: bytes) -> bytes:
    """The key bytes both sides use: ASCII whitespace stripped from both ends.

    ``bytes.strip`` removes only ASCII whitespace (space, tab, LF, CR, VT, FF) and never decodes the
    input. Must equal the app's ``hold_capability_contract.normalise_key`` (parity test)."""
    return raw.strip()


def key_from_bytes(raw: bytes) -> Secret:
    """The worker key loader: the key file's raw bytes, normalised as the issuer normalises them.

    The S1-4 loader reads the file as bytes and passes them here. The normalised bytes are carried
    in a ``Secret`` through latin-1, a lossless byte-to-character map, so no text decoding touches
    the key.
    A key shorter than :data:`MIN_KEY_BYTES` after normalising is refused as ``key_unavailable``."""
    material = normalise_key(raw)
    if len(material) < MIN_KEY_BYTES:
        raise _refuse("key_unavailable")
    return Secret(material.decode("latin-1"))


def is_room_name(value: object) -> bool:
    """Whether ``value`` is a call LiveKit room name in the contract form (``acc-call-<ulid>``)."""
    return isinstance(value, str) and _ROOM_RE.fullmatch(value) is not None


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
    """The live call state the token must match. Built by the worker from its current state.

    ``room`` is the LiveKit room the worker serves (``acc-call-<ulid>``); the token's ``room`` and
    ``call_key`` must both equal it."""

    session_id: str
    room: str
    ticket: str
    staff_user: str
    staff_identity: str | None  # currently present admitted staff identity, None if absent
    generation: str  # admitted grant id
    epoch: int
    # hold: transferred; resume: staff_hold; return_to_ai and hang_up: both
    allowed_actions: frozenset[str]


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


@runtime_checkable
class JtiStore(Protocol):
    """One-use ledger for capability ``jti`` values.

    ``consume`` must be atomic and must return ``False`` for a ``jti`` already recorded.

    Sharing rule: every consume of one call records into the same store (or a store pinned to that
    call and used by no other call), so a capability cannot be replayed through a second instance.
    Entries are kept until ``exp`` plus :data:`JTI_RETENTION_S` and may be dropped after that;
    :func:`consume` refuses a token past ``exp`` plus the leeway as expired before it reaches the
    store, so no replay window opens.

    The worker backs this with the S1-3 SQLite ledger (S1-4 wires it). A store that is not shared
    between the consumes of a call lets :func:`consume` accept a replay."""

    def consume(self, jti: str, exp: float) -> bool:
        """Atomically mark ``jti`` as used. ``False`` if it was seen before."""
        ...


class MemoryJtiStore:
    """Per-process one-use store for tests and single-process use.

    Entries are dropped once they are older than ``exp`` plus :data:`JTI_RETENTION_S`."""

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
        for jti in [j for j, exp in self._seen.items() if exp + JTI_RETENTION_S < now]:
            del self._seen[jti]

    def __len__(self) -> int:
        with self._lock:
            return len(self._seen)


def _refuse(reason: str) -> CapabilityRefused:
    return CapabilityRefused(reason)


def _key_bytes(key: Secret) -> bytes:
    try:
        raw = key.reveal().encode("latin-1")  # the inverse of key_from_bytes
    except UnicodeEncodeError:
        raise _refuse("key_unavailable") from None
    material = normalise_key(raw)
    if len(material) < MIN_KEY_BYTES:
        raise _refuse("key_unavailable")
    return material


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
    # The signature is verified above, so the header is trusted; only the pinned typ is checked.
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
    if not is_room_name(payload["room"]) or not is_room_name(payload["call_key"]):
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
    revoked_generations: frozenset[str],
    revocation_instant: float | None,
    call_ended: bool,
) -> Claims:
    """Arrival check of one capability. Raises :class:`CapabilityRefused` on failure.

    Does not consume the ``jti``: the supervisor queues the returned claims and calls
    :func:`consume` in its serial step (hold-capability.md section 4). Checks in order, first
    failure wins: the call has ended (``call_ended``, E02) before any time, claim or epoch check.

    ``revocation_instant`` is the call's current revocation instant (hold-capability.md section 5),
    or ``None`` when the call has never been revoked. A token with ``iat`` at or before it is
    refused as ``revoked``. The worker supplies it from its call state; S1-4 wires it.

    Call inside the same per-call lock that applies the transition and writes the metadata epoch."""
    if not isinstance(token, str) or not token:
        raise _refuse("malformed")
    payload = _decode(token, _key_bytes(key))
    _check_types(payload)

    if payload["kid"] != KID:
        raise _refuse("malformed")
    if call_ended:
        raise _refuse("call_ended")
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
        (str(payload["call_key"]), live.room),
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
    if revocation_instant is not None and iat <= revocation_instant:
        raise _refuse("revoked")

    epoch = int(payload["epoch"])
    if epoch != live.epoch:
        raise _refuse("epoch_stale")

    return Claims(
        jti=str(payload["jti"]),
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


def consume(
    claims: Claims,
    *,
    now: float,
    live: LiveBinding,
    revoked_generations: frozenset[str],
    revocation_instant: float | None,
    call_ended: bool,
    jti_store: JtiStore,
) -> Claims:
    """Consume-time recheck of a queued capability, then mark its ``jti`` consumed.

    Runs in the supervisor's serial step, against the call's current state, in this order (the
    first failure wins; hold-capability.md section 4, consume-time recheck):

    - the call has ended: ``call_ended`` (E02), before everything else;
    - expiry: ``now`` is past ``exp`` plus the leeway: ``expired`` (G12);
    - admission and connection: the queued generation and identity are the current admission and
      the admitted staff participant is connected (``binding_mismatch``, G09);
    - revocation: the generation was revoked, or ``iat`` is at or before the call's revocation
      instant (``revoked``, G09);
    - epoch: the queued epoch is the live epoch (``epoch_stale``, G01);
    - replay: the ``jti`` is consumed here, in the same step (``replayed``).

    The action table (``action_not_allowed``, ``hold_window_exhausted``) is decided by the
    supervisor after this returns."""
    if call_ended:
        raise _refuse("call_ended")
    if now > claims.expires_at + LEEWAY_S:
        raise _refuse("expired")
    if not (
        _same(claims.session_id, live.session_id)
        and _same(claims.room, live.room)
        and _same(claims.ticket, live.ticket)
        and _same(claims.staff_user, live.staff_user)
        and _same(claims.generation, live.generation)
        and _same(claims.identity, live.staff_identity)
    ):
        raise _refuse("binding_mismatch")
    if claims.generation in revoked_generations:
        raise _refuse("revoked")
    if revocation_instant is not None and claims.issued_at <= revocation_instant:
        raise _refuse("revoked")
    if claims.epoch != live.epoch:
        raise _refuse("epoch_stale")
    if not jti_store.consume(claims.jti, float(claims.expires_at)):
        raise _refuse("replayed")
    return claims
