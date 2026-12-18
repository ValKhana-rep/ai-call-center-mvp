"""``call_panel.issue_capability`` (W8c, S1-6; desk-methods.md section 2): a staff user's one-use hold, resume,
return-to-AI or hang-up capability.

The staff member who completed the handoff of a ticket (its latest consumed ``AI Handoff Grant``) asks for
a short-lived signed token for one action on that live call. The gates follow hold-capability.md section 2, in
this order: the rate limit and the staff role, the staff gate and the native ticket write permission, the
rollback flag, ``transferred``, the admitted staff member, then the action and the epoch. Every "not yours or
not live" case that the contract leaves unspecified is one identical 404; the audit reason differs, the
response never does. The token is signed with the key from the file named in site config and is never stored,
audited, logged or echoed except in this response. One-use is enforced by the worker (``receptionist.hold_capability``),
not here.
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe.rate_limiter import rate_limit

from ai_call_center import handoff, hold_capability, hold_capability_contract as contract, sessions
from ai_call_center.boundary import (
	Conflict,
	Forbidden,
	InvalidRequest,
	NotFound,
	PolicyRefused,
	RateLimited,
	ai_method,
	current_request,
	integer,
	log_action,
	text,
)
from ai_call_center.boundary import _commit_audit

TICKET = "HD Ticket"
GRANT = "AI Handoff Grant"
AI_SESSION = "AI Session"
TRANSFERRED = "transferred"
CONSUMED = "consumed"
EPOCH_MIN = 1
EPOCH_MAX = 1_000_000  # desk-methods.md section 2: epoch is an integer 1-1000000
# Field validation only checks the JSON type here; the epoch range and the action list are checked in the body,
# after the gates, so that an unauthorised caller learns nothing from them (hold-capability.md section 2).
FIELD_INT_LOW = -(2**63)
FIELD_INT_HIGH = 2**63 - 1
MAX_ACTION_LENGTH = 20
RATE_LIMIT_PER_MINUTE = 30  # hold-capability.md section 2, step 1
RATE_LIMIT_WINDOW_SECONDS = 60


class CallNotTransferred(Conflict):
	"""409 ``call_not_transferred`` (desk-methods.md section 2): the ticket's call has no completed transfer."""

	code = "conflict"


def _not_found(reason: str) -> NotFound:
	"""One 404 for the refusals the contract leaves unspecified: the reason is audited, never returned."""
	return NotFound(reason)


@rate_limit(
	limit=RATE_LIMIT_PER_MINUTE,
	seconds=RATE_LIMIT_WINDOW_SECONDS,
	user_based=True,
	ip_based=False,
	endpoint="ai_call_center.api.call_panel.issue_capability",
)
def _count_issuance() -> None:
	"""Native frappe.rate_limiter counter: staff capability issuance per user (30 per 60 seconds)."""


@ai_method(
	roles=handoff.STAFF_ROLES,
	methods=("POST",),
	fields={
		"ticket_id": text(1, 140),
		"action": text(1, MAX_ACTION_LENGTH),
		"epoch": integer(FIELD_INT_LOW, FIELD_INT_HIGH, 0),
	},
)
def issue_capability(ticket_id: str, action: str, epoch: int) -> dict[str, Any]:
	"""Issue a one-use capability for ``action`` (``hold``, ``resume``, ``return_to_ai`` or ``hang_up``)
	on the live call behind ``ticket_id``, bound to the staff member, the room (also the call key), the
	admitted identity, the consumed grant and the epoch the staff panel acted on."""
	req = current_request()
	user = frappe.session.user
	try:
		_count_issuance()
	except frappe.RateLimitExceededError:
		# The boundary logs a throttle without an audit row (docs/12 P7, AI principals); hold-capability.md H13
		# requires one for staff issuance, and the 429 rolls the request back, so it is written in its own
		# committed transaction (nothing else has been written yet).
		_commit_audit(
			lambda: log_action(
				action=req.method if req else "",
				role=req.role if req else "",
				result_code=RateLimited.code,
				outcome=RateLimited.outcome,
				reason="capability_rate_limited",
				target_doctype=TICKET,
				target_name=ticket_id[:140],
				correlation_id=req.correlation_id if req else None,
			)
		)
		raise RateLimited("capability_rate_limited") from None
	if handoff.staff_refusal(user, fresh=True):
		raise Forbidden(handoff.STAFF_NOT_AUTHORIZED)
	if not handoff.ticket_permitted(user, ticket_id):
		raise _not_found("ticket_not_visible")
	if not hold_capability.hold_recovery_enabled():
		raise PolicyRefused("hold_disabled")
	if frappe.db.get_value(TICKET, ticket_id, "ai_handoff_status") != TRANSFERRED:
		raise CallNotTransferred("call_not_transferred")
	grants = frappe.get_all(
		GRANT,
		filters={"ticket": ticket_id, "status": CONSUMED},
		fields=["name", "session", "staff_user", "participant"],
		order_by="consumed_at desc, name desc",
		limit=1,
	)
	if not grants or grants[0].staff_user != user or not grants[0].participant:
		raise Forbidden("not_admitted_staff")
	if action not in contract.ACTIONS:
		raise InvalidRequest("action_invalid")
	if not EPOCH_MIN <= epoch <= EPOCH_MAX:
		raise InvalidRequest("epoch_invalid")
	grant = grants[0]
	# The room name is the call's LiveKit room (contract tokens.md section 1), carried by the session's
	# external_session_ref. Only a value in the contract form is ever signed; anything else is refused.
	room = frappe.db.get_value(AI_SESSION, grant.session, "external_session_ref")
	if not contract.is_room_name(room):
		raise _not_found("room_missing")
	# Active check and activity touch in one locked read: a long staff segment must not idle-expire the AI
	# Session the capability is bound to.
	if not sessions.touch_active_session(grant.session):
		raise _not_found("session_not_active")
	key = hold_capability.signing_key()  # fails closed: InternalError("hold_key_unavailable")
	now = hold_capability.clock()
	ttl = hold_capability.ttl_seconds()
	claims = hold_capability.build_claims(
		user=user,
		ticket=ticket_id,
		session=grant.session,
		call_key=str(room),
		room=str(room),
		identity=grant.participant,
		claim_gen=grant.name,
		action=action,
		epoch=epoch,
		now=now,
		ttl=ttl,
	)
	token = hold_capability.sign(claims, key)
	expires_at = hold_capability.expires_at_iso(claims["exp"])
	log_action(
		action=req.method if req else "",
		role=req.role if req else "",
		result_code="ok",
		outcome="success",
		reason=f"capability_issued:{action}",
		target_doctype=TICKET,
		target_name=ticket_id,
		correlation_id=req.correlation_id if req else None,
		# Names, identifiers and times only: never the token.
		allowed_diff={
			"action": [None, action],
			"jti": [None, claims["jti"]],
			"gen": [None, grant.name],
			"expires_at": [None, expires_at],
		},
	)
	return {
		"capability": token,
		"action": action,
		"expires_at": expires_at,
		"ticket_id": ticket_id,
	}
