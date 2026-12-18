"""``call_notify.renotify`` and ``call_notify.mark_unanswered`` (notifications.md §3-§4; desk-methods.md §4).

Both are trusted-runtime methods (``AI Trusted Runtime``, bound ``X-AI-Session`` this runtime started), keyed,
and scoped to a ticket that a committed AI Operation of the same session targets (``calls._ticket_in_session``;
any other ticket is 403 ``policy_refused`` ``ticket_out_of_scope``). Both act on ONE escalation, named by its
number ``n`` and the session's call key (``<call_key>:<n>``), so a late retry of an earlier escalation never
touches a newer one (Sol rounds 8-9).

* ``renotify``: at T30 an unanswered-yet escalation is re-announced, under the ticket lock, only while
  ``handoff.join_eligible`` holds for ``(call_key, n)``; otherwise a committed no-op ``not_live`` with no row change
  and no ping. Existing rows are set back to unread and every eligible recipient gets the ``waiting`` event again
  with the request's ``epoch``; a recipient who became eligible gets one new row. Skipped while someone holds a
  pending grant of this escalation (somebody is admitting).
* ``mark_unanswered``: the escalation ended without a completed admission. Every row of THIS escalation gets the
  missed-call subject and is set unread, and each recipient gets an ``unanswered`` event (with ``call_key`` and
  ``n``) that dismisses the matching open toasts. ``reason`` is ``unanswered`` or ``guest_left``.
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


def _in_scope(session_id: str, ticket_id: str) -> None:
	"""The ticket must be one this call's committed AI operations target, else one identical refusal."""
	if not _ticket_in_session(session_id, ticket_id):
		raise PolicyRefused("ticket_out_of_scope")


@ai_method(
	roles=(sessions.AI_TRUSTED_RUNTIME,),
	methods=("POST",),
	fields={
		"ticket_id": text(1, 140),
		"n": handoff.escalation_index(),
		"epoch": handoff.integer_field(1, 1_000_000),
	},
	keyed=True,
	session=sessions.REQUIRED,
	runtime_only=True,
)
def renotify(ticket_id: str, n: int, epoch: int) -> Outcome:
	"""Re-announce escalation ``n`` to every eligible recipient (keyed; once per escalation)."""
	session_id = _bound_session()
	_in_scope(session_id, ticket_id)
	call_key = handoff.call_key_of(session_id)

	def execute(_op: Any) -> journal.DomainResult:
		handoff.lock_session(session_id)  # notifications.md §2: row reads and writes run under the call's lock
		handoff.lock_ticket_row(ticket_id)
		if not handoff.join_eligible(ticket_id, call_key, n):
			# notifications.md §3: a committed no-op, no row change and no ping
			return journal.DomainResult(
				data={"ticket_id": ticket_id, "notified": 0, "changed": False, "reason": "not_live"},
				target_doctype=TICKET,
				target_name=ticket_id,
				allowed_diff={"notified": [None, 0]},
			)
		admitting = any(
			grant.ticket == ticket_id and grant.call_key == call_key and grant.escalation == n
			for grant in handoff.pending_grants(session_id)
		)
		recipients = handoff.escalation_recipients(ticket_id)
		key = handoff.escalation_key(call_key, n)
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
			handoff.publish_status(ticket_id, handoff.STATUS_WAITING, recipients, epoch, call_key, n)
		return journal.DomainResult(
			data={"ticket_id": ticket_id, "notified": notified, "admitting": admitting, "changed": True},
			target_doctype=TICKET,
			target_name=ticket_id,
			allowed_diff={"notified": [None, notified]},
		)

	return journal.run_keyed(
		kind=RENOTIFY_KIND,
		payload={"ticket_id": ticket_id, "n": n, "epoch": epoch},
		execute=execute,
		target=(TICKET, ticket_id),
		events=EVENTS,
	)


@ai_method(
	roles=(sessions.AI_TRUSTED_RUNTIME,),
	methods=("POST",),
	fields={
		"ticket_id": text(1, 140),
		"reason": choice(UNANSWERED_REASONS),
		"n": handoff.integer_field(1, 1_000_000, required=False),
	},
	keyed=True,
	session=sessions.REQUIRED,
	runtime_only=True,
)
def mark_unanswered(ticket_id: str, reason: str, n: int | None = None) -> Outcome:
	"""Mark escalation ``n`` unanswered: its rows get the missed-call subject and are unread; each recipient's
	open toast is dismissed by an ``unanswered`` event carrying ``call_key`` and ``n`` (keyed; once per escalation).
	``n`` defaults to the call's latest committed escalation (its live-transfer count). Changes no ticket field."""
	session_id = _bound_session()
	_in_scope(session_id, ticket_id)
	call_key = handoff.call_key_of(session_id)
	latest = handoff.escalation_number(session_id)  # the call's latest committed live transfer (any ticket of the call)
	number = latest if n is None else n
	if not 1 <= number <= latest:
		raise PolicyRefused("ticket_out_of_scope")  # an escalation this call never made on this ticket

	def execute(_op: Any) -> journal.DomainResult:
		handoff.lock_session(session_id)
		handoff.lock_ticket_row(ticket_id)
		key = handoff.escalation_key(call_key, number)
		rows = handoff.escalation_logs(ticket_id, key)
		subject = handoff.UNANSWERED_SUBJECT[reason].format(ticket=ticket_id)
		for row in rows:
			frappe.db.set_value(handoff.NOTIFICATION_LOG, row["name"], {"subject": subject, "read": 0})
		users = sorted({row["for_user"] for row in rows})
		handoff.publish_status(ticket_id, handoff.STATUS_UNANSWERED, users, latest, call_key, number)
		return journal.DomainResult(
			data={"ticket_id": ticket_id, "updated": len(rows), "reason": reason, "n": number},
			target_doctype=TICKET,
			target_name=ticket_id,
			allowed_diff={"notifications_updated": [None, len(rows)], "reason": [None, reason]},
		)

	return journal.run_keyed(
		kind=UNANSWERED_KIND,
		payload={"ticket_id": ticket_id, "reason": reason, "n": number},
		execute=execute,
		target=(TICKET, ticket_id),
		events=EVENTS,
	)
