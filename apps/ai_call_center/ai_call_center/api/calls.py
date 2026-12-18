"""``calls.log_call`` (CALL-01; docs/12 §1, §2, §2.1 OC-13, §2.3).

Writes one native Telephony ``TP Call Log`` per AI session, linked to the session's verified Contact and to
an HD Ticket of the same session, with the redacted call summary as an ``Info`` comment on the call log,
the Contact and the ticket (the timelines Desk and Helpdesk show).

* Caller: trusted runtime only (role ``AI Trusted Runtime``, owner decision C-09). The receptionist
  (conversational model) credentials are refused, also a user that holds both roles, and the bound session
  must be one this runtime started (``runtime_only``). Keyed (``Idempotency-Key``), kind ``calls.log_call``,
  no §4 event row.
* The Contact comes only from the server-side session (``AI Session.verified_contact``); the request cannot
  name a Contact. ``ticket_id`` is accepted only for an HD Ticket with a committed ``AI Operation`` of this
  same session; any other (or missing) ticket is refused identically (403 ``policy_refused``,
  ``ticket_out_of_scope``).
* One call log per session: ``TP Call Log`` ``id = AI-CALL-<session_id>`` (the autoname, unique). A second
  log in the same session, under another key, is 403 ``policy_refused`` (``call_already_logged``).
* ``summary`` is redacted (:mod:`ai_call_center.call_redaction`), HTML-escaped, and never stored anywhere
  else: no transcript, recording, credential or contact reference is accepted (unknown fields are 400).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import escape_html, get_system_timezone

from ai_call_center import call_redaction, journal, sessions
from ai_call_center.api.session import choice
from ai_call_center.boundary import (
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

KIND = "calls.log_call"
EVENTS: tuple[str, ...] = ()  # OC-13: log_call emits no §4 event type
CALL_LOG = "TP Call Log"  # native Telephony DocType (telephony tp_call_log.json, autoname field:id)
CALL_ID_PREFIX = "AI-CALL-"
DIRECTIONS: dict[str, str] = {"inbound": "Incoming", "outbound": "Outgoing"}
SUMMARY_MAX_CHARS = 2000  # docs/12 §2: summary 2000
MAX_CALL = timedelta(hours=24)
FUTURE_SKEW = timedelta(seconds=300)
AI_SIDE = "AI Receptionist"  # the AI side of the call in TP Call Log from/to: no phone numbers
CALLER_SIDE = "Caller"  # the customer side: a fixed label, never a number or a Contact name
MEDIUM = "AI Receptionist"
OUTCOMES = sessions.OUTCOMES


def _timestamp(*, required: bool = True) -> Field:
	"""RFC3339 with an offset, normalized to UTC (naive timestamps are refused)."""

	def parse(value: Any) -> datetime:
		if not isinstance(value, str) or len(value) > 64:
			raise InvalidRequest("field_type")
		try:
			moment = datetime.fromisoformat(value)
		except ValueError:
			raise InvalidRequest("invalid_timestamp") from None
		if moment.tzinfo is None:
			raise InvalidRequest("timestamp_offset_required")
		try:
			return moment.astimezone(UTC)
		except OverflowError, ValueError:
			raise InvalidRequest("invalid_timestamp") from None  # e.g. 0001-01-01T00:00:00+14:00

	return Field(parse, required=required)


def _check_interval(started_at: datetime, ended_at: datetime) -> None:
	now = sessions.utcnow().replace(tzinfo=UTC)  # the one AI Session clock (docs/12 §1.5)
	if ended_at < started_at or ended_at - started_at > MAX_CALL:
		raise InvalidRequest("invalid_interval")
	if ended_at > now + FUTURE_SKEW:
		raise InvalidRequest("ended_at_in_future")


def _ticket_in_session(session_id: str, ticket_id: str) -> bool:
	"""An HD Ticket of this session: a committed AI Operation of this session targets it (journal evidence)."""
	committed = frappe.db.exists(
		"AI Operation",
		{
			"session_id": session_id,
			"status": "committed",
			"target_doctype": "HD Ticket",
			"target_name": ticket_id,
		},
	)
	return bool(committed) and bool(frappe.db.exists("HD Ticket", ticket_id))


def summary_content(call_id: str, outcome: str, redacted: str) -> str:
	"""The comment text: escaped, so it carries no markup and notifies nobody."""
	return escape_html(f"AI call summary for TP Call Log {call_id} (outcome: {outcome}): {redacted}")


def _write(
	*,
	call_id: str,
	contact: str | None,
	ticket_id: str | None,
	direction: str,
	started_at: datetime,
	ended_at: datetime,
	redacted: str,
	redactions: int,
	outcome: str,
) -> journal.DomainResult:
	if frappe.db.exists(CALL_LOG, call_id):
		raise PolicyRefused("call_already_logged")
	links: list[dict[str, str]] = []
	if contact:
		links.append({"link_doctype": "Contact", "link_name": contact})
	if ticket_id:
		links.append({"link_doctype": "HD Ticket", "link_name": ticket_id})
	user = frappe.session.user
	inbound = direction == "inbound"
	doc = frappe.get_doc(
		{
			"doctype": CALL_LOG,
			"id": call_id,
			"telephony_medium": "Manual",
			"type": DIRECTIONS[direction],
			"status": "Completed",
			"from": CALLER_SIDE if inbound else AI_SIDE,
			"to": AI_SIDE if inbound else CALLER_SIDE,
			"receiver": user if inbound else None,
			"caller": None if inbound else user,
			"medium": MEDIUM,
			"start_time": _site_time(started_at),
			"end_time": _site_time(ended_at),
			"duration": int((ended_at - started_at).total_seconds()),
			"links": links,
		}
	)
	try:
		with trusted_write():
			doc.insert(ignore_permissions=True)
	except frappe.DuplicateEntryError, frappe.UniqueValidationError:
		frappe.clear_messages()
		raise PolicyRefused("call_already_logged") from None
	content = summary_content(doc.name, outcome, redacted)
	for doctype, name in ((CALL_LOG, doc.name), *((row["link_doctype"], row["link_name"]) for row in links)):
		frappe.get_doc(
			{
				"doctype": "Comment",
				"comment_type": "Info",
				"reference_doctype": doctype,
				"reference_name": name,
				"content": content,
			}
		).insert(ignore_permissions=True)
	return journal.DomainResult(
		data={"call_log_id": doc.name},
		target_doctype=CALL_LOG,
		target_name=doc.name,
		# Names of what changed only: never the summary text, a contact name or a phone number.
		allowed_diff={
			"tp_call_log": [None, doc.name],
			"linked_doctypes": [row["link_doctype"] for row in links],
			"summary_redactions": redactions,
		},
	)


def _site_time(moment: datetime) -> datetime:
	"""Telephony's Datetime fields hold naive site-local time (Frappe convention)."""
	return moment.astimezone(ZoneInfo(get_system_timezone())).replace(tzinfo=None)


@ai_method(
	roles=(sessions.AI_TRUSTED_RUNTIME,),
	methods=("POST",),
	fields={
		"direction": choice(DIRECTIONS),
		"started_at": _timestamp(),
		"ended_at": _timestamp(),
		"summary": text(1, SUMMARY_MAX_CHARS),
		"ticket_id": text(1, 140, required=False),
		"outcome": choice(OUTCOMES),
	},
	keyed=True,
	session=sessions.REQUIRED,
	runtime_only=True,
)
def log_call(
	direction: str,
	started_at: datetime,
	ended_at: datetime,
	summary: str,
	outcome: str,
	ticket_id: str | None = None,
) -> Outcome:
	"""Write this session's TP Call Log and its redacted summary (once per session; keyed)."""
	req = current_request()
	if req is None or not req.session_id:
		raise InternalError("session_not_bound")  # unreachable: session=REQUIRED binds or refuses
	_check_interval(started_at, ended_at)
	session_id = req.session_id
	if ticket_id is not None and not _ticket_in_session(session_id, ticket_id):
		# A missing ticket and another session's ticket are refused identically (no existence leak).
		raise PolicyRefused("ticket_out_of_scope")
	# The Contact is the session's server-side verified binding, never request input (docs/12 §1.9).
	contact = frappe.db.get_value(sessions.SESSION_DOCTYPE, session_id, "verified_contact")
	if contact and not frappe.db.exists("Contact", contact):
		contact = None
	call_id = f"{CALL_ID_PREFIX}{session_id}"
	# The fingerprint covers the REDACTED summary: the journal never holds a digest of the raw text, and
	# two summaries that differ only in redacted values are the same logical request.
	redacted, redactions = call_redaction.redact(summary)
	return journal.run_keyed(
		kind=KIND,
		payload={
			"direction": direction,
			"started_at": started_at.isoformat(),
			"ended_at": ended_at.isoformat(),
			"summary": redacted,
			"ticket_id": ticket_id,
			"outcome": outcome,
		},
		target=(CALL_LOG, call_id),
		execute=lambda _op: _write(
			call_id=call_id,
			contact=contact,
			ticket_id=ticket_id,
			direction=direction,
			started_at=started_at,
			ended_at=ended_at,
			redacted=redacted,
			redactions=redactions,
			outcome=outcome,
		),
		events=EVENTS,
	)


# S1-7 (call-logs.md §3, §4): the call-log methods are published under the calls.* contract names, so their
# registry names are ai_call_center.api.calls.start_call_log and ...end_call_log. Their write paths stay in
# call_logs, which imports this module: the import sits below every definition call_logs reads at import time.
# never Outgoing: CRM credits a reply on Outgoing + Completed
CALL_LOG_DIRECTIONS: dict[str, str] = {"inbound": "Incoming"}
CALL_LOG_END_STATUSES: dict[str, str] = {"Completed": "Completed", "Failed": "Failed"}

from ai_call_center.api import call_logs  # noqa: E402


@ai_method(
	roles=(sessions.AI_TRUSTED_RUNTIME,),
	methods=("POST",),
	fields={"direction": choice(CALL_LOG_DIRECTIONS), "started_at": calls._timestamp()},
	keyed=True,
	session=sessions.REQUIRED,
	runtime_only=True,
)
def start_call_log(direction: str, started_at: datetime) -> Outcome:
	"""Create this call's TP Call Log and CRM Call Log at connect (``In Progress``).

	Keyed ``start-<call_key>``.
	"""
	req = current_request()
	if req is None or not req.session_id:
		raise InternalError("session_not_bound")  # unreachable: session=REQUIRED binds or refuses
	session_id = req.session_id
	call_logs._require_idempotency("start", call_logs._call_key(session_id))
	runtime_user = frappe.session.user
	outcome = journal.run_keyed(
		kind=call_logs.START_KIND,
		payload={"direction": direction, "started_at": started_at.isoformat()},
		target=(call_logs.CALL_LOG, call_logs.tp_name(session_id)),
		execute=lambda _op: call_logs.write_start(
			session_id, started_at, runtime_user=runtime_user
		),
		events=call_logs.EVENTS,
	)
	# Twilio pattern (call-logs.md §3): committed at connect, before the method returns and before any later
	# callback. The commit follows the journal claim and finalize, so the claim, both rows and the stored result
	# land together; a failure rolls all of them back, leaving no claim pending without rows.
	frappe.db.commit()  # nosemgrep
	return outcome


@ai_method(
	roles=(sessions.AI_TRUSTED_RUNTIME,),
	methods=("POST",),
	fields={
		"ended_at": calls._timestamp(),
		"status": choice(CALL_LOG_END_STATUSES),
		"outcome": choice(calls.OUTCOMES),
		"summary": text(1, calls.SUMMARY_MAX_CHARS),
		"ticket_id": text(1, 140, required=False),
		"staff_user": text(1, 140, required=False),
		"started_at": calls._timestamp(required=False),  # required only to repair a lost start
	},
	keyed=True,
	session=sessions.REQUIRED,
	runtime_only=True,
)
def end_call_log(
	ended_at: datetime,
	status: str,
	outcome: str,
	summary: str,
	ticket_id: str | None = None,
	staff_user: str | None = None,
	started_at: datetime | None = None,
) -> Outcome:
	"""Finalise this call's two logs at the true end (once; keyed ``end-<call_key>``)."""
	req = current_request()
	if req is None or not req.session_id:
		raise InternalError("session_not_bound")  # unreachable: session=REQUIRED binds or refuses
	session_id = req.session_id
	call_logs._require_idempotency("end", call_logs._call_key(session_id))
	# Redacted before it is fingerprinted, as calls.log_call does: the journal never holds the raw text.
	redacted, redactions = call_redaction.redact(summary)
	return journal.run_keyed(
		kind=call_logs.END_KIND,
		payload={
			"ended_at": ended_at.isoformat(),
			"status": status,
			"outcome": outcome,
			"summary": redacted,
			"ticket_id": ticket_id,
			"staff_user": staff_user,
			"started_at": started_at.isoformat() if started_at else None,
		},
		target=(call_logs.CALL_LOG, call_logs.tp_name(session_id)),
		execute=lambda _op: call_logs.write_end(
			session_id,
			ended_at=ended_at,
			status=status,
			outcome=outcome,
			redacted=redacted,
			redactions=redactions,
			ticket_id=ticket_id,
			staff_user=staff_user,
			started_at=started_at,
		),
		events=call_logs.EVENTS,
	)
