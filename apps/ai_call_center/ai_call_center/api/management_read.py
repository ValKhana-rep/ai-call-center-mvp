"""NOD-02b ``management_read.ticket_detail``: the sanitizing HD Ticket read of the Nod tool
``ticket_detail`` (document 12 §2.2 "NOD-02b", OC-18).

Unkeyed read: no ``AI Operation``, no audit row on success; every refusal is audited by the boundary
(``after_request``). Callers: ``AI Team Supervisor`` / ``AI Operations Manager`` with their own API key
(every other principal - AI Receptionist, trusted runtime, AI Automation, role-less, Guest,
Administrator - is refused by the role allow-list). A caller that natively reads the protected
HD Ticket fields (a working Helpdesk role, see ``nod_access``) is refused: its key would expose those
fields on native paths, so it is not a Nod record reader. A ticket that does not exist and one outside
the caller's scope give the same ``not_found``: a supervisor reads only a ticket of one of their own
enabled teams, with no HD Ticket / HD Team ``User Permission`` (fail closed); an ``AI Operations Manager``
reads no individual ticket. The read needs no Helpdesk agent record (X-07): the scope is the explicit
``nod_access.ticket_in_nod_scope`` check and the doctype-level read permission of the supervisor role
(``frappe.has_permission`` without a document, which runs no per-document controller hook). The scope is
enforced here, so an explicit DocShare never widens it. Only the allow-listed fields below
are returned; the customer identity fields
(``raised_by``, ``contact``, ``customer``), the free text (``description``, ``resolution_details``,
``summary``, feedback), communications and comments never are.
"""

from __future__ import annotations

import json
from typing import Any

import frappe
from frappe.utils import now_datetime

from ai_call_center import nod_access
from ai_call_center.api.kb import rfc3339
from ai_call_center.boundary import Forbidden, NotFound, ai_method, is_ai_role_holder, text

# HD Ticket fields returned by ticket_detail (all at permission level 0 or 7).
DETAIL_FIELDS = (
	"subject",
	"status",
	"status_category",
	"priority",
	"ticket_type",
	"agent_group",
	"response_by",
	"resolution_by",
	"first_responded_on",
	"resolution_date",
)
DATETIME_FIELDS = ("response_by", "resolution_by", "first_responded_on", "resolution_date")


def require_record_reader(user: str) -> None:
	# X-07: the Nod read paths no longer inherit Helpdesk's check (it refused an AI role holder as a customer
	# without a Helpdesk agent record), so an AI service role holder with a Nod role is refused here explicitly.
	if is_ai_role_holder(user):
		raise Forbidden("ai_service_role_refused")
	if nod_access.reads_protected_fields(user):
		raise Forbidden("nod_principal_reads_protected_fields")


def _assignees(raw: Any) -> list[str]:
	try:
		value = json.loads(raw or "[]")
	except TypeError, ValueError:
		return []
	return sorted(str(v) for v in value) if isinstance(value, list) else []


@ai_method(
	roles=nod_access.NOD_RECORD_ROLES,
	methods=("GET",),
	fields={"ticket_id": text(1, 140)},
)
def ticket_detail(ticket_id: str) -> dict[str, Any]:
	"""One HD Ticket the caller may read, sanitized to ``DETAIL_FIELDS`` (+ id, assignees, version)."""
	user = frappe.session.user
	require_record_reader(user)
	with nod_access.sanctioned_read():
		# The Nod scope is decided here, not by Frappe: an explicit DocShare satisfies ``has_permission`` and
		# bypasses the controller hooks, so it must not widen what this tool returns (R10, document 12).
		# X-07: no document-level ``has_permission``. Without a document Frappe checks only the role's doctype
		# permission (``frappe/permissions.py`` ``has_permission``: ``get_role_permissions``), so no per-app
		# controller hook runs; Helpdesk's hook refuses a user without an active HD Agent record as a customer.
		visible = (
			bool(frappe.db.exists(nod_access.TICKET, ticket_id))
			and not nod_access.has_ticket_scope_user_permission(user)
			and nod_access.ticket_in_nod_scope(user, ticket_id)
			and frappe.has_permission(nod_access.TICKET, "read", user=user, ignore_share_permissions=True)
		)
		if not visible:
			raise NotFound("not_found")
		doc = frappe.get_doc(nod_access.TICKET, ticket_id)
		doc.apply_fieldlevel_read_permissions()
	data: dict[str, Any] = {"ticket_id": doc.name}
	for fieldname in DETAIL_FIELDS:
		value = doc.get(fieldname)
		data["team" if fieldname == "agent_group" else fieldname] = (
			rfc3339(value) if fieldname in DATETIME_FIELDS else value
		)
	data["assigned_to"] = _assignees(doc.get("_assign"))
	data["created"] = rfc3339(doc.creation)
	data["version"] = str(doc.modified)
	data["as_of"] = rfc3339(now_datetime())
	return data
