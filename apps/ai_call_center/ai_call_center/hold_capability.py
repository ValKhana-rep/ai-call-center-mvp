"""Hold capability issuer (W8c, S1-6): the Frappe side of the one-use hold / resume / return-to-AI token.

The token is an HS256 JWT signed with the key file named by ``KEY_FILE_CONF`` and verified by the worker
(``receptionist.hold_capability.verify``). Nothing is stored here: one-use is enforced by the worker's
``jti`` store, and revocation and epoch checks use the live call state. The names live in
``hold_capability_contract``; this module only reads settings, loads the key and signs.
"""

from __future__ import annotations

import secrets
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import frappe
import jwt
from frappe.utils import cint

from ai_call_center.boundary import InternalError
from ai_call_center.hold_capability_contract import (
    ALG,
    AUDIENCE,
    D04_DEFAULTS,
    ENABLED_FIELD,
    ISSUER,
    KEY_FILE_CONF,
    KID,
    MIN_KEY_BYTES,
    SETTINGS_DOCTYPE,
    TYP,
    normalise_key,
)


def _setting(field: str) -> int:
    """A stored Int setting; unset or 0 falls back to the contract default (``get_single_value`` ignores
    schema defaults, so the fallback is explicit here, as in ``confirmations.ttl_minutes``)."""
    value = cint(frappe.db.get_single_value(SETTINGS_DOCTYPE, field, cache=False))
    return value if value > 0 else D04_DEFAULTS[field]


def hold_recovery_enabled() -> bool:
    """The rollback flag ``call_hold_recovery_enabled`` (default off)."""
    return cint(frappe.db.get_single_value(SETTINGS_DOCTYPE, ENABLED_FIELD, cache=False)) == 1


def ttl_seconds() -> int:
    return _setting("hold_capability_ttl_seconds")


def d04_settings() -> dict[str, int]:
    """The D-04 timers in milliseconds, named as the worker contract (call-state.md section 2).

    The worker reads this at call start (S1-4 exposes it; this module does not publish it). ``enabled``
    is 1 or 0. Unset fields resolve to their defaults."""
    return {
        "invite_renotify_ms": _setting("call_invite_timeout_seconds") * 1000,
        "initial_hold_max_ms": _setting("call_initial_hold_max_seconds") * 1000,
        "staff_hold_soft_ms": _setting("call_staff_hold_soft_seconds") * 1000,
        "staff_hold_hard_max_ms": _setting("call_staff_hold_hard_seconds") * 1000,
        "staff_grace_ms": _setting("call_staff_grace_seconds") * 1000,
        "guest_grace_ms": _setting("call_guest_grace_seconds") * 1000,
        "max_call_ms": _setting("call_max_minutes") * 60_000,
        "max_escalations": _setting("call_max_escalations"),
        "enabled": 1 if hold_recovery_enabled() else 0,
    }


def signing_key() -> bytes:
    """The HS256 key from the file named in site config, normalised exactly as the worker normalises it
    (``normalise_key``: surrounding ASCII whitespace stripped). Missing or shorter than 32 bytes after that
    fails closed.

    Neither the path nor the key is ever put in an exception or a log."""
    path = frappe.conf.get(KEY_FILE_CONF)
    try:
        key = normalise_key(Path(path).read_bytes()) if path else b""
    except (OSError, TypeError, ValueError):
        key = b""
    if len(key) < MIN_KEY_BYTES:
        raise InternalError("hold_key_unavailable")
    return key


def build_claims(
    *,
    user: str,
    ticket: str,
    session: str,
    call_key: str,
    room: str,
    identity: str,
    claim_gen: str,
    action: str,
    epoch: int,
    now: int,
    ttl: int,
) -> dict[str, Any]:
    """The claim set of one capability (exactly ``CLAIM_KEYS``). ``session`` is the AI Session name;
    ``call_key`` and ``room`` are both the call's LiveKit room name (the caller checks the pattern)."""
    return {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": now,
        "nbf": now,
        "exp": now + ttl,
        "jti": secrets.token_urlsafe(16),
        "kid": KID,
        "sub": user,
        "ticket": ticket,
        "session": session,
        "call_key": call_key,
        "room": room,
        "identity": identity,
        "claim_gen": claim_gen,
        "action": action,
        "epoch": epoch,
    }


def sign(claims: dict[str, Any], key: bytes) -> str:
    """Encode with the pinned algorithm (PyJWT, as ``livekit-api`` and ``frappe.oauth`` do)."""
    return jwt.encode(claims, key, algorithm=ALG, headers={"typ": TYP, "kid": KID})


def expires_at_iso(exp: int) -> str:
    return datetime.fromtimestamp(exp, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def clock() -> int:
    return int(time.time())
