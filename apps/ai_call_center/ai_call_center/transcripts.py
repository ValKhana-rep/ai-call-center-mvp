"""S1-8 call transcripts (W9, owner ruling T2): the contract constants of the protected ``AI Call Transcript``.

Every name the transcript feature depends on lives in this one block, so a later rebase onto the final shared
contracts is a small edit. Constants only: this module imports nothing from Frappe.
"""

from __future__ import annotations

from types import MappingProxyType

DOCTYPE = "AI Call Transcript"
METHOD = "ai_call_center.api.transcripts.record_transcript"
KIND = "transcripts.record"
SPEAKERS = ("caller", "agent", "staff")
SPEAKER_LABELS = MappingProxyType({"caller": "Caller", "agent": "Receptionist", "staff": "Staff"})
STAFF_MARKER = "[staff speech not transcribed]"
MAX_SEGMENTS = 2000
MAX_SEGMENT_CHARS = 2000
MAX_TOTAL_CHARS = 100_000
MAX_OFFSET_SECONDS = 86_400.0
RETENTION_DAYS = 30
RETENTION_CHUNK = 500
POINTER_PREFIX = "Call transcript stored with restricted access: AI Call Transcript "
SEGMENT_KEYS = frozenset({"speaker", "offset_s", "text", "interrupted"})
CALL_LOG_PREFIX = "AI-CALL-"  # the TP Call Log id of a session (api/calls.py CALL_ID_PREFIX)
CRM_CALL_LOG = "CRM Call Log"  # one per AI call (call-logs.md section 2); the S1-7 row owns its guard
CRM_CALL_PREFIX = "AI-CRM-CALL-"
SYSTEM_MANAGER = "System Manager"  # explicit reader (owner ruling O7, 2026-12-18)
AGENT_MANAGER = "Agent Manager"
EXACT_REFERENCE_DOCTYPES = ("Appointment", "AI Confirmation")

CONTRACT = MappingProxyType(
	{
		"doctype": DOCTYPE,
		"method": METHOD,
		"kind": KIND,
		"speakers": SPEAKERS,
		"staff_marker": STAFF_MARKER,
		"max_segments": MAX_SEGMENTS,
		"max_segment_chars": MAX_SEGMENT_CHARS,
		"max_total_chars": MAX_TOTAL_CHARS,
		"retention_days": RETENTION_DAYS,
		"fields": ("session", "call_key", "ticket", "call_log", "started_at", "segment_count", "staff_segments", "redactions", "truncated", "body"),
	}
)
