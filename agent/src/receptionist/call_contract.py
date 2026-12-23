"""Contract names for the receptionist call supervisor (contract ``acc-receptionist/1``).

This module is the only place where the state, event, floor, timer, metadata and settings names
of the call supervisor are spelled out in the worker. The authoritative transition table is the
JSON document ``call_state.json`` beside this file (a byte copy of
``docs/receptionist/contracts/call-state.vectors.json``); :mod:`receptionist.call_state` reads its
rows and the names here must match it. ``tests/test_call_state_vectors.py`` pins that parity.

Times are integer milliseconds on the call's own clock (fake in tests, monotonic in production).
"""

from __future__ import annotations

from typing import Final

CONTRACT: Final = "acc-receptionist/1"
METADATA_VERSION: Final = 1

STATES: Final[tuple[str, ...]] = (
    "connecting",
    "ai_active",
    "escalation_requested",
    "initial_hold",
    "staff_admitting",
    "transferred",
    "staff_hold",
    "ai_recovery",
    "returned_to_ai",
    "ended",
)
STATE_CONNECTING: Final = "connecting"
STATE_AI_ACTIVE: Final = "ai_active"
STATE_TRANSFERRED: Final = "transferred"
STATE_ESCALATION_REQUESTED: Final = "escalation_requested"
STATE_INITIAL_HOLD: Final = "initial_hold"
STATE_STAFF_ADMITTING: Final = "staff_admitting"
TERMINAL_STATE: Final = "ended"
PRE_ADMISSION_STATES: Final[frozenset[str]] = frozenset(
    {"escalation_requested", "initial_hold", "staff_admitting"}
)
RECOVERY_STATES: Final[frozenset[str]] = frozenset({"ai_recovery", "returned_to_ai"})

FLOOR_NONE: Final = "none"
FLOOR_AI: Final = "ai"
FLOOR_STAFF: Final = "staff"
FLOORS: Final[tuple[str, ...]] = (FLOOR_NONE, FLOOR_AI, FLOOR_STAFF)

ROLE_GUEST: Final = "guest"
ROLE_STAFF: Final = "staff"

# Event names the supervisor feeds to the state machine. Timer events are "timer.<name>".
EVENT_CALL_CONNECTED: Final = "call.connected"
EVENT_SESSION_FAILED: Final = "session.failed"
EVENT_AI_ESCALATE: Final = "ai.escalate"
EVENT_AI_LINE_DONE: Final = "ai.line_done"
EVENT_STAFF_TOKEN_REQUEST: Final = "staff.token_request"  # noqa: S105
EVENT_STAFF_CLAIMED: Final = "staff.claimed"
EVENT_STAFF_RELEASED: Final = "staff.released"
EVENT_STAFF_DISCONNECTED: Final = "staff.disconnected"
EVENT_STAFF_RECONNECTED: Final = "staff.reconnected"
EVENT_GUEST_DISCONNECTED: Final = "guest.disconnected"
EVENT_GUEST_RECONNECTED: Final = "guest.reconnected"
EVENT_ADMISSION_COMPLETED: Final = "admission.completed"
EVENT_ADMISSION_REFUSED: Final = "admission.refused"
EVENT_FLOOR_VERIFIED: Final = "floor.verified"
EVENT_RECOVERY_READY: Final = "recovery.ready"
EVENT_RECOVERY_FAILED: Final = "recovery.failed"
EVENT_JOB_REQUEST: Final = "job.request"
# S1-4c F1: the worker-side ends. A spend stop (rows T06, C16) and a voice provider error with an
# open AI session (row C15); both are submitted by CallEndTrigger, not by the state machine.
EVENT_SPEND_STOP: Final = "spend.stop"
EVENT_SESSION_LOST: Final = "session.lost"
# The worker lost its room (rows T07, C17): it can no longer hold, limit or record the call.
EVENT_ROOM_LOST: Final = "room.lost"
EVENT_FINALIZATION_DONE: Final = "finalization.done"
EVENT_CAP_PREFIX: Final = "cap."
EVENT_CAP_HOLD: Final = "cap.hold"
EVENT_CAP_RESUME: Final = "cap.resume"
EVENT_CAP_RETURN_TO_AI: Final = "cap.return_to_ai"
EVENT_CAP_HANG_UP: Final = "cap.hang_up"
TIMER_EVENT_PREFIX: Final = "timer."

# Disconnect reasons as the state machine names them (the vector vocabulary). ``transient`` is
# the supervisor's own name for the three reasons that may reconnect; the guard accepts both.
REASON_CLIENT_INITIATED: Final = "client_initiated"
REASON_DUPLICATE_IDENTITY: Final = "duplicate_identity"
REASON_TRANSIENT: Final = "transient"
REASON_REMOVED: Final = "removed"
TRANSIENT_REASONS: Final[frozenset[str]] = frozenset(
    {REASON_TRANSIENT, "connection_timeout", "signal_close", "unknown"}
)

# LiveKit ``DisconnectReason`` enum names -> the vocabulary above. Anything not listed is
# ``removed`` (the worker or an operator removed the participant).
DISCONNECT_REASONS: Final[dict[str, str]] = {
    "CLIENT_INITIATED": REASON_CLIENT_INITIATED,
    "DUPLICATE_IDENTITY": REASON_DUPLICATE_IDENTITY,
    "CONNECTION_TIMEOUT": REASON_TRANSIENT,
    "SIGNAL_CLOSE": REASON_TRANSIENT,
    "UNKNOWN_REASON": REASON_TRANSIENT,
}

# Timer names (keys of the state machine's timer map).
TIMER_CONNECT_TIMEOUT: Final = "connect_timeout"
TIMER_MAX_CALL: Final = "max_call"
TIMER_TRANSITION_LINE: Final = "transition_line"
TIMER_INVITE_RENOTIFY: Final = "invite_renotify"
TIMER_INITIAL_HOLD_MAX: Final = "initial_hold_max"
TIMER_STAFF_HOLD_SOFT: Final = "staff_hold_soft"
TIMER_STAFF_HOLD_HARD: Final = "staff_hold_hard"
TIMER_STAFF_GRACE: Final = "staff_grace"
TIMER_GUEST_GRACE: Final = "guest_grace"
TIMER_FLOOR_VERIFY: Final = "floor_verify"
TIMER_RECOVERY_START: Final = "recovery_start"
TIMER_END_FLUSH: Final = "end_flush"
TIMER_FINALIZE_WINDOW: Final = "finalize_window"

# Metadata keys written to the room (see ``room-metadata.schema.json``). ``v`` and ``epoch`` are
# added by the supervisor; the rest come from :meth:`CallStateMachine.metadata`.
META_V: Final = "v"
META_EPOCH: Final = "epoch"
META_CALL_KEY: Final = "call_key"
META_CLOCK: Final = "clock"
META_STATE: Final = "state"
META_FLOOR: Final = "floor"
META_HOLD: Final = "hold"
META_AGENT_PHASE: Final = "agent_phase"
META_NOTICE: Final = "notice"
META_ESCALATIONS: Final = "escalations"
META_INVITE_ATTEMPT: Final = "invite_attempt"
META_RECOVERY_REASON: Final = "recovery_reason"
META_END: Final = "end"
META_GRACE: Final = "grace"
META_STAFF_PRESENT: Final = "staff_present"

# Effects the supervisor runs itself (every other effect goes to the adapter by name).
EFFECT_AWAIT_FINALIZATION: Final = "worker.await_finalization"
EFFECT_ABANDON_FINALIZATION: Final = "worker.abandon_finalization"
EFFECT_SESSION_KEEPALIVE: Final = "frappe.session_keepalive"
# T31 and T61: the held session is released; the recovery signal follows it (S1-4c fix round 2).
EFFECT_AI_RELEASE_HOLD: Final = "ai.release_hold"
# The end-session effects: every in-flight reset and mark is settled just before the first one.
EFFECTS_END_SESSION: Final = frozenset({"frappe.end_session", "frappe.end_session_if_started"})

# The session-bound keep-alive period (call-state.md, "Session liveness"): a Frappe request that
# advances the AI Session's last activity at least every 4 minutes until the session ends.
SESSION_KEEPALIVE_MS: Final = 240_000

# Production values (milliseconds unless named otherwise). Must equal ``settings.production`` in
# ``call_state.json``; the vector test asserts it.
PRODUCTION_SETTINGS: Final[dict[str, int]] = {
    "connect_timeout_ms": 130_000,
    "max_call_ms": 900_000,
    "transition_line_max_ms": 6_000,
    "invite_renotify_ms": 30_000,
    "initial_hold_max_ms": 120_000,
    "staff_hold_soft_ms": 180_000,
    "staff_hold_hard_max_ms": 300_000,
    "recovery_reserve_ms": 60_000,
    "staff_grace_ms": 15_000,
    "guest_grace_ms": 20_000,
    "floor_verify_ms": 2_000,
    "recovery_start_ms": 10_000,
    "recovery_start_attempts": 2,
    "max_escalations": 2,
    "end_flush_ms": 2_000,
    "finalize_window_ms": 600_000,
}

# Bounds for :meth:`CallStateSettings.from_mapping` (inclusive).
SETTING_BOUNDS: Final[dict[str, tuple[int, int]]] = {
    **{key: (1, 3_600_000) for key in PRODUCTION_SETTINGS if key.endswith("_ms")},
    "recovery_start_attempts": (1, 5),
    "max_escalations": (1, 10),
}
