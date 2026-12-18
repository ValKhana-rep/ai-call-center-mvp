"""Hold capability contract (W8c, S1-6): every name shared by the Frappe issuer and the worker verifier.

Pure module: no ``frappe`` import, so the worker's parity test can load it by path. The worker keeps the
same values in ``agent/src/receptionist/hold_capability.py``; ``agent/tests/test_hold_capability_parity.py``
fails when they drift. Names follow ``docs/receptionist/contracts/hold-capability.claims.schema.json`` and
``call-state.vectors.json`` (T0-2); change them here and in the worker in the same commit.
"""

ISSUER = "acc-frappe"
AUDIENCE = "acc-receptionist-call-action"
ALG = "HS256"
TYP = "acc-hold+jwt"
KID = "hold-1"

# Endpoint actions and the contract events the worker applies for them (call-state.md section 3).
ACTIONS = ("hold", "resume", "return_to_ai")
ACTION_EVENTS = {"hold": "cap.hold", "resume": "cap.resume", "return_to_ai": "cap.return_to_ai"}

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

KEY_FILE_CONF = "ai_call_center_hold_signing_key_file"
MIN_KEY_BYTES = 32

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
