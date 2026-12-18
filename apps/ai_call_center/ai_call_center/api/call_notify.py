"""``call_notify.renotify`` and ``call_notify.mark_unanswered`` (notifications.md §3-§4; desk-methods.md §4).

Both are trusted-runtime methods (``AI Trusted Runtime``, bound ``X-AI-Session`` this runtime started), keyed,
and scoped to a ticket that a committed AI Operation of the same session targets (``calls._ticket_in_session``;
any other ticket is 403 ``policy_refused`` ``ticket_out_of_scope``). The escalation they act on is the latest
committed ``ticket.escalate`` of the session against that ticket, so the Notification Log rows they change are
the rows of that one escalation (the dedupe key in ``email_header``), never another call's.

* ``renotify``: at T30 an unanswered-yet escalation is re-announced. Existing rows are set back to unread and
  every eligible recipient gets the ``waiting`` event again; a recipient who became eligible gets one new row.
  Skipped (``notified`` 0) while someone holds a live grant for the ticket (somebody is admitting).
* ``mark_unanswered``: the escalation ended without a completed admission. Every row of the escalation gets the
  missed-call subject and is set unread, and each recipient gets an ``unanswered`` event that dismisses the
  open toasts. ``reason`` is ``unanswered`` or ``guest_left``.
"""

from __future__ import annotations

from typing import Any

import frappe

from ai_call_center import handoff, journal, sessions
from ai_call_center.api.calls import TICKET, _ticket_in_session
from ai_call_center.api.ticket import choice
from ai_call_center.boundary import InternalError, Outcome, PolicyRefused, ai_method, current_request, text

RENOTIFY_KIND = "call_notify.renotify"
UNANSWERED_KIND = "call_notify.unanswered"
UNANSWERED_REASONS = tuple(handoff.UNANSWERED_SUBJECT)  # ("unanswered", "guest_left")
EVENTS: tuple[str, ...] = ()  # no §4 event: notifications are Desk rows and realtime pings


def _bound_session() -> str:
	req = current_request()
	if req is None or not req.session_id:
		raise InternalError("session_not_bound")  # unreachable: session=REQUIRED binds or refuses
	return str(req.session_id)


def _scoped_escalation(session_id: str, ticket_id: str) -> str:
	"""The latest committed ``ticket.escalate`` of this session against ``ticket_id``: refused as one identical
	``ticket_out_of_scope`` when the ticket is not of this session or the call never escalated it."""
	if not _ticket_in_session(session_id, ticket_id):
		raise PolicyRefused("ticket_out_of_scope")
	rows = frappe.get_all(
		"AI Operation",
		filters={
			"kind": "ticket.escalate",
			"session_id": session_id,
			"target_doctype": TICKET,
			"target_name": ticket_id,
			"status": "committed",
		},
		fields=["name"],
		order_by="creation desc, name desc",
		limit=1,
	)
	if not rows:
		raise PolicyRefused("ticket_out_of_scope")
	return str(rows[0].name)


@ai_method(
	roles=(sessions.AI_TRUSTED_RUNTIME,),
	methods=("POST",),
	fields={"ticket_id": text(1, 140)},
	keyed=True,
	session=sessions.REQUIRED,
	runtime_only=True,
)
def renotify(ticket_id: str) -> Outcome:
	"""Re-announce the waiting escalation to every eligible recipient (keyed; once per escalation)."""
	session_id = _bound_session()
	escalation = _scoped_escalation(session_id, ticket_id)

	def execute(_op: Any) -> journal.DomainResult:
		handoff.lock_session(session_id)  # notifications.md §2: row reads and writes run under the call's lock
		admitting = any(grant.ticket == ticket_id for grant in handoff.pending_grants(session_id))
		recipients = handoff.escalation_recipients(ticket_id)
		key = handoff.escalation_key(session_id, escalation)
		notified = 0
		if not admitting:
			existing = handoff.escalation_logs(ticket_id, key)
			for row in existing:
				frappe.db.set_value(handoff.NOTIFICATION_LOG, row["name"], "read", 0)
			known = {row["for_user"] for row in existing}
			for user in recipients:
				if user not in known:
					handoff.insert_notice(user, ticket_id, key)
			notified = len(recipients)
			epoch = handoff.escalation_number(session_id, ticket_id)
			handoff.publish_status(ticket_id, handoff.STATUS_WAITING, recipients, epoch)
		return journal.DomainResult(
			data={"ticket_id": ticket_id, "notified": notified, "admitting": admitting},
			target_doctype=TICKET,
			target_name=ticket_id,
			allowed_diff={"notified": [None, notified]},
		)

	return journal.run_keyed(
		kind=RENOTIFY_KIND,
		payload={"ticket_id": ticket_id},
		execute=execute,
		target=(TICKET, ticket_id),
		events=EVENTS,
	)


@ai_method(
	roles=(sessions.AI_TRUSTED_RUNTIME,),
	methods=("POST",),
	fields={"ticket_id": text(1, 140), "reason": choice(UNANSWERED_REASONS)},
	keyed=True,
	session=sessions.REQUIRED,
	runtime_only=True,
)
def mark_unanswered(ticket_id: str, reason: str) -> Outcome:
	"""Mark the escalation unanswered: every row of this escalation gets the missed-call subject and is unread;
	each recipient's open toast is dismissed by an ``unanswered`` event (keyed; once per escalation)."""
	session_id = _bound_session()
	escalation = _scoped_escalation(session_id, ticket_id)

	def execute(_op: Any) -> journal.DomainResult:
		key = handoff.escalation_key(session_id, escalation)
		rows = handoff.escalation_logs(ticket_id, key)
		subject = handoff.UNANSWERED_SUBJECT[reason].format(ticket=ticket_id)
		for row in rows:
			frappe.db.set_value(handoff.NOTIFICATION_LOG, row["name"], {"subject": subject, "read": 0})
		users = sorted({row["for_user"] for row in rows})
		epoch = handoff.escalation_number(session_id, ticket_id)
		handoff.publish_status(ticket_id, handoff.STATUS_UNANSWERED, users, epoch)
		return journal.DomainResult(
			data={"ticket_id": ticket_id, "updated": len(rows), "reason": reason},
			target_doctype=TICKET,
			target_name=ticket_id,
			allowed_diff={"notifications_updated": [None, len(rows)], "reason": [None, reason]},
		)

	return journal.run_keyed(
		kind=UNANSWERED_KIND,
		payload={"ticket_id": ticket_id, "reason": reason},
		execute=execute,
		target=(TICKET, ticket_id),
		events=EVENTS,
	)
