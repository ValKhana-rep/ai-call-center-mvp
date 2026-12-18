"""Campaign admission verification (S1-3a): the stdlib HS256 JWT of the claims schema.

Every token is built at runtime from synthetic claims and a synthetic key. The reference vectors
V1 and V2 were cross-checked with Node ``crypto.createHmac``; only their MAC values are written
here, never a joined token string.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import string
from typing import Any

import pytest

from receptionist import guest_admission
from receptionist.guest_admission import (
    AdmissionInvalid,
    admission_key_bytes,
    sign_admission,
    verify_admission,
)
from tests.guest_support import (
    ADMISSION_KEY_RAW,
    ADMISSION_KEY_TEXT,
    CAMPAIGN,
    DROP,
    Clock,
    admission_token,
)

NOW = 1_800_000_000
REASONS = frozenset(
    {
        "shape",
        "encoding",
        "json",
        "header",
        "signature",
        "claims",
        "issuer",
        "audience",
        "lifetime",
        "expired",
        "not_yet_valid",
        "jti",
        "run",
        "kind",
    }
)
RUN = "acc-ah-protocol-r1-20261218"
V1_CLAIMS: dict[str, Any] = {
    "iss": "acc-harness",
    "aud": "acc-call-admission",
    "iat": NOW,
    "nbf": NOW,
    "exp": NOW + 300,
    "jti": "AAAAAAAAAAAAAAAAAAAAAA",
    "run": RUN,
    "round": 1,
    "scenario": "AH-01",
    "kind": "protocol",
    "max_call_s": 360,
}
V2_CLAIMS: dict[str, Any] = {
    **V1_CLAIMS,
    "jti": "BBBBBBBBBBBBBBBBBBBBBB",
    "kind": "rerun",
    "max_call_s": 600,
}
V1_MAC = "88ffa9fcd98536c476e05e42f17b4ef379bc432712c2c34766283590b6c59ce7"
V2_MAC = "54a48525014ca3f45f58e4f65aba0acab0ad1d3b63a1a75ee3b2e8a90fc72740"
CLOCK = Clock(float(NOW))


def _seg(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unseg(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def _forge(header: bytes, payload: bytes, key: bytes = ADMISSION_KEY_RAW) -> str:
    """A token whose signature is valid for these exact bytes (so only the checks after the
    signature can refuse it)."""
    head, body = _seg(header), _seg(payload)
    mac = hmac.new(key, f"{head}.{body}".encode("ascii"), hashlib.sha256).digest()
    return f"{head}.{body}.{_seg(mac)}"


def _claims_bytes(claims: dict[str, Any]) -> bytes:
    return json.dumps(claims, separators=(",", ":")).encode("utf-8")


def _with_signature(token: str, signature: bytes) -> str:
    head, body, _ = token.split(".")
    return f"{head}.{body}.{_seg(signature)}"


def _refusal(token: str, *, now: float = NOW, campaign: str = CAMPAIGN) -> str:
    with pytest.raises(AdmissionInvalid) as exc:
        verify_admission(token, ADMISSION_KEY_RAW, now=now, campaign=campaign)
    return str(exc.value)


def test_vectors_sign_to_the_reference_mac_and_verify() -> None:
    for claims, mac in ((V1_CLAIMS, V1_MAC), (V2_CLAIMS, V2_MAC)):
        token = sign_admission(claims, ADMISSION_KEY_RAW)
        assert _unseg(token.split(".")[2]).hex() == mac
        verified = verify_admission(token, ADMISSION_KEY_RAW, now=NOW, campaign=CAMPAIGN)
        assert verified.jti == claims["jti"]
        assert verified.kind == claims["kind"]
        assert verified.max_call_s == claims["max_call_s"]


def test_the_key_text_decodes_to_the_raw_key() -> None:
    assert admission_key_bytes(ADMISSION_KEY_TEXT) == ADMISSION_KEY_RAW


@pytest.mark.parametrize(
    "header",
    [
        pytest.param(b'{"alg":"none","typ":"JWT"}', id="none"),
        pytest.param(b'{"alg":"HS384","typ":"JWT"}', id="hs384"),
        pytest.param(b'{"alg":"HS512","typ":"JWT"}', id="hs512"),
        pytest.param(b'{"alg":"RS256","typ":"JWT"}', id="rs256"),
        pytest.param(b'{"alg":"ES256","typ":"JWT"}', id="es256"),
        pytest.param(b'{"alg":"hs256","typ":"JWT"}', id="lowercase-alg"),
        pytest.param(b'{"alg":"HS256","typ":"jwt"}', id="lowercase-typ"),
        pytest.param(b'{"alg":"HS256"}', id="missing-typ"),
        pytest.param(b'{"alg":"HS256","typ":"JWT","kid":"k1"}', id="extra-kid"),
        pytest.param(b'{"alg":"HS256","alg":"HS256","typ":"JWT"}', id="duplicate-alg"),
        pytest.param(b'["HS256"]', id="array"),
    ],
)
def test_the_header_must_be_exactly_hs256_jwt(header: bytes) -> None:
    token = _forge(header, _claims_bytes(V1_CLAIMS))
    with pytest.raises(AdmissionInvalid):
        verify_admission(token, ADMISSION_KEY_RAW, now=NOW, campaign=CAMPAIGN)


def test_an_unsigned_none_token_is_refused_by_shape() -> None:
    head = _seg(b'{"alg":"none","typ":"JWT"}')
    body = _seg(_claims_bytes(V1_CLAIMS))
    assert _refusal(f"{head}.{body}.") == "shape"


def test_signature_must_match_in_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    token = sign_admission(V1_CLAIMS, ADMISSION_KEY_RAW)
    signature = bytearray(_unseg(token.split(".")[2]))
    flipped = bytearray(signature)
    flipped[0] ^= 0x01
    alphabet = string.ascii_uppercase + string.ascii_lowercase + string.digits + "-_"
    last = token.split(".")[2][-1]
    noncanonical = token.split(".")[2][:-1] + alphabet[alphabet.index(last) ^ 1]

    assert _refusal(_with_signature(token, bytes(flipped))) == "signature"
    assert _refusal(_with_signature(token, bytes(signature)[:31])) == "signature"
    assert _refusal(_with_signature(token, bytes(signature) + b"\x00")) == "signature"
    assert _refusal(token[:-43] + noncanonical) == "encoding"
    wrong_key = sign_admission(V1_CLAIMS, b"x" * 32)
    assert _refusal(wrong_key) == "signature"

    real_compare = hmac.compare_digest
    compares: list[int] = []

    def spy_compare(left: Any, right: Any) -> bool:
        compares.append(1)
        return real_compare(left, right)

    monkeypatch.setattr(hmac, "compare_digest", spy_compare)  # the module guest_admission uses
    verify_admission(token, ADMISSION_KEY_RAW, now=NOW, campaign=CAMPAIGN)
    assert len(compares) == 1

    real_json = guest_admission._json_object
    decoded: list[int] = []

    def spy_json(raw: bytes) -> dict[str, Any]:
        decoded.append(1)
        return real_json(raw)

    monkeypatch.setattr(guest_admission, "_json_object", spy_json)
    with pytest.raises(AdmissionInvalid):
        verify_admission(
            _with_signature(token, bytes(flipped)), ADMISSION_KEY_RAW, now=NOW, campaign=CAMPAIGN
        )
    assert len(decoded) == 1  # the header only: the payload waits for a valid signature


@pytest.mark.parametrize("name", sorted(V1_CLAIMS))
def test_every_required_claim_is_required(name: str) -> None:
    overrides: dict[str, Any] = {name: DROP}
    token = admission_token(CLOCK, **overrides)
    assert _refusal(token) == "claims"


def test_no_extra_claim_is_allowed() -> None:
    assert _refusal(admission_token(CLOCK, sub="someone")) == "claims"


def test_issuer_and_audience_are_exact() -> None:
    assert _refusal(admission_token(CLOCK, iss="other")) == "issuer"
    assert _refusal(admission_token(CLOCK, aud="other")) == "audience"
    assert _refusal(admission_token(CLOCK, aud=["acc-call-admission"])) == "audience"


def test_times_use_five_seconds_of_leeway() -> None:
    token = admission_token(CLOCK)  # iat = nbf = NOW, exp = NOW + 300
    verify_admission(token, ADMISSION_KEY_RAW, now=NOW + 304, campaign=CAMPAIGN)
    assert _refusal(token, now=NOW + 305) == "expired"

    early = admission_token(CLOCK, nbf=NOW + 5)
    verify_admission(early, ADMISSION_KEY_RAW, now=NOW, campaign=CAMPAIGN)
    assert _refusal(admission_token(CLOCK, nbf=NOW + 6)) == "not_yet_valid"
    assert _refusal(admission_token(CLOCK, iat=NOW + 6, nbf=NOW)) == "not_yet_valid"

    assert _refusal(admission_token(CLOCK, exp=NOW + 301)) == "lifetime"
    assert _refusal(admission_token(CLOCK, exp=NOW - 1)) == "lifetime"


@pytest.mark.parametrize(
    "override",
    [
        pytest.param({"iat": True}, id="iat-bool"),
        pytest.param({"nbf": True}, id="nbf-bool"),
        pytest.param({"exp": True}, id="exp-bool"),
        pytest.param({"iat": float(NOW)}, id="iat-float"),
        pytest.param({"exp": str(NOW + 300)}, id="exp-string"),
    ],
)
def test_time_claims_must_be_integers(override: dict[str, Any]) -> None:
    assert _refusal(admission_token(CLOCK, **override)) == "claims"


@pytest.mark.parametrize(
    ("override", "reason"),
    [
        pytest.param({"jti": "A" * 21}, "jti", id="jti-short"),
        pytest.param({"jti": "A" * 65}, "jti", id="jti-long"),
        pytest.param({"jti": "A" * 22 + "."}, "jti", id="jti-dot"),
        pytest.param({"jti": "A" * 21 + "="}, "jti", id="jti-padding"),
        pytest.param({"jti": "A" * 22 + "\n"}, "jti", id="jti-newline"),
        pytest.param({"run": "acc-ah-protocol-r5-20261218"}, "run", id="run-r5"),
        pytest.param({"run": "acc-ah-protocol-r0-20261218"}, "run", id="run-r0"),
        pytest.param({"run": "acc-ah-protocol-r1-2026121"}, "run", id="run-short-date"),
        pytest.param({"round": -1}, "claims", id="round-negative"),
        pytest.param({"round": 5}, "claims", id="round-five"),
        pytest.param({"round": True}, "claims", id="round-bool"),
        pytest.param({"scenario": "AH-09"}, "claims", id="scenario-unknown"),
        pytest.param({"kind": "other"}, "claims", id="kind-unknown"),
        pytest.param({"max_call_s": 59}, "claims", id="max-call-low"),
        pytest.param({"max_call_s": 601}, "claims", id="max-call-high"),
        pytest.param({"max_call_s": True}, "claims", id="max-call-bool"),
        pytest.param({"max_call_s": 360.0}, "claims", id="max-call-float"),
        pytest.param({"round": 0}, "kind", id="round-zero-protocol"),
        pytest.param({"kind": "canary", "round": 1}, "kind", id="canary-round-one"),
        pytest.param({"scenario": "canary"}, "kind", id="canary-scenario-protocol"),
    ],
)
def test_claim_value_rules(override: dict[str, Any], reason: str) -> None:
    assert _refusal(admission_token(CLOCK, **override)) == reason


def test_a_canary_round_zero_is_valid() -> None:
    token = admission_token(CLOCK, round=0, kind="canary", scenario="canary", max_call_s=60)
    claims = verify_admission(token, ADMISSION_KEY_RAW, now=NOW, campaign=CAMPAIGN)
    assert (claims.round, claims.kind, claims.scenario) == (0, "canary", "canary")


def test_the_run_must_belong_to_the_campaign() -> None:
    token = admission_token(CLOCK)
    assert _refusal(token, campaign="other") == "run"


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b"\xff\xfe", id="not-utf8"),
        pytest.param(b'{"iss":NaN}', id="nan"),
        pytest.param(b"[1]", id="list"),
        pytest.param(b'{"iss":"a","iss":"b"}', id="duplicate-key"),
    ],
)
def test_malformed_payloads_are_json_invalid(payload: bytes) -> None:
    token = _forge(b'{"alg":"HS256","typ":"JWT"}', payload)
    assert _refusal(token) == "json"


def test_deeply_nested_json_is_refused_not_raised() -> None:
    # a token cannot be longer than 2048 characters, so this is checked on the parser directly
    with pytest.raises(AdmissionInvalid, match="json"):
        guest_admission._json_object(b"[" * 100_000 + b"]" * 100_000)


@pytest.mark.parametrize(
    "token",
    [
        pytest.param("aaaa.bbbb", id="two-segments"),
        pytest.param("a.b.c.d", id="four-segments"),
        pytest.param("A" * 2049, id="over-length"),
    ],
)
def test_malformed_tokens_are_invalid_not_errors(token: str) -> None:
    assert _refusal(token) == "shape"


def test_messages_carry_reason_codes_only() -> None:
    cases = [
        admission_token(CLOCK, kind="other"),
        admission_token(CLOCK, jti="A" * 3),
        admission_token(CLOCK, exp=NOW - 1),
        admission_token(CLOCK, iss="acc-other-issuer-value"),
    ]
    for token in cases:
        reason = _refusal(token)
        assert reason in REASONS
        assert ADMISSION_KEY_TEXT not in reason
        assert "acc-" not in reason


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("", id="empty"),
        pytest.param(base64.urlsafe_b64encode(b"x" * 31).rstrip(b"=").decode(), id="31-bytes"),
        pytest.param(ADMISSION_KEY_TEXT + "=", id="padded"),
        pytest.param(ADMISSION_KEY_TEXT[:-1] + "+", id="plus"),
        pytest.param(ADMISSION_KEY_TEXT[:-1] + "/", id="slash"),
    ],
)
def test_admission_key_bytes_refuses_bad_keys(text: str) -> None:
    with pytest.raises(ValueError, match="admission key"):
        admission_key_bytes(text)


@pytest.mark.parametrize(
    "blob",
    [
        pytest.param(b"\x00", id="one-zero-byte"),
        pytest.param(bytes(range(16)), id="ramp-16"),
        pytest.param(b"\xff" * 63, id="ones-63"),
        pytest.param(b"\x80\x81\x82\x83" * 8, id="high-bytes-32"),
        pytest.param(b"{}", id="json-object-text"),
        pytest.param(b"A" * 43 + b"=", id="padded-segment"),
    ],
)
def test_malformed_payloads_still_verify_as_claims_or_refuse_cleanly(blob: bytes) -> None:
    token = _forge(b'{"alg":"HS256","typ":"JWT"}', blob)
    assert _refusal(token) in REASONS
