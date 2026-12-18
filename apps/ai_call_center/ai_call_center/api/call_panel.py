"""``call_panel.join_view`` and ``call_panel.join_config``: the Desk ticket call panel's server data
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

from ai_call_center import handoff
from ai_call_center.boundary import Forbidden, NotFound, ai_method, text

TICKET = "HD Ticket"
WORKER_PATH_CONF = "ai_call_center_worker_path"  # site config; default below (same origin as the site)
DEFAULT_WORKER_PATH = "/acc-worker"
ROOM_TOKEN_SUFFIX = "/handoff/room-token"
CALL_ACTION_SUFFIX = "/handoff/call-action"
PHASE_WAITING = "waiting"
PHASE_TRANSFERRED = "transferred"
PHASE_PREPARING = "preparing"  # owned and pending, activation not yet committed (notifications.md §2)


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

