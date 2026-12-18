"""``transcripts.store_transcript`` (contract ``calls.store_transcript``; S1-8, W9, owner ruling T2): the protected
AI Call Transcript of one call (``transcripts.md`` sections 1-4).

* Caller: trusted runtime only (``AI Trusted Runtime``); ``runtime_only`` and ``session=REQUIRED``. A receptionist
  or Automation principal, and any user that holds both roles, is refused by ``boundary.ai_method``. Keyed by the
  worker's ``transcript-<call_key>`` key; one transcript per session (a second is ``transcript_already_stored``).
* Request: ``call_key``, ``started_at``, ``ended_at``, ``chat_context`` (at most 20480 bytes, or empty),
  ``segments`` (at most 2000 items of kind ``guest``, ``ai``, ``staff_segment`` or ``marker``) and
  ``redaction_counts`` (the worker's counts). Unknown fields are 400. The request body is capped at 320 KiB.
* The server re-redacts every guest, receptionist and chat text with the full rule set and is authoritative. Text
  is stored as plain text (no HTML escaping; the form renders it escaped). The stored body is capped at 256 KiB by
  dropping the oldest guest and receptionist segments, with ``truncated`` set.
* Reads: only through the form. :func:`transcript_has_permission` denies first and allows second; the query
  condition hides every row from list, report, export and search, except for the explicit readers (owner ruling
  O7: ``System Manager``, and ``Agent Manager`` with an active HD Agent). The pointers are two content-free Info
  comments, one on the TP Call Log and one on the CRM Call Log, never on the ticket or the Contact.

Access predicates and the automation refusal are here too, so every rule about the DocType sits in one module.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import frappe
from frappe import _
from frappe.utils import add_days, escape_html, now_datetime

from ai_call_center import call_redaction, insights_security, journal, sessions, verification
from ai_call_center.api import calls
from ai_call_center.boundary import (
	AI_ROLES,
	Field,
	InternalError,
	InvalidRequest,
	Outcome,
	PolicyRefused,
	ai_method,
	current_request,
	trusted_write,
)
from ai_call_center.transcripts import (
	AGENT,
	AGENT_MANAGER,
	AI,
	CALL_KEY_PREFIX,
	CALL_LOG_PREFIX,
	CRM_CALL_LOG,
	CRM_CALL_PREFIX,
	DOCTYPE,
	EXACT_REFERENCE_DOCTYPES,
	GUEST,
	KIND,
	MARKER,
	MAX_CHAT_CONTEXT_BYTES,
	MAX_REDACTIONS,
	MAX_REQUEST_BYTES,
	MAX_SEGMENTS,
	MAX_STORED_BYTES,
	MAX_T_MS,
	NAME_PREFIX,
	POINTER_PREFIX,
	REDACTION_KINDS,
	RETENTION_DAYS,
	SEGMENT_KINDS,
	STAFF_MARKER,
	STAFF_SEGMENT,
	SYSTEM_MANAGER,
)

EVENTS: tuple[str, ...] = ()  # transcripts emit no §4 event row (as calls.log_call)
TICKET_DOCTYPE = "HD Ticket"
# Fixed markers only (section 3): the worker sends one of these texts, never free text.
_MARKER_TEXT = re.compile(
	r"\[(?:call on hold|returned to AI|AI recovery: [a-z_]{1,40}|call ended: [a-z_]{1,40})\]\Z"
)
_SEGMENT_FIELDS: dict[str, frozenset[str]] = {
	GUEST: frozenset({"kind", "t_ms", "text"}),
	AI: frozenset({"kind", "t_ms", "text", "interrupted"}),
	STAFF_SEGMENT: frozenset({"kind", "t_start_ms", "t_end_ms", "text"}),
	MARKER: frozenset({"kind", "t_ms", "text"}),
}


def _int_ms(value: Any, *, ceiling: int = MAX_T_MS) -> int:
	if isinstance(value, bool) or not isinstance(value, int):
		raise InvalidRequest("field_type")
	if not 0 <= value <= ceiling:
		raise InvalidRequest("invalid_offset")
	return value


def _segment(item: Any) -> dict[str, Any]:
	"""One validated segment in its stored shape (``staff_segment`` text is always the contract marker)."""
	if not isinstance(item, dict):
		raise InvalidRequest("unknown_segment_field")
	kind = item.get("kind")
	if kind not in SEGMENT_KINDS:
		raise InvalidRequest("invalid_segment_kind")
	if set(item) != _SEGMENT_FIELDS[kind]:
		raise InvalidRequest("unknown_segment_field")
	if kind == STAFF_SEGMENT:
		start = _int_ms(item["t_start_ms"])
		end = _int_ms(item["t_end_ms"])
		if end < start:
			raise InvalidRequest("invalid_offset")
		if item["text"] not in ("", STAFF_MARKER):
			raise InvalidRequest("staff_text_refused")
		return {"kind": kind, "t_start_ms": start, "t_end_ms": end, "text": STAFF_MARKER}
	t_ms = _int_ms(item["t_ms"])
	segment_text = item["text"]
	if not isinstance(segment_text, str):
		raise InvalidRequest("field_type")
	if kind == MARKER:
		if not _MARKER_TEXT.match(segment_text):
			raise InvalidRequest("invalid_marker")
		return {"kind": kind, "t_ms": t_ms, "text": segment_text}
	if kind == AI:
		if not isinstance(item["interrupted"], bool):
			raise InvalidRequest("field_type")
		return {"kind": kind, "t_ms": t_ms, "text": segment_text, "interrupted": item["interrupted"]}
	return {"kind": kind, "t_ms": t_ms, "text": segment_text}


def _segments() -> Field:
	def parse(value: Any) -> list[dict[str, Any]]:
		if not isinstance(value, list):
			raise InvalidRequest("field_type")
		if len(value) > MAX_SEGMENTS:
			raise InvalidRequest("too_many_segments")
		return [_segment(item) for item in value]

	return Field(parse, required=True)


def _chat_context() -> Field:
	def parse(value: Any) -> str:
		if not isinstance(value, str):
			raise InvalidRequest("field_type")
		if len(value.encode("utf-8")) > MAX_CHAT_CONTEXT_BYTES:
			raise InvalidRequest("chat_context_too_large")
		return value

	# Optional: empty or absent means a call without Wren chat (contract section 4).
	return Field(parse, default="")


def _redaction_counts() -> Field:
	def parse(value: Any) -> dict[str, int]:
		if not isinstance(value, dict):
			raise InvalidRequest("field_type")
		counts: dict[str, int] = {}
		for key, count in value.items():
			if key not in REDACTION_KINDS:
				raise InvalidRequest("unknown_redaction_kind")
			if isinstance(count, bool) or not isinstance(count, int) or not 0 <= count <= MAX_REDACTIONS:
				raise InvalidRequest("field_type")
			counts[key] = count
		return counts

	return Field(parse, default=None)


def _call_key() -> Field:
	def parse(value: Any) -> str:
		if not isinstance(value, str) or not value.startswith(CALL_KEY_PREFIX):
			raise InvalidRequest("invalid_call_key")
		if not 1 <= len(value) <= 140:
			raise InvalidRequest("invalid_call_key")
		return value

	return Field(parse, required=True)


def _issued_codes(session_id: str) -> tuple[tuple[str, str], ...]:
	rows = frappe.get_all(
		verification.CHALLENGE_DOCTYPE,
		filters={"session": session_id},
		fields=["code_salt", "code_hash"],
	)
	return tuple((row.code_salt, row.code_hash) for row in rows if row.code_salt and row.code_hash)


def _exact_references(session_id: str) -> tuple[str, ...]:
	rows = frappe.get_all(
		"AI Operation",
		filters={
			"session_id": session_id,
			"status": "committed",
			"target_doctype": ["in", list(EXACT_REFERENCE_DOCTYPES)],
		},
		pluck="target_name",
	)
	return tuple(str(row) for row in rows if row)


def _session_ticket(session_id: str) -> str | None:
	"""The ticket this session escalated or created (CALL-01 ticket scope): its latest committed HD Ticket write."""
	rows = frappe.get_all(
		"AI Operation",
		filters={"session_id": session_id, "status": "committed", "target_doctype": TICKET_DOCTYPE},
		pluck="target_name",
		order_by="creation desc",
		limit=1,
	)
	return str(rows[0]) if rows else None


def _redact(
	raw: str,
	codes: tuple[tuple[str, str], ...],
	refs: tuple[str, ...],
	pepper: bytes,
) -> tuple[str, int]:
	return call_redaction.redact_transcript(raw, code_secrets=codes, exact_refs=refs, pepper=pepper)


def _stored(
	segments: list[dict[str, Any]],
	codes: tuple[tuple[str, str], ...],
	refs: tuple[str, ...],
	pepper: bytes,
) -> tuple[list[dict[str, Any]], int]:
	"""The segments as they are stored (guest and receptionist text re-redacted) and the redaction count."""
	stored: list[dict[str, Any]] = []
	redactions = 0
	for segment in segments:
		if segment["kind"] in (GUEST, AI):
			redacted, count = _redact(segment["text"], codes, refs, pepper)
			redactions += count
			stored.append({**segment, "text": redacted})
		else:
			stored.append(segment)
	return stored, redactions


def _json_bytes(segments: list[dict[str, Any]]) -> int:
	return len(json.dumps(segments, ensure_ascii=False).encode("utf-8"))


def _cap(segments: list[dict[str, Any]], chat_bytes: int) -> tuple[list[dict[str, Any]], bool]:
	"""Drops the oldest guest and receptionist segments until the stored body fits (section 4).

	The fewest oldest droppable segments are dropped (a binary search over the count, each size measured exactly).
	Markers and staff segments are never dropped; when they alone exceed the cap they are kept anyway (small).
	"""
	droppable = [i for i, seg in enumerate(segments) if seg["kind"] in (GUEST, AI)]

	def kept_without(count: int) -> list[dict[str, Any]]:
		skip = set(droppable[:count])
		return [seg for i, seg in enumerate(segments) if i not in skip]

	def fits(count: int) -> bool:
		return chat_bytes + _json_bytes(kept_without(count)) <= MAX_STORED_BYTES

	if fits(0):
		return list(segments), False
	if not droppable or not fits(len(droppable)):
		return kept_without(len(droppable)), bool(droppable)
	low, high = 1, len(droppable)
	while low < high:
		mid = (low + high) // 2
		if fits(mid):
			high = mid
		else:
			low = mid + 1
	return kept_without(low), True


def pointer_comment(doctype: str, name: str, transcript: str) -> None:
	"""Content-free pointer: an Info comment naming the restricted record (no text, session or caller data)."""
	frappe.get_doc(
		{
			"doctype": "Comment",
			"comment_type": "Info",
			"reference_doctype": doctype,
			"reference_name": name,
			"content": escape_html(f"{POINTER_PREFIX}{transcript}."),
		}
	).insert(ignore_permissions=True)


def _write(
	*,
	session_id: str,
	call_key: str,
	started_at: Any,
	ended_at: Any,
	chat_context: str,
	segments: list[dict[str, Any]],
	truncated: bool,
	redaction_counts: dict[str, int],
	size_bytes: int,
) -> journal.DomainResult:
	name = f"{NAME_PREFIX}{session_id}"
	if frappe.db.exists(DOCTYPE, name) or frappe.db.exists(DOCTYPE, {"call_key": call_key}):
		raise PolicyRefused("transcript_already_stored")
	ticket = _session_ticket(session_id)
	tp_log = f"{CALL_LOG_PREFIX}{session_id}"
	crm_log = f"{CRM_CALL_PREFIX}{session_id}"
	doc = frappe.get_doc(
		{
			"doctype": DOCTYPE,
			"ai_session": session_id,
			"call_key": call_key,
			"ticket": ticket,
			"tp_call_log": tp_log,
			"crm_call_log": crm_log,
			"started_at": calls._site_time(started_at),
			"ended_at": calls._site_time(ended_at),
			"segment_count": len(segments),
			"staff_segments": sum(1 for seg in segments if seg["kind"] == STAFF_SEGMENT),
			"size_bytes": size_bytes,
			"truncated": 1 if truncated else 0,
			"redaction_counts": redaction_counts,
			"retention_until": add_days(now_datetime(), RETENTION_DAYS),
			"chat_context": chat_context,
			"segments": json.dumps(segments, ensure_ascii=False),
		}
	)
	try:
		with trusted_write():
			doc.insert(ignore_permissions=True)
	except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
		frappe.clear_messages()
		raise PolicyRefused("transcript_already_stored") from None
	# Pointers only on the TP Call Log and the CRM Call Log of this session (call-logs.md section 4). None on the
	# ticket or the Contact; a log that does not exist yet gets no pointer.
	linked: list[str] = []
	if frappe.db.exists(calls.CALL_LOG, tp_log):
		pointer_comment(calls.CALL_LOG, tp_log, doc.name)
		linked.append(calls.CALL_LOG)
	if frappe.db.exists(CRM_CALL_LOG, crm_log):
		pointer_comment(CRM_CALL_LOG, crm_log, doc.name)
		linked.append(CRM_CALL_LOG)
	return journal.DomainResult(
		data={"transcript_id": doc.name},
		target_doctype=DOCTYPE,
		target_name=doc.name,
		# Names of what changed only: never the body, a caller name or a number.
		allowed_diff={"transcript": [None, doc.name], "linked_doctypes": linked, "truncated": bool(truncated)},
	)


@ai_method(
	roles=(sessions.AI_TRUSTED_RUNTIME,),
	methods=("POST",),
	fields={
		"call_key": _call_key(),
		"started_at": calls._timestamp(),
		"ended_at": calls._timestamp(),
		"chat_context": _chat_context(),
		"segments": _segments(),
		"redaction_counts": _redaction_counts(),
	},
	keyed=True,
	session=sessions.REQUIRED,
	runtime_only=True,
	body_only=("chat_context", "segments"),
)
def store_transcript(
	call_key: str,
	started_at: Any,
	ended_at: Any,
	chat_context: str | None,
	segments: list[dict[str, Any]],
	redaction_counts: dict[str, int] | None = None,
) -> Outcome:
	"""Store this call's redacted transcript (once per session; keyed ``transcript-<call_key>``)."""
	req = current_request()
	if req is None or not req.session_id:
		raise InternalError("session_not_bound")  # unreachable: session=REQUIRED binds or refuses
	session_id = req.session_id
	chat_context = chat_context or ""  # absent or null: no Wren chat (the field default is "")
	if ended_at < started_at:
		raise InvalidRequest("invalid_range")
	request_bytes = len(chat_context.encode("utf-8")) + sum(
		len(seg["text"].encode("utf-8")) for seg in segments if seg["kind"] in (GUEST, AI)
	)
	if request_bytes > MAX_REQUEST_BYTES:
		raise InvalidRequest("body_too_large")
	codes = _issued_codes(session_id)
	pepper = sessions._pepper() if codes else b""
	refs = _exact_references(session_id)
	stored, _ = _stored(segments, codes, refs, pepper)
	redacted_context, _ = _redact(chat_context, codes, refs, pepper)
	kept, truncated = _cap(stored, len(redacted_context.encode("utf-8")))
	counts = dict(redaction_counts or {})
	size = len(redacted_context.encode("utf-8")) + _json_bytes(kept)
	return journal.run_keyed(
		kind=KIND,
		payload={
			"body_sha256": hashlib.sha256(
				(redacted_context + json.dumps(kept, ensure_ascii=False)).encode("utf-8")
			).hexdigest(),
			"segment_count": len(kept),
			"call_key": call_key,
		},
		execute=lambda _op: _write(
			session_id=session_id,
			call_key=call_key,
			started_at=started_at,
			ended_at=ended_at,
			chat_context=redacted_context,
			segments=kept,
			truncated=truncated,
			redaction_counts=counts,
			size_bytes=size,
		),
		events=EVENTS,
	)


# --- read predicates, query conditions, automation refusal (hooks.py) -----------------------------------------------


def _ticket_of(doc: Any) -> str | None:
	if isinstance(doc, str):
		return frappe.db.get_value(DOCTYPE, doc, "ticket")
	return doc.get("ticket")


def _is_system_user(user: str) -> bool:
	return frappe.get_cached_value("User", user, "user_type") == "System User"


def _is_active_agent(user: str) -> bool:
	"""Rule 5 and 6: an active HD Agent. Helpdesk owns the check; imported lazily as the app does elsewhere."""
	from helpdesk.utils import is_agent  # type: ignore[import-not-found]

	return bool(is_agent(user))


def _mixed_ai_role(roles: set[str]) -> bool:
	"""Rule 3: any AI, Flow or management principal role denies, even beside an explicit reader role."""
	return bool(roles & AI_ROLES) or any(insights_security.is_ai_access_role(role) for role in roles)


def _reads_every_row(user: str) -> bool:
	"""Explicit readers of every row (owner ruling O7): System Manager, and Agent Manager with an active HD Agent,
	unless rule 3 applies."""
	if not _is_system_user(user):
		return False
	roles = set(frappe.get_roles(user))
	if _mixed_ai_role(roles):
		return False
	if SYSTEM_MANAGER in roles:
		return True
	return AGENT_MANAGER in roles and _is_active_agent(user)


def transcript_has_permission(doc: Any, ptype: str = "read", user: str | None = None, debug: bool = False) -> bool:
	"""Deny first, allow second. Only ``read`` through the form is ever allowed: select, print, export, share,
	email, report and write are refused for everyone (Administrator is the documented residual: Frappe grants it
	every permission before any hook runs)."""
	user = user or frappe.session.user
	if ptype != "read":
		return False
	if not _is_system_user(user):
		return False
	roles = set(frappe.get_roles(user))
	if _mixed_ai_role(roles):
		return False
	if SYSTEM_MANAGER in roles:
		return True
	if AGENT_MANAGER in roles and _is_active_agent(user):
		return True
	if AGENT in roles and _is_active_agent(user):
		ticket = _ticket_of(doc)
		if not ticket:
			return False
		# The pinned ``frappe.has_permission`` has no ``print_logs``; the permissions module takes it.
		return bool(
			frappe.permissions.has_permission(
				TICKET_DOCTYPE, "write", doc=ticket, user=user, print_logs=False
			)
		)
	return False


def transcript_query_conditions(user: str | None = None, doctype: str | None = None) -> str | None:
	"""Lists, reports, exports and searches: every row for Administrator and the explicit readers, none for anyone
	else (agents open a transcript from its pointer, never from a list)."""
	user = user or frappe.session.user
	if user == "Administrator" or _reads_every_row(user):
		return None
	return "1=0"


def refuse_transcript_share(doc: Any, method: str | None = None) -> None:
	"""``DocShare`` ``before_insert`` (hooks.py): a share of a transcript is refused even when it skips the
	controller (``ignore_permissions``). The refusal names no record and no user."""
	if doc.get("share_doctype") == DOCTYPE:
		frappe.throw(_("AI Call Transcript records cannot be shared."), frappe.PermissionError)


def transcript_share_count() -> int:
	"""Every ``DocShare`` row of a transcript, ``everyone`` rows included. Migrate audit and preflight P-17."""
	return int(frappe.db.count("DocShare", {"share_doctype": DOCTYPE}))


def audit_transcript_shares() -> None:
	"""``after_migrate`` (hooks.py): fails the migrate when any transcript DocShare exists. It names the count only
	and never deletes a share: a row is a security incident to investigate and remove by hand."""
	count = transcript_share_count()
	if count:
		message = _("AI Call Transcript has {0} DocShare row(s). Remove them by hand; the migrate cannot finish.")
		frappe.throw(message.format(count), frappe.ValidationError)


def refuse_transcript_automation(doc: Any, method: str | None = None) -> None:
	"""``validate`` of Webhook, Notification and Assignment Rule: refuse any configuration that names this DocType
	(the Webhook path was not verified to honour permlevel or PQC, so it is refused at configuration)."""
	blob = json.dumps(doc.as_dict(), default=str).lower()
	if "ai call transcript" in blob or "ai_call_transcript" in blob:
		frappe.throw(_("AI Call Transcript cannot be used in automation."), frappe.PermissionError)
