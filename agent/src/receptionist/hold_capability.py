"""Hold capability verifier (W8c, S1-6): pure, no Frappe import, stdlib and PyJWT only.

Frappe issues a one-use HS256 token (``ai_call_center.hold_capability``) for a hold, resume,
return-to-AI or hang-up action. The worker runs :func:`verify` on the call's own loop when the
request arrives (synchronously, before any await, so the ``jti`` reservation is atomic). It does
not hold the supervisor's lock there. The queued step runs :func:`consume` under that lock, in the
same critical section as the transition and the metadata epoch (``supervisor.capability_input``).
Nothing here reads the clock or a store: ``now``, the live call state, the revoked generations, the
call's revocation instant and the ``jti`` store are injected, so the checks are deterministic under
a fake clock. The one file read is :func:`read_call_action_key`, once at worker start.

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
* Two steps, as the supervisor's queue needs them. :func:`verify` checks the token on arrival (401,
  then 403, then 409 ``replayed``) and reserves its ``jti`` as the last check, so a refused
  capability cannot be posted again. It returns the :class:`Claims`, which the supervisor queues
  (``exp`` included). The action table and the epoch are decided after the queue, not on arrival.
  :func:`consume` runs in the supervisor's serial step, rechecks the call's state in the contract
  order (expiry, admission, connection, revocation, epoch, replay) and marks the reserved ``jti``
  consumed only when every check has passed.
* A call that has already ended is answered ``call_ended`` (E02) before any expiry, claim or epoch
  check, at arrival and at consume time.
* The ``jti`` store is part of the call's state. Every consume of one call must use the same store,
  or a store pinned to that call; otherwise a capability could be replayed through a second store.
  The worker uses one :class:`MemoryJtiStore` per call (S1-4c PR D): a restart ends every call,
  and one worker process serves every call, so no store outlives its call and none is shared with
  another call. The S1-3 SQLite ledger is not used for this (it exists only with
  ``GUEST_LEDGER_PATH``).

Refusals raise :class:`CapabilityRefused` with a fixed reason code. The token, the key and the claim
values never appear in an exception, ``repr`` or log line.
"""

from __future__ import annotations

import hmac
import logging
import os
import re
import stat
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Protocol, runtime_checkable

# PyJWT is not a direct dependency of the worker. It arrives transitively through livekit-api
# (agent/uv.lock), which the worker already requires; it is not declared in agent/pyproject.toml.
# Do not add it there without a lock refresh. tests/test_hold_capability.py asserts this import.
import jwt

from receptionist.config import call_action_forbidden_forms, effective_hmac_key
from receptionist.secrets import Secret

logger = logging.getLogger(__name__)

# --- contract constants: must equal ai_call_center/hold_capability_contract.py (parity test) ------

ISSUER: Final = "acc-frappe"
AUDIENCE: Final = "acc-receptionist-call-action"
ALG: Final = "HS256"
TYP: Final = "JWT"
KID: Final = "hold-1"
# The worker's environment variable that names the key file (the Frappe side reads the same file
# from its site config key, hold_capability_contract.KEY_FILE_CONF).
KEY_FILE_ENV: Final = "ACC_CALL_ACTION_KEY_FILE"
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

    :func:`read_call_action_key` reads the file as bytes and passes them here. The normalised
    bytes are carried in a ``Secret`` through latin-1, a lossless byte-to-character map, so no text
    decoding touches the key.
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
    """One-use ledger for capability ``jti`` values, in two steps (hold-capability.md section 4).

    :meth:`reserve` runs on arrival, as the last check of :func:`verify`: it records a new ``jti``
    and returns ``False`` for one already recorded, in any state. A capability refused later (at
    consume time, or by the action table) therefore cannot be posted again within its 60 s: the
    second arrival is ``replayed``.

    :meth:`mark_consumed` runs in :func:`consume`, after every consume-time check has passed. It
    returns ``True`` once, for a ``jti`` that was reserved and not yet consumed, and ``False``
    otherwise.

    Both must be atomic. Sharing rule: every arrival and consume of one call records into the same
    store (or a store pinned to that call and used by no other call), so a capability cannot be
    replayed through a second instance. Entries are kept until ``exp`` plus :data:`JTI_RETENTION_S`
    and may be dropped after that; :func:`verify` refuses a token past ``exp`` plus the leeway as
    expired before it reaches the store, so no replay window opens.

    The worker uses one :class:`MemoryJtiStore` per call (S1-4c PR D; hold-capability.md section 7).
    A store that is not shared between the arrivals and consumes of a call lets a replay through."""

    def reserve(self, jti: str, exp: float) -> bool:
        """Record ``jti`` as used by one capability. ``False`` if it was recorded before."""
        ...

    def mark_consumed(self, jti: str) -> bool:
        """Mark a reserved ``jti`` as consumed. ``False`` if it is unknown or was already
        consumed."""
        ...


class MemoryJtiStore:
    """An in-memory one-use store. The worker creates one per call; a restart ends every call, so
    nothing outlives the process that recorded it.

    Entries are dropped once they are older than ``exp`` plus :data:`JTI_RETENTION_S`."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        # jti -> (exp, consumed)
        self._seen: dict[str, tuple[float, bool]] = {}
        self._lock = threading.Lock()

    def reserve(self, jti: str, exp: float) -> bool:
        with self._lock:
            self._purge()
            if jti in self._seen:
                return False
            self._seen[jti] = (exp, False)
            return True

    def mark_consumed(self, jti: str) -> bool:
        with self._lock:
            self._purge()
            entry = self._seen.get(jti)
            if entry is None or entry[1]:
                return False
            self._seen[jti] = (entry[0], True)
            return True

    def _purge(self) -> None:
        now = self._clock()
        for jti in [j for j, (exp, _consumed) in self._seen.items() if exp + JTI_RETENTION_S < now]:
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
    if not token.isascii():  # a lone surrogate or any non-ASCII text is no compact JWT
        raise _refuse("malformed")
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


def _window(payload: dict[str, Any], now: float) -> tuple[int, int]:
    """The time checks of arrival (401): not yet valid, expired by more than the leeway, TTL."""
    iat = int(payload["iat"])
    nbf = int(payload["nbf"])
    exp = int(payload["exp"])
    if iat > now + LEEWAY_S or nbf > now + LEEWAY_S:
        raise _refuse("not_yet_valid")
    if now > exp + LEEWAY_S:
        raise _refuse("expired")
    if exp - iat <= 0 or exp - iat > TTL_MAX_S:
        raise _refuse("ttl_too_long")
    return iat, exp


def _action(payload: dict[str, Any]) -> str:
    action = str(payload["action"])
    # A name outside the contract enum is a malformed token, not a table decision.
    if action not in ACTIONS:
        raise _refuse("malformed")
    return action


def verified_room(token: str, key: Secret, *, now: float | None = None) -> str:
    """The room a correctly signed capability names, for routing before the call is known.

    Checks only what the signature and the claim shape decide (401): the key, the algorithm, the
    audience and issuer, the claim set, ``kid`` and the action enum. Without ``now`` nothing else is
    checked, so an ended call still answers its own refusal (E02). With ``now`` the time checks of
    :func:`verify` run as well, for a token that names no registered call. The room is taken from
    the verified claims only, never from anything else in the request."""
    if not isinstance(token, str) or not token:
        raise _refuse("malformed")
    payload = _decode(token, _key_bytes(key))
    _check_types(payload)
    if payload["kid"] != KID:
        raise _refuse("malformed")
    _action(payload)
    if now is not None:
        _window(payload, now)
    return str(payload["room"])


@dataclass(frozen=True)
class CapabilityAdmission:
    """The admission a capability must match, as the call reports it right now: the AI session,
    the ticket, the admitted staff user and the identity currently in the room (None if absent),
    and the grant (``claim_gen``). The worker fills the room and the epoch from the call itself."""

    session_id: str
    ticket: str
    staff_user: str
    staff_identity: str | None
    generation: str


def read_call_action_key(path: str, *, forbidden: Iterable[bytes]) -> Secret:
    """Read the capability key file once: its bytes, normalised as the issuer normalises them.

    Raises :class:`CapabilityRefused` (``key_unavailable``) when the file cannot be read, when it is
    readable by group or other (its mode must have no group or other bits: hold-capability.md
    section 3 says 600), when the key is shorter than :data:`MIN_KEY_BYTES`, or when it is the same
    HMAC key as any ``forbidden`` form (compared by effective key, so zero padding and a key longer
    than the block, hashed first, are the same key). The comparison is constant time. The message
    never carries the path or the key."""
    try:
        with open(path, "rb") as handle:
            if os.fstat(handle.fileno()).st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                raise _refuse("key_unavailable")
            raw = handle.read()
    except OSError:
        raise _refuse("key_unavailable") from None
    key = key_from_bytes(raw)
    effective = effective_hmac_key(_key_bytes(key))
    for other in forbidden:
        # the admission and LiveKit forms are used as they are; only the capability is normalised
        if hmac.compare_digest(effective, effective_hmac_key(other)):
            raise _refuse("key_unavailable")
    return key


def load_call_action_key(env: Mapping[str, str]) -> Secret | None:
    """The worker's capability key at start, from ``ACC_CALL_ACTION_KEY_FILE``. ``None`` (and one
    log line naming the variable and the reason only) when it is missing or unusable. A missing key
    never stops the worker: the route then answers 503 and the call runs without staff actions."""
    path = env.get(KEY_FILE_ENV, "").strip()
    if not path:
        logger.error("%s is not set: the call-action route answers unavailable", KEY_FILE_ENV)
        return None
    try:
        return read_call_action_key(path, forbidden=call_action_forbidden_forms(env))
    except CapabilityRefused as refusal:
        logger.error(
            "%s is not usable (%s): the call-action route answers unavailable",
            KEY_FILE_ENV,
            refusal.reason,
        )
        return None


def verify(
    token: str,
    *,
    key: Secret,
    now: float,
    live: LiveBinding,
    revoked_generations: frozenset[str],
    revocation_instant: float | None,
    call_ended: bool,
    jti_store: JtiStore,
) -> Claims:
    """Arrival check of one capability. Raises :class:`CapabilityRefused` on failure.

    Reserves the ``jti`` in ``jti_store`` as its last check, so a refused capability cannot be
    posted again; the supervisor queues the returned claims and calls :func:`consume` in its serial
    step (hold-capability.md section 4). Checks in order, first failure wins: the call has ended
    (``call_ended``, E02) before any time, claim or binding check; then the 401 checks (token,
    types, time, TTL); then the 403 checks (binding, revocation); then the replay check
    (``replayed``, 409). The action table and the epoch are not checked here: they are decided at
    consume time (``action_not_allowed`` C01, ``epoch_stale`` G01).

    ``revocation_instant`` is the call's current revocation instant (hold-capability.md section 5),
    or ``None`` when the call has never been revoked. A token with ``iat`` at or before it is
    refused as ``revoked``. The supervisor supplies it from its call state.

    The worker calls this on the call's loop at arrival, without the supervisor's lock: the checks
    read state that a transition changes only synchronously, so no await separates them from the
    ``jti`` reservation. The binding is checked again, under the lock, in :func:`consume`."""
    if not isinstance(token, str) or not token:
        raise _refuse("malformed")
    payload = _decode(token, _key_bytes(key))
    _check_types(payload)

    if payload["kid"] != KID:
        raise _refuse("malformed")
    if call_ended:
        raise _refuse("call_ended")
    iat, exp = _window(payload, now)
    action = _action(payload)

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

    # The jti is reserved last, after every 401 and 403 check, so a capability refused here or later
    # never takes a second use. A second arrival of the same token is refused as replayed (409).
    jti = str(payload["jti"])
    if not jti_store.reserve(jti, float(exp)):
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
        epoch=int(payload["epoch"]),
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
    # The jti was reserved by verify(); this marks that one use consumed. Unknown or already
    # consumed: replayed.
    if not jti_store.mark_consumed(claims.jti):
        raise _refuse("replayed")
    return claims
