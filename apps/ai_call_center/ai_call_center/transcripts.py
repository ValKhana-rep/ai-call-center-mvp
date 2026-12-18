"""S1-8 call transcripts (W9, owner ruling T2): the contract constants of the protected ``AI Call Transcript``.

Every name the transcript feature depends on lives in this one block, so a later rebase onto the final shared
contracts is a small edit. Constants only: this module imports nothing from Frappe.

Contract: ``contracts/transcripts.md`` (acc-receptionist/1). The contract method name is ``calls.store_transcript``;
the implementation lives in ``api/transcripts.py`` as ``store_transcript``.
"""

from __future__ import annotations

from types import MappingProxyType

DOCTYPE = "AI Call Transcript"
METHOD = "ai_call_center.api.transcripts.store_transcript"
CONTRACT_METHOD = "calls.store_transcript"
KIND = "transcripts.store"
KEY_PREFIX = "transcript-"  # the worker's idempotency key: transcript-<call_key>
CALL_KEY_PREFIX = "acc-call-"
NAME_PREFIX = "AICT-"  # the DocType name is AICT-<session_id>

GUEST = "guest"
AI = "ai"
STAFF_SEGMENT = "staff_segment"
MARKER = "marker"
SEGMENT_KINDS = (GUEST, AI, STAFF_SEGMENT, MARKER)
STAFF_MARKER = "[staff segment not transcribed]"  # the only text a staff_segment is ever stored with (section 3)
REDACTION_KINDS = frozenset({"code", "email", "secret", "token", "booking", "card", "number"})  # section 5

MAX_SEGMENTS = 2000
MAX_REQUEST_BYTES = 320 * 1024  # section 4: body cap of the request
MAX_STORED_BYTES = 256 * 1024  # section 4: oldest guest/ai segments are dropped above this
MAX_CHAT_CONTEXT_BYTES = 20480
MAX_T_MS = 86_400_000  # one day of call time: an offset beyond it is refused
MAX_REDACTIONS = 1_000_000
RETENTION_DAYS = 30
RETENTION_CHUNK = 500
POINTER_PREFIX = "Call transcript stored with restricted access: AI Call Transcript "
CALL_LOG_PREFIX = "AI-CALL-"  # the TP Call Log id of a session (api/calls.py CALL_ID_PREFIX)
CRM_CALL_LOG = "CRM Call Log"  # one per AI call (call-logs.md section 2); the S1-7 row owns its guard
CRM_CALL_PREFIX = "AI-CRM-CALL-"
SYSTEM_MANAGER = "System Manager"  # explicit reader (owner ruling O7, 2026-12-18)
AGENT_MANAGER = "Agent Manager"
AGENT = "Agent"
EXACT_REFERENCE_DOCTYPES = ("Appointment", "AI Confirmation")

CONTRACT = MappingProxyType(
	{
		"doctype": DOCTYPE,
		"method": METHOD,
		"contract_method": CONTRACT_METHOD,
		"kind": KIND,
		"segment_kinds": SEGMENT_KINDS,
		"staff_marker": STAFF_MARKER,
		"max_segments": MAX_SEGMENTS,
		"max_request_bytes": MAX_REQUEST_BYTES,
		"max_stored_bytes": MAX_STORED_BYTES,
		"max_chat_context_bytes": MAX_CHAT_CONTEXT_BYTES,
		"retention_days": RETENTION_DAYS,
		"fields": (
			"ai_session",
			"call_key",
			"ticket",
			"tp_call_log",
			"crm_call_log",
			"started_at",
			"ended_at",
			"segment_count",
			"staff_segments",
			"size_bytes",
			"truncated",
			"redaction_counts",
			"retention_until",
			"chat_context",
			"segments",
		),
	}
)
