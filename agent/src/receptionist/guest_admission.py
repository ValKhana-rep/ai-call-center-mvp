"""Campaign admission: the HS256 JWT of campaign-admission.claims.schema.json (S1-3a).

The verification is standard library only (orchestrator ruling 2026-12-18: no PyJWT, no new
dependency). Only the exact header ``{"alg":"HS256","typ":"JWT"}`` is accepted, the signature is
compared in constant time, and the payload is parsed only after the signature has passed.

The module never logs, and never puts in an exception message, the token, a segment, a claim value
or the key. ``str(AdmissionInvalid)`` is a fixed reason code.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from receptionist.guest_contract import (
    ADMISSION_AUDIENCE,
    ADMISSION_HEADER,
    ADMISSION_ISSUER,
    ADMISSION_KEY_MIN_BYTES,
    ADMISSION_KINDS,
    ADMISSION_LEEWAY_S,
    ADMISSION_MAX,
    ADMISSION_MAX_CALL_S_MAX,
    ADMISSION_MAX_CALL_S_MIN,
    ADMISSION_MAX_LIFETIME_S,
    ADMISSION_MIN,
    ADMISSION_PATTERN,
    ADMISSION_ROUND_MAX,
    ADMISSION_SCENARIOS,
    KIND_CANARY,
    SCENARIO_CANARY,
)

_CLAIM_NAMES: Final = frozenset(
    {
        "iss",
        "aud",
        "iat",
        "nbf",
        "exp",
        "jti",
        "run",
        "round",
        "scenario",
        "kind",
        "max_call_s",
    }
)
_SEGMENT: Final = re.compile(r"[A-Za-z0-9_-]+")
_TOKEN: Final = re.compile(ADMISSION_PATTERN)
_JTI: Final = re.compile(r"[A-Za-z0-9_-]{22,64}")
_RUN: Final = re.compile(r"acc-ah-protocol-r[1-4]-[0-9]{8}")
_SIGNATURE_BYTES: Final = 32


class AdmissionInvalid(Exception):
    """Refused admission. ``str(exc)`` is a fixed reason code (log vocabulary), never a value."""


@dataclass(frozen=True, repr=False)
class AdmissionClaims:
    jti: str
    run: str
    round: int
    scenario: str
    kind: str
    max_call_s: int
    iat: int
    nbf: int
    exp: int

    def __repr__(self) -> str:
        return (
            f"AdmissionClaims(kind={self.kind!r}, round={self.round}, "
            f"scenario={self.scenario!r}, max_call_s={self.max_call_s})"
        )


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    """Strict base64url without padding: canonical trailing bits only, so every byte string has
    exactly one encoding. Any failure is the reason ``encoding``."""
    if _SEGMENT.fullmatch(segment) is None or len(segment) % 4 == 1:
        raise AdmissionInvalid("encoding")
    padded = segment + "=" * (-len(segment) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded)
    except binascii.Error:
        raise AdmissionInvalid("encoding") from None
    if _b64url_encode(raw) != segment:
        raise AdmissionInvalid("encoding")
    return raw


def _reject_constant(_: str) -> Any:
    raise ValueError("non-finite number")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _json_object(raw: bytes) -> dict[str, Any]:
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except ValueError, RecursionError:
        raise AdmissionInvalid("json") from None
    if not isinstance(value, dict):
        raise AdmissionInvalid("json")
    return value


def _int(value: object) -> bool:
    return type(value) is int


def admission_key_bytes(value: str, *, minimum: int = ADMISSION_KEY_MIN_BYTES) -> bytes:
    """The decoded HMAC key from its base64url text (no padding), at least 32 bytes by default.
    The Node harness does the same with ``Buffer.from(text, "base64url")``."""
    if not isinstance(value, str) or _SEGMENT.fullmatch(value) is None:
        raise ValueError("admission key")
    try:
        raw = _b64url_decode(value)
    except AdmissionInvalid:
        raise ValueError("admission key") from None
    if len(raw) < minimum:
        raise ValueError("admission key")
    return raw


def verify_admission(token: str, key: bytes, *, now: float, campaign: str) -> AdmissionClaims:
    """Verify one campaign admission. Raises :class:`AdmissionInvalid` with a reason code."""
    if (
        not isinstance(token, str)
        or not ADMISSION_MIN <= len(token) <= ADMISSION_MAX
        or _TOKEN.fullmatch(token) is None
    ):
        raise AdmissionInvalid("shape")
    head, payload, signature_text = token.split(".")

    if _json_object(_b64url_decode(head)) != ADMISSION_HEADER:
        raise AdmissionInvalid("header")

    signature = _b64url_decode(signature_text)
    if len(signature) != _SIGNATURE_BYTES:
        raise AdmissionInvalid("signature")
    expected = hmac.new(key, f"{head}.{payload}".encode("ascii"), hashlib.sha256).digest()
    if not hmac.compare_digest(expected, signature):
        raise AdmissionInvalid("signature")

    claims = _json_object(_b64url_decode(payload))
    if set(claims) != _CLAIM_NAMES:
        raise AdmissionInvalid("claims")
    if claims["iss"] != ADMISSION_ISSUER:
        raise AdmissionInvalid("issuer")
    if not isinstance(claims["aud"], str) or claims["aud"] != ADMISSION_AUDIENCE:
        raise AdmissionInvalid("audience")

    iat, nbf, exp = claims["iat"], claims["nbf"], claims["exp"]
    if not (_int(iat) and _int(nbf) and _int(exp)):
        raise AdmissionInvalid("claims")
    if not iat <= exp <= iat + ADMISSION_MAX_LIFETIME_S:
        raise AdmissionInvalid("lifetime")
    if now >= exp + ADMISSION_LEEWAY_S:
        raise AdmissionInvalid("expired")
    if nbf > now + ADMISSION_LEEWAY_S or iat > now + ADMISSION_LEEWAY_S:
        raise AdmissionInvalid("not_yet_valid")

    jti, run = claims["jti"], claims["run"]
    if not isinstance(jti, str) or _JTI.fullmatch(jti) is None:
        raise AdmissionInvalid("jti")
    if (
        not isinstance(run, str)
        or _RUN.fullmatch(run) is None
        or not run.startswith(campaign + "-r")
    ):
        raise AdmissionInvalid("run")

    rnd, scenario, kind, max_call_s = (
        claims["round"],
        claims["scenario"],
        claims["kind"],
        claims["max_call_s"],
    )
    if not (
        _int(rnd)
        and 0 <= rnd <= ADMISSION_ROUND_MAX
        and isinstance(scenario, str)
        and scenario in ADMISSION_SCENARIOS
        and isinstance(kind, str)
        and kind in ADMISSION_KINDS
        and _int(max_call_s)
        and ADMISSION_MAX_CALL_S_MIN <= max_call_s <= ADMISSION_MAX_CALL_S_MAX
    ):
        raise AdmissionInvalid("claims")
    # schema: round 0 is the canary (preflight) dispatch, and only it
    is_canary = kind == KIND_CANARY
    if (rnd == 0) != is_canary or (scenario == SCENARIO_CANARY and not is_canary):
        raise AdmissionInvalid("kind")

    return AdmissionClaims(
        jti=jti,
        run=run,
        round=rnd,
        scenario=scenario,
        kind=kind,
        max_call_s=max_call_s,
        iat=iat,
        nbf=nbf,
        exp=exp,
    )


def sign_admission(claims: Mapping[str, object], key: bytes) -> str:
    """Sign a claims object (insertion order, compact JSON: byte-identical to JSON.stringify). It
    does not validate the claims; the CLI validates before it writes a token."""
    head = _b64url_encode(json.dumps(ADMISSION_HEADER, separators=(",", ":")).encode("utf-8"))
    body = _b64url_encode(json.dumps(dict(claims), separators=(",", ":")).encode("utf-8"))
    mac = hmac.new(key, f"{head}.{body}".encode("ascii"), hashlib.sha256).digest()
    return f"{head}.{body}.{_b64url_encode(mac)}"
