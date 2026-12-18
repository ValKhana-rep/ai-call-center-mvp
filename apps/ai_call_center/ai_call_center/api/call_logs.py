"""``calls.start_call_log`` and ``calls.end_call_log`` (S1-7; contract ``acc-receptionist/1``, call-logs.md).

The Twilio pattern of the pinned Telephony and CRM sources, one logical call per AI Session:

* At connect (``start_call_log``, keyed ``start-<call_key>``) the native ``TP Call Log`` and the native
  ``CRM Call Log`` are created as ``In Progress``, inside :func:`boundary.trusted_write`, and committed before the
  method returns (the Twilio pattern commits at connect, before any later callback).
* At the true end (``end_call_log``, keyed ``end-<call_key>``) both rows are finalised once: status, end time,
  full duration (connect to end, staff segment and holds included) and, when staff joined, the receiver.
  The end is monotonic: a second end under another key is ``call_already_ended``.
* The call key is the room name, which is the session's ``external_session_ref``. The row names are
  ``AI-CALL-<session_id>`` (TP) and ``AI-CRM-CALL-<session_id>`` (CRM), so retries and recovery add no second row.
* ``CRM Call Log`` from/to are the placeholder ``0``: both fields are Phone-validated and a web call has no number.
  Neither log links a CRM Lead, neither looks a Contact up by number, and CRM links to a Deal only through the
  session's verified Contact. ``recording_url`` stays empty by design, and no content (chat, transcript, number,
  e-mail) is stored on either row. The CALL-01 summary comment is written as before.
* A lost start is repaired by the end: rows that do not exist are created with the connect time from the request
  (``started_at`` is then required).
* Ticket timeline fallback (call-logs.md §4): until the TP row's Dynamic Link visibility on the ticket is
  proven in Desk and the SPA, a linked ticket also gets one content-free ``Info`` note naming the call log
  (:func:`timeline_pointer`).
* Flow (A-7): no call-log field reaches a Flow result. ``events.py`` uses an allowlist
  (``ENTITY_ID_PASS_THROUGH``, only ``HD Ticket``) and hashes every other entity type, which meets A-7's
  deny-list intent.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import get_datetime, get_system_timezone

from ai_call_center import call_redaction, journal, sessions
from ai_call_center.api import calls
from ai_call_center.api.session import choice
from ai_call_center.boundary import (
	InternalError,
	InvalidRequest,
	Outcome,
	PolicyRefused,
	ai_method,
	current_request,
	text,
	trusted_write,
)

START_KIND = "calls.start_call_log"
END_KIND = "calls.end_call_log"
EVENTS: tuple[str, ...] = ()  # lifecycle events go to calls.record_call_event, never to this module
CALL_LOG = calls.CALL_LOG  # native Telephony TP Call Log (autoname field:id)
CRM_CALL_LOG = "CRM Call Log"  # native CRM Call Log (crm_call_log.json, autoname field:id)
TP_PREFIX = calls.CALL_ID_PREFIX  # AI-CALL-
CRM_PREFIX = "AI-CRM-CALL-"
PLACEHOLDER_NUMBER = "0"  # both CRM number fields are Phone-validated: a label fails, a web call has no number
DIRECTIONS: dict[str, str] = {"inbound": "Incoming"}  # never Outgoing: CRM credits a reply on Outgoing + Completed
END_STATUSES: dict[str, str] = {"Completed": "Completed", "Failed": "Failed"}
IN_PROGRESS = "In Progress"
MEDIUM = calls.MEDIUM
CONTACT = "Contact"
TICKET = "HD Ticket"
CRM_DEAL = "CRM Deal"
CRM_CONTACTS = "CRM Contacts"  # the CRM Deal child table that lists its contacts (contact, is_primary)
GRANT = "AI Handoff Grant"
GRANT_CONSUMED = "consumed"  # set only by handoff.complete: the staff user joined through this session
RECEIVER_NOT_ADMITTED = "receiver_not_admitted"
CALL_ALREADY_LOGGED = "call_already_logged"
CALL_ALREADY_ENDED = "call_already_ended"


def tp_name(session_id: str) -> str:
	return f"{TP_PREFIX}{session_id}"


def timeline_pointer(call_log_id: str) -> str:
	"""The content-free ticket timeline note that names the call log (call-logs.md §4 fallback)."""
	return f"AI call log {call_log_id} recorded for this call."


def crm_name(session_id: str) -> str:
	return f"{CRM_PREFIX}{session_id}"


def _call_key(session_id: str) -> str:
	"""The call key: the session's external reference, the room name ``acc-call-<ulid>``."""
	key = frappe.db.get_value(sessions.SESSION_DOCTYPE, session_id, "external_session_ref")
	if not key:
		raise InternalError("call_key_missing")
	return str(key)


def _require_idempotency(verb: str, call_key: str) -> None:
	"""The Idempotency-Key is the call's own form, ``start-<call_key>`` or ``end-<call_key>``."""
	if journal.idempotency_key_from_request() != f"{verb}-{call_key}":
		raise InvalidRequest("idempotency_key_mismatch")


def _existing_contact(session_id: str) -> str | None:
	"""The session's verified Contact (server-side binding, never request input), if it still exists."""
	contact = frappe.db.get_value(sessions.SESSION_DOCTYPE, session_id, "verified_contact")
	return contact if contact and frappe.db.exists(CONTACT, contact) else None


def _admitted(session_id: str, staff_user: str) -> bool:
	"""A staff user is the receiver only if a grant of this session was consumed for that user (handoff.complete)."""
	return bool(
		frappe.db.exists(
			GRANT, {"session": session_id, "staff_user": staff_user, "status": GRANT_CONSUMED}
		)
	)


def _single_deal(contact: str | None) -> str | None:
	"""The CRM Deal to reference: only when exactly one Deal lists the verified Contact. Never by phone or e-mail."""
	if not contact:
		return None
	deals = set(
		frappe.get_all(CRM_CONTACTS, filters={"parenttype": CRM_DEAL, "contact": contact}, pluck="parent")
	)
	return deals.pop() if len(deals) == 1 else None


def _link_rows(contact: str | None, ticket_id: str | None) -> list[dict[str, str]]:
	rows: list[dict[str, str]] = []
	if contact:
		rows.append({"link_doctype": CONTACT, "link_name": contact})
	if ticket_id:
		rows.append({"link_doctype": TICKET, "link_name": ticket_id})
	return rows


def _from_site(naive: Any) -> datetime:
	"""Telephony's and CRM's Datetime fields hold naive site-local time (as ``calls._site_time`` writes them)."""
	moment = get_datetime(naive)
	return moment.replace(tzinfo=ZoneInfo(get_system_timezone())).astimezone(UTC)


def _tp_values(
	session_id: str, site_start: datetime, contact: str | None, runtime_user: str
) -> dict[str, Any]:
	return {
		"doctype": CALL_LOG,
		"id": tp_name(session_id),
		"telephony_medium": "Manual",
		"type": "Incoming",
		"status": IN_PROGRESS,
		"from": calls.CALLER_SIDE,
		"to": calls.AI_SIDE,
		"receiver": runtime_user,
		"caller": None,
		"medium": MEDIUM,
		"start_time": site_start,
		"links": _link_rows(contact, None),
	}


def _crm_values(
	session_id: str, site_start: datetime, contact: str | None, runtime_user: str
) -> dict[str, Any]:
	return {
		"doctype": CRM_CALL_LOG,
		"id": crm_name(session_id),
		"telephony_medium": "Manual",
		"type": "Incoming",
		"status": IN_PROGRESS,
		"from": PLACEHOLDER_NUMBER,
		"to": PLACEHOLDER_NUMBER,
		"receiver": runtime_user,
		"caller": None,
		"medium": MEDIUM,
		"start_time": site_start,
		"links": _link_rows(contact, None),
	}


def _insert_missing(
	session_id: str, *, site_start: datetime, contact: str | None, runtime_user: str
) -> None:
	"""Insert each row that does not exist yet, inside trusted_write (the caller decides the commit)."""
	with trusted_write():
		if not frappe.db.exists(CALL_LOG, tp_name(session_id)):
			frappe.get_doc(_tp_values(session_id, site_start, contact, runtime_user)).insert(
				ignore_permissions=True
			)
		if not frappe.db.exists(CRM_CALL_LOG, crm_name(session_id)):
			frappe.get_doc(_crm_values(session_id, site_start, contact, runtime_user)).insert(
				ignore_permissions=True
			)


def _finalize(doctype: str, name: str, values: dict[str, Any], links: list[dict[str, str]]) -> None:
	"""Save the final fields and the new links. One retry on a timestamp race, then ``db_set`` of the scalar fields."""
	for _attempt in range(2):
		doc = frappe.get_doc(doctype, name)
		doc.update(values)
		for link in links:
			if not any(
				row.link_doctype == link["link_doctype"] and row.link_name == link["link_name"]
				for row in doc.links
			):
				doc.append("links", link)
		try:
			with trusted_write():
				doc.save(ignore_permissions=True)
			return
		except frappe.TimestampMismatchError:
			frappe.clear_messages()
	with trusted_write():
		frappe.db.set_value(doctype, name, values, update_modified=False)


def _comment(doctype: str, name: str, content: str) -> None:
	frappe.get_doc(
		{
			"doctype": "Comment",
			"comment_type": "Info",
			"reference_doctype": doctype,
			"reference_name": name,
			"content": content,
		}
	).insert(ignore_permissions=True)


def write_start(
	session_id: str, started_at: datetime, *, runtime_user: str
) -> journal.DomainResult:
	"""Create both rows at connect (In Progress) and commit them. A row that exists already is ``call_already_logged``."""
	if frappe.db.exists(CALL_LOG, tp_name(session_id)) or frappe.db.exists(
		CRM_CALL_LOG, crm_name(session_id)
	):
		raise PolicyRefused(CALL_ALREADY_LOGGED)
	contact = _existing_contact(session_id)
	try:
		_insert_missing(
			session_id,
			site_start=calls._site_time(started_at),
			contact=contact,
			runtime_user=runtime_user,
		)
	except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
		frappe.clear_messages()
		raise PolicyRefused(CALL_ALREADY_LOGGED) from None
	return journal.DomainResult(
		data={"call_log_id": tp_name(session_id), "crm_call_log_id": crm_name(session_id)},
		target_doctype=CALL_LOG,
		target_name=tp_name(session_id),
		# Names of what changed only: never a number, a name or a transcript.
		allowed_diff={
			"tp_call_log": [None, tp_name(session_id)],
			"crm_call_log": [None, crm_name(session_id)],
			"linked_doctypes": ["Contact"] if contact else [],
		},
	)


def write_end(
	session_id: str,
	*,
	ended_at: datetime,
	status: str,
	outcome: str,
	redacted: str,
	redactions: int,
	ticket_id: str | None,
	staff_user: str | None,
	started_at: datetime | None,
) -> journal.DomainResult:
	"""Finalise both rows once. Every refusal is checked before the first write of this method."""
	tp_id, crm_id = tp_name(session_id), crm_name(session_id)
	tp_exists = bool(frappe.db.exists(CALL_LOG, tp_id))
	crm_exists = bool(frappe.db.exists(CRM_CALL_LOG, crm_id))
	if tp_exists:
		tp_row = frappe.db.get_value(CALL_LOG, tp_id, ["status", "start_time"], as_dict=True)
		if tp_row.status != IN_PROGRESS:
			raise PolicyRefused(CALL_ALREADY_ENDED)
		if not tp_row.start_time:
			raise InternalError("start_time_missing")
		connect = _from_site(tp_row.start_time)
	else:
		if started_at is None:
			# a lost start is repaired only with its connect time
			raise InvalidRequest("started_at_required")
		connect = started_at
	calls._check_interval(connect, ended_at)
	if staff_user and not _admitted(session_id, staff_user):
		raise PolicyRefused(RECEIVER_NOT_ADMITTED)
	if ticket_id is not None and not calls._ticket_in_session(session_id, ticket_id):
		raise PolicyRefused("ticket_out_of_scope")
	contact = _existing_contact(session_id)
	links = _link_rows(contact, ticket_id)
	if not (tp_exists and crm_exists):
		_insert_missing(
			session_id,
			site_start=calls._site_time(connect),
			contact=contact,
			runtime_user=frappe.session.user,
		)
	site_end = calls._site_time(ended_at)
	duration = int((ended_at - connect).total_seconds())
	deal = _single_deal(contact)
	common: dict[str, Any] = {"status": status, "end_time": site_end, "duration": duration}
	if staff_user:
		common["receiver"] = staff_user  # the staff user who joined (call-logs.md §4), on both rows
	_finalize(CALL_LOG, tp_id, common, links)
	_finalize(
		CRM_CALL_LOG,
		crm_id,
		{**common, "reference_doctype": CRM_DEAL if deal else None, "reference_docname": deal},
		links,
	)
	# CALL-01 summary: the same fixed structured comment on the TP row and on every link (Contact, ticket).
	content = calls.summary_content(tp_id, outcome, redacted)
	targets = ((CALL_LOG, tp_id), *((link["link_doctype"], link["link_name"]) for link in links))
	for doctype, name in targets:
		_comment(doctype, name, content)
	if ticket_id:
		# Ticket timeline fallback (call-logs.md §4): content-free, names the call log only.
		_comment(TICKET, ticket_id, timeline_pointer(tp_id))
	return journal.DomainResult(
		data={"call_log_id": tp_id, "crm_call_log_id": crm_id, "status": status},
		target_doctype=CALL_LOG,
		target_name=tp_id,
		allowed_diff={
			"tp_call_log": [IN_PROGRESS, status],
			"crm_call_log": [IN_PROGRESS, status],
			"linked_doctypes": [link["link_doctype"] for link in links],
			"receiver_changed": bool(staff_user),
			"summary_redactions": redactions,
		},
	)


@ai_method(
	roles=(sessions.AI_TRUSTED_RUNTIME,),
	methods=("POST",),
	fields={"direction": choice(DIRECTIONS), "started_at": calls._timestamp()},
	keyed=True,
	session=sessions.REQUIRED,
	runtime_only=True,
)
def start_call_log(direction: str, started_at: datetime) -> Outcome:
	"""Create this call's TP Call Log and CRM Call Log at connect (``In Progress``; keyed ``start-<call_key>``)."""
	req = current_request()
	if req is None or not req.session_id:
		raise InternalError("session_not_bound")  # unreachable: session=REQUIRED binds or refuses
	session_id = req.session_id
	_require_idempotency("start", _call_key(session_id))
	runtime_user = frappe.session.user
	outcome = journal.run_keyed(
		kind=START_KIND,
		payload={"direction": direction, "started_at": started_at.isoformat()},
		target=(CALL_LOG, tp_name(session_id)),
		execute=lambda _op: write_start(session_id, started_at, runtime_user=runtime_user),
		events=EVENTS,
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
		"status": choice(END_STATUSES),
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
	_require_idempotency("end", _call_key(session_id))
	# Redacted before it is fingerprinted, as calls.log_call does: the journal never holds the raw text.
	redacted, redactions = call_redaction.redact(summary)
	return journal.run_keyed(
		kind=END_KIND,
		payload={
			"ended_at": ended_at.isoformat(),
			"status": status,
			"outcome": outcome,
			"summary": redacted,
			"ticket_id": ticket_id,
			"staff_user": staff_user,
			"started_at": started_at.isoformat() if started_at else None,
		},
		target=(CALL_LOG, tp_name(session_id)),
		execute=lambda _op: write_end(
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
		events=EVENTS,
	)
