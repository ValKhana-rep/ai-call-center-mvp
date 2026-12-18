"""``handoff.*`` (HANDOFF-01; docs/12 §1.10): minimal browser human handoff, server side.

* ``request_grant`` - a STAFF user (their own Frappe session, role ``Agent``/``Agent Manager``) asks to
  take a call; the server decides whether THIS user may join THIS call and, if so, issues a short-lived
  single-use grant. Unkeyed; no ``AI Session`` binding (staff hold none).
* ``list_pending``, ``validate`` - the trusted runtime (``AI Trusted Runtime``, bound ``X-AI-Session``)
  learns who is waiting and, when a staff member presents the grant secret, who that is. Neither consumes.
* ``complete`` - the trusted runtime reports that the human has actually connected; the ONLY place
  ``HD Ticket.ai_handoff_status`` becomes ``transferred``. Keyed (kind ``handoff.complete``), no §4 event.

Every refusal is a boundary error: rolled back with the request and audited once, durably, by
``after_request`` (docs/12 §1.2). The grant token is only ever in the staff response and in the runtime's
request bodies (field names ``handoff_token`` are masked by Frappe's native key mask, S12); it is never
stored, audited or journaled in clear (the journal fingerprint stores a hash). A ``handoff_token`` in the URL
query string is refused (400 ``invalid_request``, never echoed; ``ai_method(body_only=...)``): Frappe merges
the query string into the form, and the ingress access log records URLs.
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe.utils import now_datetime

from ai_call_center import handoff, journal, sessions, ticket_guard
from ai_call_center.api.calls import _ticket_in_session
from ai_call_center.api.kb import rfc3339
from ai_call_center.api.ticket import _assign_callback, choice
from ai_call_center.boundary import (
	Forbidden,
	InternalError,
	NotFound,
	Outcome,
	PolicyRefused,
	ai_method,
	current_request,
	log_action,
	text,
)
from ai_call_center.sessions import AI_TRUSTED_RUNTIME

TICKET = "HD Ticket"
KIND_COMPLETE = "handoff.complete"
EVENTS_COMPLETE: tuple[str, ...] = ()  # owner decision 2026-12-01: no separate completion event


def _bound_session() -> str:
	req = current_request()
	if req is None or not req.session_id:
		raise InternalError("session_not_bound")  # unreachable: session=REQUIRED binds or refuses
	return str(req.session_id)


@ai_method(
	roles=handoff.STAFF_ROLES,
	methods=("POST",),
	fields={"ticket_id": text(1, 140)},
)
def request_grant(ticket_id: str) -> dict[str, Any]:
	"""Issue a grant for the calling staff user to join the call behind ``ticket_id``'s pending handoff.

	A ticket the user cannot natively write, a missing ticket, a ticket without a pending handoff and an
	ended or expired AI session are one identical 404 ``not_found`` (the audited reason differs, the
	response never does); a caller who is not an eligible Helpdesk agent is 403 ``forbidden``."""
	req = current_request()
	user = frappe.session.user
	if handoff.staff_refusal(user, fresh=False):
		raise Forbidden(handoff.STAFF_NOT_AUTHORIZED)
	if not handoff.ticket_permitted(user, ticket_id):
		raise NotFound("ticket_not_visible")
	pending = handoff.pending_handoff(ticket_id)
	if pending is None:
		raise NotFound(handoff.NO_PENDING_HANDOFF)
	session_id, escalation_operation, request_type = pending
	if not sessions.session_is_active(session_id):
		raise NotFound("session_not_active")
	if request_type not in handoff.LIVE_TRANSFER_TYPES:
		raise PolicyRefused(handoff.NOT_LIVE_TRANSFER)  # callback/message/transfer_simulated: no grant, no join
	grant, handoff_token = handoff.issue(
		session_id=session_id, ticket=ticket_id, escalation_operation=escalation_operation
	)
	log_action(
		action=req.method if req else "",
		role=req.role if req else "",
		result_code="ok",
		outcome="success",
		reason="grant_issued",
		target_doctype=TICKET,
		target_name=ticket_id,
		correlation_id=req.correlation_id if req else None,
		# Names and times only: never the token.
		allowed_diff={"grant": [None, grant.name], "expires_at": rfc3339(grant.expires_at)},
	)
	return {
		"grant_id": grant.name,
		"ticket_id": ticket_id,
		"handoff_token": handoff_token,
		"expires_at": rfc3339(grant.expires_at),
	}


@ai_method(
	roles=handoff.STAFF_ROLES,
	methods=("POST",),
	fields={"ticket_id": text(1, 140), "grant_id": text(1, 140)},
)
def release(ticket_id: str, grant_id: str) -> dict[str, Any]:
	"""Revoke the ONE pending grant ``grant_id`` (as returned by ``request_grant``) that the calling staff user
	holds for ``ticket_id`` (they left or declined), so another eligible staff user can claim the call. Bound to
	that grant, not to the user and ticket: a late release from one browser tab cannot revoke the newer grant
	the same user holds in another tab. A superseded, consumed, expired-and-revoked or foreign grant is a
	no-op (``released`` 0, audited ``nothing_to_release``). Same gates as ``request_grant``: a caller who is
	not an eligible agent is 403; a ticket they cannot see is one 404. Never affects the AI or another user's grant."""
	req = current_request()
	user = frappe.session.user
	if handoff.staff_refusal(user, fresh=False):
		raise Forbidden(handoff.STAFF_NOT_AUTHORIZED)
	if not handoff.ticket_permitted(user, ticket_id):
		raise NotFound("ticket_not_visible")
	revoked = handoff.release(ticket_id, grant_id)
	log_action(
		action=req.method if req else "",
		role=req.role if req else "",
		result_code="ok",
		outcome="success",
		reason="grant_released" if revoked else "nothing_to_release",
		target_doctype=TICKET,
		target_name=ticket_id,
		correlation_id=req.correlation_id if req else None,
		allowed_diff={"grants_revoked": [None, revoked]},
	)
	return {"ticket_id": ticket_id, "released": revoked}


@ai_method(
	roles=(AI_TRUSTED_RUNTIME,),
	methods=("GET",),
	session=sessions.REQUIRED,
	runtime_only=True,  # the runtime that started the session alone (boundary.authorize, owner_only binding)
)
def list_pending() -> dict[str, Any]:
	"""Grants waiting in the bound session (no secrets): who asked to join, for which ticket, until when."""
	session_id = _bound_session()
	items = [
		{
			"grant_id": grant.name,
			"ticket_id": grant.ticket,
			"staff_user": grant.staff_user,
			"display_name": handoff.display_name(grant.staff_user),
			"expires_at": rfc3339(grant.expires_at),
		}
		for grant in handoff.pending_grants(session_id)
	]
	return {"items": items, "as_of": rfc3339(now_datetime())}


@ai_method(
	roles=(AI_TRUSTED_RUNTIME,),
	methods=("POST",),
	fields={"handoff_token": text(1, handoff.TOKEN_MAX)},
	body_only=("handoff_token",),  # never in the URL (ingress access log)
	session=sessions.REQUIRED,
	runtime_only=True,  # the runtime that started the session alone (boundary.authorize, owner_only binding)
)
def validate(handoff_token: str) -> dict[str, Any]:
	"""NON-consuming check of a presented grant: the identity the worker must admit to the room.

	Re-checks everything ``complete`` checks (except the participant), so the worker never mints a LiveKit
	token for a revoked staff user, an expired grant or a handoff that is no longer pending. It writes
	nothing but one audit row; the grant stays pending until ``complete``."""
	session_id = _bound_session()
	grant = handoff.find(handoff_token)
	handoff.check(grant, session_id)
	assert grant is not None  # check() refuses None
	req = current_request()
	log_action(
		action=req.method if req else "",
		role=req.role if req else "",
		result_code="ok",
		outcome="success",
		reason="grant_validated",
		target_doctype=TICKET,
		target_name=grant.ticket,
		correlation_id=req.correlation_id if req else None,
		allowed_diff={"grant": [None, grant.name]},
	)
	return {
		"grant_id": grant.name,
		"ticket_id": grant.ticket,
		"staff_user": grant.staff_user,
		"display_name": handoff.display_name(grant.staff_user),
		"expires_at": rfc3339(grant.expires_at),
	}


@ai_method(
	roles=(AI_TRUSTED_RUNTIME,),
	methods=("POST",),
	fields={"handoff_token": text(1, handoff.TOKEN_MAX), "participant_identity": text(1, 140)},
	body_only=("handoff_token",),  # never in the URL (ingress access log)
	keyed=True,
	session=sessions.REQUIRED,
	runtime_only=True,  # the runtime that started the session alone (boundary.authorize, owner_only binding)
)
def complete(handoff_token: str, participant_identity: str) -> Outcome:
	"""Redeem a grant once the human is in the room: ``handoff_status`` becomes ``transferred``.

	``participant_identity`` is the room identity the runtime asserts for the joined human; it must equal
	the grant's staff user (the identity ``validate`` returned). The server cannot see LiveKit: it trusts
	the trusted runtime's attestation of the connection and re-checks everything else NOW."""
	session_id = _bound_session()

	def execute(op: Any) -> journal.DomainResult:
		grant = handoff.find(handoff_token, lock=True)
		handoff.check(grant, session_id, lock_ticket=True)
		assert grant is not None  # check() refuses None
		if participant_identity != grant.staff_user:
			raise PolicyRefused(handoff.PARTICIPANT_MISMATCH)
		previous = frappe.db.get_value(TICKET, grant.ticket, "ai_handoff_status")
		handoff.consume(grant, operation=op.name, participant=participant_identity)
		with ticket_guard.ai_ticket_write():
			frappe.db.set_value(
				TICKET,
				grant.ticket,
				{"ai_handoff_status": handoff.TRANSFERRED, "ai_last_operation": op.name},
			)
		handoff.revoke_for_session(session_id, reason="handoff_completed")
		# notifications.md §4: an admission dismisses the open toasts of this escalation (rows are left as they are).
		handoff.publish_status(
			grant.ticket,
			handoff.STATUS_ANSWERED,
			handoff.escalation_recipients(grant.ticket),
			handoff.escalation_number(session_id, grant.ticket),
		)
		completed_at = rfc3339(grant.consumed_at)
		return journal.DomainResult(
			data={
				"ticket_id": grant.ticket,
				"handoff_status": handoff.TRANSFERRED,
				"staff_user": grant.staff_user,
				"completed_at": completed_at,
			},
			target_doctype=TICKET,
			target_name=grant.ticket,
			# Names only: never the token.
			allowed_diff={
				"ai_handoff_status": [previous, handoff.TRANSFERRED],
				"grant": [None, grant.name],
				"taken_by": [None, grant.staff_user],
			},
		)

	return journal.run_keyed(
		kind=KIND_COMPLETE,
		payload={"handoff_token": handoff_token, "participant_identity": participant_identity},
		execute=execute,
		events=EVENTS_COMPLETE,
		# No explicit session_id: the journal takes the bound session from the request and chains its
		# replay re-check (ended/expired/rotated -> refused, activity touched), as calls.log_call does.
	)


# ===== S1-9: recovery back to the AI receptionist (desk-methods.md §4) ==========================
RESET_KIND = "handoff.reset"
RECOVERY_REASONS = ("no_recipients", "unanswered", "staff_left", "hold_limit", "returned_to_ai")
CALLBACK_RECOVERY_REASONS = ("no_recipients", "unanswered")  # a failed live handoff: the guest is still owed a callback


@ai_method(
	roles=(AI_TRUSTED_RUNTIME,),
	methods=("POST",),
	fields={"ticket_id": text(1, 140), "reason": choice(RECOVERY_REASONS)},
	keyed=True,
	session=sessions.REQUIRED,
	runtime_only=True,
)
def reset_after_recovery(ticket_id: str, reason: str) -> Outcome:
	"""The call went back to the AI receptionist. In one transaction: revoke the session's pending grants, clear
	``ai_handoff_status`` and the ``acc_call_live`` indicator, and flag the ticket for callback (Council C4, A-5:
	the native Front Desk callback rule then assigns it). A ticket with no pending status is a committed no-op
	(``changed`` false). Keyed; a ticket outside the session is ``ticket_out_of_scope``."""
	session_id = _bound_session()
	if not _ticket_in_session(session_id, ticket_id):
		raise PolicyRefused("ticket_out_of_scope")

	callback = reason in CALLBACK_RECOVERY_REASONS

	def execute(op: Any) -> journal.DomainResult:
		row = frappe.db.get_value(
			TICKET, ticket_id, ["ai_handoff_status", "ai_handoff_type", "ai_callback"], as_dict=True
		)
		previous = str(row.ai_handoff_status or "")
		previous_type = str(row.ai_handoff_type or "")
		previous_callback = int(row.ai_callback or 0)
		if callback:
			target_status, target_type, target_callback = "requested", "callback", 1
		else:
			target_status, target_type, target_callback = "", previous_type, previous_callback
		if (previous, previous_type, previous_callback) == (target_status, target_type, target_callback):
			return journal.DomainResult(
				data={"ticket_id": ticket_id, "changed": False, "handoff_status": previous},
				target_doctype=TICKET,
				target_name=ticket_id,
				allowed_diff={"reason": [None, reason]},
			)
		revoked = handoff.revoke_for_session(session_id, reason="recovery")
		with ticket_guard.ai_ticket_write():
			frappe.db.set_value(
				TICKET,
				ticket_id,
				{
					"ai_handoff_status": target_status,
					"ai_handoff_type": target_type,
					"ai_callback": target_callback,
					"ai_last_operation": op.name,
					"acc_call_live": 0,
					"acc_call_live_since": None,
				},
				update_modified=False,
			)
		open_todo = frappe.db.exists(
			"ToDo", {"reference_type": TICKET, "reference_name": ticket_id, "status": "Open"}
		)
		if callback and not open_todo:
			_assign_callback(ticket_id)  # Council C4: the native Front Desk rule, applied once (one ToDo)
		epoch = handoff.escalation_number(session_id, ticket_id)
		handoff.publish_call_state(ticket_id, epoch)  # notifications.md §5: the Desk form ping
		return journal.DomainResult(
			data={"ticket_id": ticket_id, "changed": True, "handoff_status": target_status},
			target_doctype=TICKET,
			target_name=ticket_id,
			allowed_diff={
				"ai_handoff_status": [previous, target_status],
				"ai_handoff_type": [previous_type, target_type],
				"ai_callback": [previous_callback, target_callback],
				"grants_revoked": [None, revoked],
				"reason": [None, reason],
			},
		)

	return journal.run_keyed(
		kind=RESET_KIND,
		payload={"ticket_id": ticket_id, "reason": reason},
		execute=execute,
		target=(TICKET, ticket_id),
		events=(),
	)
