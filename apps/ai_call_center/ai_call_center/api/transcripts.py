"""``transcripts.record_transcript`` (S1-8, W9, owner ruling T2): the protected AI Call Transcript of one session.

* Caller: trusted runtime only (``AI Trusted Runtime``); ``runtime_only`` and ``session=REQUIRED``. A receptionist
  or Automation principal, and any user that holds both roles, is refused by ``boundary.ai_method``. Keyed.
* ``segments`` (body only; the query string is refused): at most 2000 items of exactly
  ``{speaker, offset_s, text, interrupted}``; text at most 2000 characters each and 100,000 in all. A ``staff``
  segment carries no text: the server stores :data:`transcripts.STAFF_MARKER`.
* Every caller text is redacted (:func:`call_redaction.redact_transcript`: the issued verification codes, this
  session's booking references, card numbers, phones, e-mails, credential words), then HTML-escaped. The body is
  one line per segment, ``[mm:ss] Caller|Receptionist|Staff: <text>``.
* One transcript per session (a second key is 403 ``transcript_already_recorded``). The journal stores only a
  digest of the body; no text reaches the operation, the action log, an exception message or a log line.
* Reads: only through the form. :func:`transcript_has_permission` denies first and allows second; the query
  condition hides every row from list, report, export and search, except for the explicit readers (owner ruling
  O7: ``System Manager`` and ``Agent Manager``; ``Administrator`` is native). The pointers are two content-free
  Info comments, one on the TP Call Log and one on the CRM Call Log, never on the ticket or the Contact.

Access predicates and the automation refusal are here too, so every rule about the DocType sits in one module.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import frappe
from frappe import _
from frappe.utils import escape_html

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
	text,
	trusted_write,
)
from ai_call_center.transcripts import (
	AGENT_MANAGER,
	CALL_LOG_PREFIX,
	CRM_CALL_LOG,
	CRM_CALL_PREFIX,
	DOCTYPE,
	EXACT_REFERENCE_DOCTYPES,
	KIND,
	MAX_OFFSET_SECONDS,
	MAX_SEGMENT_CHARS,
	MAX_SEGMENTS,
	MAX_TOTAL_CHARS,
	POINTER_PREFIX,
	SEGMENT_KEYS,
	SPEAKER_LABELS,
	SPEAKERS,
	STAFF_MARKER,
	SYSTEM_MANAGER,
)

EVENTS: tuple[str, ...] = ()  # transcripts emit no §4 event row (as calls.log_call)
_LINE_BREAKS = re.compile(r"[\r\n\v\f\x85\u2028\u2029]+")


def _segments() -> Field:
	"""The list of segments, each validated and normalised (unknown keys, bad speakers and sizes are 400)."""

	def parse(value: Any) -> list[dict[str, Any]]:
		if not isinstance(value, list):
			raise InvalidRequest("field_type")
		if len(value) > MAX_SEGMENTS:
			raise InvalidRequest("too_many_segments")
		total = 0
		segments: list[dict[str, Any]] = []
		for item in value:
			if not isinstance(item, dict) or set(item) != SEGMENT_KEYS:
				raise InvalidRequest("unknown_segment_field")
			speaker = item["speaker"]
			if speaker not in SPEAKERS:
				raise InvalidRequest("invalid_speaker")
			offset = item["offset_s"]
			if isinstance(offset, bool) or not isinstance(offset, (int, float)):
				raise InvalidRequest("field_type")
			offset = float(offset)
			if not 0.0 <= offset <= MAX_OFFSET_SECONDS:  # also refuses NaN
				raise InvalidRequest("invalid_offset")
			segment_text = item["text"]
			if not isinstance(segment_text, str):
				raise InvalidRequest("field_type")
			if not isinstance(item["interrupted"], bool):
				raise InvalidRequest("field_type")
			if speaker == "staff" and segment_text:
				raise InvalidRequest("staff_text_refused")
			if len(segment_text) > MAX_SEGMENT_CHARS:
				raise InvalidRequest("segment_too_long")
			total += len(segment_text)
			if total > MAX_TOTAL_CHARS:
				raise InvalidRequest("transcript_too_large")
			segments.append(
				{"speaker": speaker, "offset_s": offset, "text": segment_text, "interrupted": item["interrupted"]}
			)
		return segments

	return Field(parse, required=True)


def _flag() -> Field:
	def parse(value: Any) -> bool:
		if not isinstance(value, bool):
			raise InvalidRequest("field_type")
		return value

	return Field(parse, default=False)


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


def _timestamp_label(offset_s: float) -> str:
	whole = int(offset_s)
	return f"{whole // 60:02d}:{whole % 60:02d}"


def _render(
	segments: list[dict[str, Any]],
	codes: tuple[tuple[str, str], ...],
	refs: tuple[str, ...],
	pepper: bytes,
) -> tuple[str, int, int]:
	"""``(body, redactions, staff segments)``: one escaped, redacted line per segment."""
	lines: list[str] = []
	redactions = 0
	staff = 0
	for segment in segments:
		label = SPEAKER_LABELS[segment["speaker"]]
		if segment["speaker"] == "staff":
			staff += 1
			content = STAFF_MARKER
		else:
			flat = _LINE_BREAKS.sub(" ", segment["text"])
			redacted, count = call_redaction.redact_transcript(
				flat, code_secrets=codes, exact_refs=refs, pepper=pepper
			)
			redactions += count
			content = escape_html(redacted)
		lines.append(f"[{_timestamp_label(segment['offset_s'])}] {label}: {content}")
	return "\n".join(lines), redactions, staff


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
	call_key: str | None,
	ticket_id: str | None,
	call_log_id: str | None,
	started_at: Any,
	body: str,
	segment_count: int,
	staff: int,
	redactions: int,
	truncated: bool,
) -> journal.DomainResult:
	if frappe.db.exists(DOCTYPE, {"session": session_id}):
		raise PolicyRefused("transcript_already_recorded")
	doc = frappe.get_doc(
		{
			"doctype": DOCTYPE,
			"session": session_id,
			"call_key": call_key,
			"ticket": ticket_id,
			"call_log": call_log_id,
			"started_at": calls._site_time(started_at),
			"segment_count": segment_count,
			"staff_segments": staff,
			"redactions": redactions,
			"truncated": 1 if truncated else 0,
			"body": body,
		}
	)
	try:
		with trusted_write():
			doc.insert(ignore_permissions=True)
	except frappe.DuplicateEntryError, frappe.UniqueValidationError:
		frappe.clear_messages()
		raise PolicyRefused("transcript_already_recorded") from None
	# Pointers only on the TP Call Log and the CRM Call Log of this session (call-logs.md section 4). None on the
	# ticket or the Contact; a log that does not exist yet gets no pointer.
	linked: list[str] = []
	if call_log_id and frappe.db.exists(calls.CALL_LOG, call_log_id):
		pointer_comment(calls.CALL_LOG, call_log_id, doc.name)
		linked.append(calls.CALL_LOG)
	crm_log = f"{CRM_CALL_PREFIX}{session_id}"
	if frappe.db.exists(CRM_CALL_LOG, crm_log):
		pointer_comment(CRM_CALL_LOG, crm_log, doc.name)
		linked.append(CRM_CALL_LOG)
	return journal.DomainResult(
		data={"transcript_id": doc.name},
		target_doctype=DOCTYPE,
		target_name=doc.name,
		# Names of what changed only: never the body, a caller name or a number.
		allowed_diff={"transcript": [None, doc.name], "linked_doctypes": linked, "redactions": redactions},
	)


@ai_method(
	roles=(sessions.AI_TRUSTED_RUNTIME,),
	methods=("POST",),
	fields={
		"started_at": calls._timestamp(),
		"segments": _segments(),
		"ticket_id": text(1, 140, required=False),
		"call_log_id": text(1, 140, required=False),
		"call_key": text(1, 140, required=False),
		"truncated": _flag(),
	},
	keyed=True,
	session=sessions.REQUIRED,
	runtime_only=True,
	body_only=("segments",),
)
def record_transcript(
	started_at: Any,
	segments: list[dict[str, Any]],
	truncated: bool = False,
	ticket_id: str | None = None,
	call_log_id: str | None = None,
	call_key: str | None = None,
) -> Outcome:
	"""Record this session's redacted transcript (once per session; keyed)."""
	req = current_request()
	if req is None or not req.session_id:
		raise InternalError("session_not_bound")  # unreachable: session=REQUIRED binds or refuses
	session_id = req.session_id
	if ticket_id is not None and not calls._ticket_in_session(session_id, ticket_id):
		raise PolicyRefused("ticket_out_of_scope")  # a missing ticket and another session's ticket alike
	if call_log_id is not None and call_log_id != f"{CALL_LOG_PREFIX}{session_id}":
		raise PolicyRefused("call_log_out_of_scope")
	codes = _issued_codes(session_id)
	pepper = sessions._pepper() if codes else b""
	body, redactions, staff = _render(segments, codes, _exact_references(session_id), pepper)
	return journal.run_keyed(
		kind=KIND,
		payload={
			"body_sha256": hashlib.sha256(body.encode()).hexdigest(),
			"segment_count": len(segments),
			"ticket_id": ticket_id,
			"call_key": call_key,
		},
		execute=lambda _op: _write(
			session_id=session_id,
			call_key=call_key,
			ticket_id=ticket_id,
			call_log_id=call_log_id,
			started_at=started_at,
			body=body,
			segment_count=len(segments),
			staff=staff,
			redactions=redactions,
			truncated=truncated,
		),
		events=EVENTS,
	)


# --- read predicates, query conditions, automation refusal (hooks.py) -----------------------------------------------

_AGENT = "Agent"


def _ticket_of(doc: Any) -> str | None:
	if isinstance(doc, str):
		return frappe.db.get_value(DOCTYPE, doc, "ticket")
	return doc.get("ticket")


def _is_system_user(user: str) -> bool:
	return frappe.get_cached_value("User", user, "user_type") == "System User"


def _mixed_ai_role(roles: set[str]) -> bool:
	"""Rule 3: any AI, Flow or management principal role denies, even beside an explicit reader role."""
	return bool(roles & AI_ROLES) or any(insights_security.is_ai_access_role(role) for role in roles)


def _reads_every_row(user: str) -> bool:
	"""Explicit readers of every row (owner ruling O7): System Manager and Agent Manager, unless rule 3 applies."""
	if not _is_system_user(user):
		return False
	roles = set(frappe.get_roles(user))
	if _mixed_ai_role(roles):
		return False
	return bool(roles & {SYSTEM_MANAGER, AGENT_MANAGER})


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
	if roles & {SYSTEM_MANAGER, AGENT_MANAGER}:
		return True
	if _AGENT in roles:
		ticket = _ticket_of(doc)
		if not ticket:
			return False
		return bool(frappe.has_permission("HD Ticket", "write", doc=ticket, user=user, print_logs=False))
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
