"""Hold capability contract (W8c, S1-6): every name shared by the Frappe issuer and the worker verifier.

Pure module: no ``frappe`` import, so the worker's parity test can load it by path. The worker keeps the
same values in ``agent/src/receptionist/hold_capability.py``; ``agent/tests/test_hold_capability_parity.py``
fails when they drift, including the key normalisation (:func:`normalise_key`) and the room pattern
(:func:`is_room_name`), which both sides apply to the same inputs. Names follow
``docs/receptionist/contracts/hold-capability.claims.schema.json`` and ``call-state.vectors.json`` (T0-2);
change them here and in the worker in the same commit.

Two rules the names encode:

* ``room`` and ``call_key`` are the call's LiveKit room name (``acc-call-<ulid>``, contract tokens.md section 1),
  carried by the AI Session's ``external_session_ref``. The issuer refuses to mint unless that value matches
  :data:`ROOM_PATTERN`; a session whose reference is not a room name cannot receive a capability.
* ``session`` is the AI Session name; ``call_key`` is never the session name.

Key material: the file is read as bytes and :func:`normalise_key` strips ASCII whitespace from both ends (the
worker does the same), so the two sides sign and verify with identical bytes.
"""

import re

ISSUER = "acc-frappe"
AUDIENCE = "acc-receptionist-call-action"
ALG = "HS256"
TYP = "JWT"  # hold-capability.md section 3: header {"alg": "HS256", "typ": "JWT", "kid": ...}
KID = "hold-1"

# Endpoint actions and the contract events the worker applies for them (call-state.md section 3).
ACTIONS = ("hold", "resume", "return_to_ai", "hang_up")
ACTION_EVENTS = {
    "hold": "cap.hold",
    "resume": "cap.resume",
    "return_to_ai": "cap.return_to_ai",
    "hang_up": "cap.hang_up",
}

# Every claim is required and no other claim is accepted (the schema has additionalProperties false).
CLAIM_KEYS = (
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

TTL_DEFAULT_S = 60
TTL_MAX_S = 120
LEEWAY_S = 5

KEY_FILE_CONF = "ai_call_center_call_action_key_file"
KEY_FILE_ENV = "ACC_CALL_ACTION_KEY_FILE"  # the worker reads the same key file from this environment variable
MIN_KEY_BYTES = 32

# The LiveKit room name without anchors; use fullmatch. Schema form: "^" + ROOM_PATTERN + "$".
ROOM_PATTERN = "acc-call-[0-9a-hjkmnp-tv-z]{26}"
_ROOM_RE = re.compile(ROOM_PATTERN)


def normalise_key(raw: bytes) -> bytes:
    """The key bytes both sides use: ASCII whitespace stripped from both ends. Must equal the worker's
    ``receptionist.hold_capability.normalise_key`` (parity test)."""
    return raw.strip()


def is_room_name(value: object) -> bool:
    """Whether ``value`` is a call's LiveKit room name in the contract form (``acc-call-<ulid>``)."""
    return isinstance(value, str) and _ROOM_RE.fullmatch(value) is not None


SETTINGS_DOCTYPE = "AI Settings"
ENABLED_FIELD = "call_hold_recovery_enabled"  # Check, default 0: the rollback flag

# D-04 AI Settings fields: (fieldname, default, min, max). Int fields in seconds unless the name says
# otherwise. A stored 0 means unset and resolves to the default. Cross-field rules live in ai_settings.py.
D04_FIELDS = (
    ("call_invite_timeout_seconds", 30, 10, 120),
    ("call_initial_hold_max_seconds", 120, 30, 300),
    ("call_staff_hold_soft_seconds", 180, 30, 600),
    ("call_staff_hold_hard_seconds", 300, 60, 900),
    ("call_staff_grace_seconds", 15, 5, 60),
    ("call_guest_grace_seconds", 20, 5, 60),
    ("call_max_escalations", 2, 1, 3),
    ("call_max_minutes", 15, 5, 30),
    ("hold_capability_ttl_seconds", TTL_DEFAULT_S, 15, TTL_MAX_S),
)
D04_DEFAULTS = {name: default for name, default, _low, _high in D04_FIELDS}
