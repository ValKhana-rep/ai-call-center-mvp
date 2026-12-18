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

``call_panel.join_view`` and ``call_panel.join_config``: the Desk ticket call panel's server data
(desk-methods.md §2, S1-9; docs/12 §2.1).

Both are GET methods for STAFF users under their own Frappe session (``handoff.STAFF_ROLES``; never an AI
principal, never a guest). Each starts with ``handoff.staff_refusal`` (403 ``forbidden``).

* ``join_view(ticket_id)``: the call state of one ticket the caller may natively write. A ticket the caller may
  not see, a missing ticket and a ticket with no call are NOT distinguished to the caller: a call-less ticket is
  404 ``not_found``, a ticket not visible is 404 ``not_found`` too (the audited reason differs). ``call.phase`` is
  ``waiting`` while a live escalation is pending, ``transferred`` once an admission completed. ``admitted`` is
  true only for the staff member of the latest completed admission.
  ``phase`` ``none`` (desk-methods.md) is not emitted: a ticket with no live call answers ``no_call``.
* ``join_config()``: same-origin worker paths and the LiveKit URL from site config. ``not_configured`` (404) when
  the LiveKit URL is not ``wss://`` or the worker path is not a same-origin absolute path.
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
WORKER_PATH_CONF = "ai_call_center_worker_path"  # site config; default below (same origin as the site)
DEFAULT_WORKER_PATH = "/acc-worker"
ROOM_TOKEN_SUFFIX = "/handoff/room-token"
CALL_ACTION_SUFFIX = "/handoff/call-action"
PHASE_WAITING = "waiting"
PHASE_TRANSFERRED = "transferred"
PHASE_PREPARING = "preparing"  # owned and pending, activation not yet committed (notifications.md §2)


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


def _staff_user() -> str:
	user = frappe.session.user
	if handoff.staff_refusal(user, fresh=False):
		raise Forbidden(handoff.STAFF_NOT_AUTHORIZED)
	return user


def _call(ticket: str) -> tuple[str, str, int] | None:
	"""``(phase, call_key, n)`` of the escalation that owns the ticket's handoff (desk-methods.md §2), or ``None``:
	``transferred`` once its admission completed; ``waiting`` while it is join-eligible (the one predicate);
	``preparing`` while its live transfer is pending but not yet activated; else ``None``."""
	row = frappe.db.get_value(TICKET, ticket, ["ai_handoff_status", "acc_handoff_key"], as_dict=True)
	if row is None:
		return None
	owned = handoff.parse_escalation_key(row.acc_handoff_key)
	if owned is None:
		return None
	call_key, n = owned
	if row.ai_handoff_status == handoff.TRANSFERRED:
		return PHASE_TRANSFERRED, call_key, n
	pending = handoff.pending_handoff(ticket)
	if pending is None or pending[2] not in handoff.LIVE_TRANSFER_TYPES:
		return None
	if handoff.join_eligible(ticket, call_key, n):
		return PHASE_WAITING, call_key, n
	return PHASE_PREPARING, call_key, n


def _admitted(ticket: str, user: str) -> bool:
	"""Whether ``user`` is the staff member of the latest completed admission on ``ticket``."""
	grants = frappe.get_all(
		handoff.DOCTYPE,
		filters={"ticket": ticket, "status": "consumed"},
		fields=["staff_user"],
		order_by="consumed_at desc, creation desc",
		limit=1,
	)
	return bool(grants) and grants[0].staff_user == user


@ai_method(roles=handoff.STAFF_ROLES, methods=("GET",), fields={"ticket_id": text(1, 140)})
def join_view(ticket_id: str) -> dict[str, Any]:
	"""The call panel state of ``ticket_id`` for the calling staff user (see the module docstring)."""
	user = _staff_user()
	if not handoff.ticket_permitted(user, ticket_id):
		raise NotFound("ticket_not_visible")
	found = _call(ticket_id)
	if found is None:
		raise NotFound("no_call")
	phase, call_key, n = found
	doc = frappe.get_doc(TICKET, ticket_id)
	doc.check_permission("read")
	customer = ""
	if doc.get("customer") and frappe.has_permission("HD Customer", "read", doc=doc.customer, user=user):
		customer = str(frappe.db.get_value("HD Customer", doc.customer, "customer_name") or doc.customer)
	return {
		"ticket_id": ticket_id,
		"subject": str(doc.subject or ""),
		"status": str(doc.status or ""),
		"priority": str(doc.priority or ""),
		"team": str(doc.agent_group or ""),
		"customer": customer,
		"display_name": handoff.display_name(user),
		"call": {
			"phase": phase,
			"call_key": call_key,
			"n": n,
			"admitted": phase == PHASE_TRANSFERRED and _admitted(ticket_id, user),
		},
	}


def _same_origin_path(value: str) -> bool:
	return value.startswith("/") and not value.startswith("//") and "://" not in value and "\\" not in value


@ai_method(roles=handoff.STAFF_ROLES, methods=("GET",))
def join_config() -> dict[str, str]:
	"""The worker paths (same origin) and the LiveKit URL the Desk call panel connects to."""
	_staff_user()
	livekit = str(frappe.conf.get(handoff.LIVEKIT_URL_CONF) or "").strip()
	worker = str(frappe.conf.get(WORKER_PATH_CONF) or DEFAULT_WORKER_PATH).strip().rstrip("/")
	if not livekit.startswith("wss://") or not _same_origin_path(worker):
		raise NotFound("not_configured")
	return {
		"room_token_path": worker + ROOM_TOKEN_SUFFIX,
		"call_action_path": worker + CALL_ACTION_SUFFIX,
		"livekit_url": livekit,
	}
