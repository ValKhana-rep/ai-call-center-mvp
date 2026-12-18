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
from frappe.utils import escape_html, get_system_timezone, now_datetime

from ai_call_center import call_redaction, journal, sessions, ticket_guard
from ai_call_center.api.session import choice
from ai_call_center.boundary import (
	Field,
	InternalError,
	InvalidRequest,
	Outcome,
	PolicyRefused,
	ai_method,
	current_request,
	log_action,
	text,
	trusted_write,
)

KIND = "calls.log_call"
TICKET = "HD Ticket"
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


def _timestamp() -> Field:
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

	return Field(parse, required=True)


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


# ===== S1-9: the "customer on the line" indicator (notifications.md §6) ==========================
# ``calls.set_call_live``: the trusted runtime marks a ticket while a live escalation of this call targets it
# (``live`` true at T10) and clears it (``live`` false) when the escalation ends. ``clear_stale_live`` is the
# scheduled backstop. Both write the protected ``acc_call_live`` fields only inside ``ticket_guard.ai_ticket_write``.

LIVE_KIND = "calls.set_call_live"
LIVE_EVENTS: tuple[str, ...] = ()  # no §4 event: the indicator is a Desk field, not a lifecycle row
STALE_AFTER = timedelta(minutes=20)  # max_call_ms (15 min, call-state.md) + 5 min
LIVE_STALE_REASON = "call_live_stale_cleared"


def _boolean() -> Field:
	def parse(value: Any) -> bool:
		if not isinstance(value, bool):
			raise InvalidRequest("field_type")
		return value

	return Field(parse, required=True)


@ai_method(
	roles=(sessions.AI_TRUSTED_RUNTIME,),
	methods=("POST",),
	fields={"ticket_id": text(1, 140), "live": _boolean()},
	keyed=True,
	session=sessions.REQUIRED,
	runtime_only=True,
)
def set_call_live(ticket_id: str, live: bool) -> Outcome:
	"""Set or clear ``acc_call_live`` on a ticket of this session (keyed; a ticket outside the session is
	refused as ``ticket_out_of_scope``, identically for a missing one)."""
	req = current_request()
	if req is None or not req.session_id:
		raise InternalError("session_not_bound")  # unreachable: session=REQUIRED binds or refuses
	session_id = req.session_id
	if not _ticket_in_session(session_id, ticket_id):
		raise PolicyRefused("ticket_out_of_scope")

	def execute(op: Any) -> journal.DomainResult:
		previous = frappe.db.get_value(TICKET, ticket_id, "acc_call_live") or 0
		with ticket_guard.ai_ticket_write():
			frappe.db.set_value(
				TICKET,
				ticket_id,
				{
					"acc_call_live": 1 if live else 0,
					"acc_call_live_since": now_datetime() if live else None,
					"ai_last_operation": op.name,  # names the call session that owns the flag (clear_stale_live)
				},
				update_modified=False,
			)
		from ai_call_center import handoff  # local: handoff imports api.ticket (module cycle)

		epoch = handoff.escalation_number(session_id, ticket_id)
		handoff.publish_call_state(ticket_id, epoch)  # notifications.md §5: the Desk form ping
		return journal.DomainResult(
			data={"ticket_id": ticket_id, "live": bool(live)},
			target_doctype=TICKET,
			target_name=ticket_id,
			allowed_diff={"acc_call_live": [int(previous), 1 if live else 0]},
		)

	return journal.run_keyed(
		kind=LIVE_KIND,
		payload={"ticket_id": ticket_id, "live": live},
		execute=execute,
		target=(TICKET, ticket_id),
		events=LIVE_EVENTS,
	)


def clear_stale_live() -> int:
	"""Scheduled every 5 minutes: clear ``acc_call_live`` where the flag is older than :data:`STALE_AFTER` or the
	call session that set it has ended. One ``AI Action Log`` row per clear (names and counts only).
	Returns the number of tickets cleared."""
	cutoff = now_datetime() - STALE_AFTER
	cleared = 0
	for row in frappe.get_all(
		TICKET,
		filters={"acc_call_live": 1},
		fields=["name", "acc_call_live_since", "ai_last_operation"],
	):
		owner = frappe.db.get_value("AI Operation", row.ai_last_operation, "session_id") if row.ai_last_operation else None
		stale = not row.acc_call_live_since or row.acc_call_live_since < cutoff
		ended = not owner or not sessions.session_is_active(str(owner))
		if not (stale or ended):
			continue
		with ticket_guard.ai_ticket_write():
			frappe.db.set_value(
				TICKET, row.name, {"acc_call_live": 0, "acc_call_live_since": None}, update_modified=False
			)
		log_action(
			action=LIVE_KIND,
			result_code="ok",
			outcome="success",
			reason=LIVE_STALE_REASON,
			target_doctype=TICKET,
			target_name=row.name,
			allowed_diff={"acc_call_live": [1, 0]},
		)
		cleared += 1
	return cleared
