"""NOD-02b ``management_read.ticket_detail``: the sanitizing HD Ticket read of the Nod tool
``ticket_detail`` (document 12 §2.2 "NOD-02b", OC-18).

Unkeyed read: no ``AI Operation``; every refusal is audited by the boundary (``after_request``), a not_found also
names the requested ticket id when it has the HD Ticket name format, and a success writes one audit row with the
ticket it returned (X-08, ``nod_read_audit``). Callers: ``AI Team Supervisor`` / ``AI Operations Manager`` with their own API key
(every other principal - AI Receptionist, trusted runtime, AI Automation, role-less, Guest,
Administrator - is refused by the role allow-list). A caller that natively reads the protected
HD Ticket fields (a working Helpdesk role, see ``nod_access``) is refused: its key would expose those
fields on native paths, so it is not a Nod record reader. A ticket that does not exist and one outside
the caller's scope give the same ``not_found``: a supervisor reads only a ticket of one of their own
enabled teams, with no ``User Permission`` of any doctype (fail closed); an ``AI Operations Manager``
reads no individual ticket. On the Flow route the assignees are returned as opaque agent aliases, with the
eligible own-team agents in ``assignable`` (option B); the Nod and REST views are unchanged. The read needs no Helpdesk agent record (X-07): the scope is the explicit
``nod_access.ticket_in_nod_scope`` check and an unrestricted doctype-level read of HD Ticket
(``nod_access.has_unrestricted_ticket_read``, no document, so no per-document controller hook runs). The scope is
enforced here, so an explicit DocShare never widens it. Only the allow-listed fields below
are returned; the customer identity fields
(``raised_by``, ``contact``, ``customer``), the free text (``description``, ``resolution_details``,
``summary``, feedback), communications and comments never are.
"""

from __future__ import annotations

import json
from typing import Any

import frappe
from frappe.utils import getdate, now_datetime

from ai_call_center import (
	booking,
	boundary,
	flow_context,
	flow_pilot_policy,
	flow_verified,
	nod_access,
	nod_read_audit,
	profile,
	service_catalogue,
)
from ai_call_center.api.kb import rfc3339
from ai_call_center.boundary import (
	Forbidden,
	NotFound,
	RouteNotSupported,
	ai_method,
	is_ai_role_holder,
	text,
)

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
		# X-07: no document-level ``has_permission``. Without a document only the role's doctype permission is
		# checked (``nod_access.has_unrestricted_ticket_read``: an owner-only read does not count, Sol round 2),
		# so no per-app controller hook runs; Helpdesk's hook refuses a user without an active HD Agent record.
		visible = (
			bool(frappe.db.exists(nod_access.TICKET, ticket_id))
			and not nod_access.has_any_user_permission(user)
			and nod_access.ticket_in_nod_scope(user, ticket_id)
			and nod_access.has_unrestricted_ticket_read(user)
		)
		if not visible:
			nod_read_audit.note_requested_ticket(ticket_id)
			raise NotFound("not_found")
		doc = frappe.get_doc(nod_access.TICKET, ticket_id)
		doc.apply_fieldlevel_read_permissions()
	data: dict[str, Any] = {"ticket_id": doc.name}
	flow_request = boundary.current_request()
	flow_route = flow_request is not None and flow_request.route == "flow"
	for fieldname in DETAIL_FIELDS:
		value = doc.get(fieldname)
		data["team" if fieldname == "agent_group" else fieldname] = (
			rfc3339(value) if fieldname in DATETIME_FIELDS else value
		)
	if flow_route:
		from ai_call_center import management  # lazy: keeps the Nod path's import graph unchanged

		# Council C-2 (T13): the free-text subject never reaches Flow, whatever it holds.
		# Option B: staff appear only as opaque aliases (management.agent_alias).
		data["subject"] = flow_pilot_policy.SUBJECT_PLACEHOLDER
		data["assigned_to"] = sorted(management.agent_alias(user, a) for a in _assignees(doc.get("_assign")))
		data["assignable"] = management.assignable_aliases(doc, user)
	else:
		data["assigned_to"] = _assignees(doc.get("_assign"))
	data["created"] = rfc3339(doc.creation)
	data["version"] = str(doc.modified)
	data["as_of"] = rfc3339(now_datetime())
	nod_read_audit.note_read(row_count=1, ticket_ids=[doc.name])
	return data


def _require_flow_request() -> None:
	"""FLOW-PARITY §2.1 body step 1: only an authorized Flow-route request reaches the read. Every other route
	(REST v1, cmd, v2, MCP, in-process) is refused here, before any record lookup (SEC-40, CTX-12)."""
	req = boundary.current_request()
	if req is None or req.route != "flow" or not req.authorized:
		raise RouteNotSupported("route_not_authorized")


def _next_appointment(erp: str) -> tuple[str | None, str | None]:
	"""§2.1 step 5 (B1): the single soonest open appointment of the verified customer ``erp``. Its only key is the
	``erp`` from step 4; the fields read are ``scheduled_time`` and the two treatment codes only."""
	rows = frappe.db.get_all(
		booking.APPOINTMENT,
		filters=[
			["appointment_with", "=", booking.CUSTOMER],
			["party", "=", erp],
			["status", "=", "Open"],
			["scheduled_time", ">", now_datetime()],
		],
		fields=["scheduled_time", "ai_service_code", "staff_service_code"],
		order_by="scheduled_time asc",
		limit=1,
	)
	if not rows:
		return None, None
	code = booking.reported_code(rows[0].ai_service_code, rows[0].staff_service_code)
	return rfc3339(rows[0].scheduled_time), code


def ticket_context_read(ticket_id: str) -> dict[str, Any]:
	"""§2.1 steps 2-5 for an authorized Flow request. Not whitelisted: :func:`ticket_context` runs the route gate
	first. Reads HD Ticket by ``name`` only (CTX-11)."""
	user = frappe.session.user
	require_record_reader(user)
	as_of = rfc3339(now_datetime()) or ""
	with nod_access.sanctioned_read():
		visible = (
			bool(frappe.db.exists(nod_access.TICKET, ticket_id))
			and not nod_access.has_any_user_permission(user)
			and nod_access.ticket_in_nod_scope(user, ticket_id)
			and nod_access.has_unrestricted_ticket_read(user)
		)
		if not visible:
			nod_read_audit.note_requested_ticket(ticket_id)
			raise NotFound("not_found")
		# Step 3: the anchor's own row, read by name. The only HD Ticket read after step 2 (R34-1, CTX-11).
		anchor = frappe.db.get_value(
			nod_access.TICKET,
			ticket_id,
			["customer", "contact", "status_category", "modified"],
			as_dict=True,
		)
		status = anchor.status_category
		closed = status in flow_context.CLOSED_STATUS_CATEGORIES
		# Step 4: the verified mapping. Skipped for a closed anchor, which unlocks nothing.
		erp = None if closed else flow_verified.verified_customer(anchor.customer)
		contact_ok = erp is not None and flow_verified.verified_contact(anchor.contact, erp)
		preference = None
		if contact_ok:
			preference = frappe.db.get_value(flow_verified.CONTACT, anchor.contact, "contact_preference")
		# Step 5 runs only after steps 1 to 4 all succeeded (CTX-12).
		next_starts_at, next_service = _next_appointment(erp) if erp is not None else (None, None)
		last_activity = getdate(anchor.modified).isoformat() if erp is not None else None
		data = flow_context.assemble(
			ticket_id=ticket_id,
			as_of=as_of,
			status_category=status,
			customer_verified=erp is not None,
			last_activity_on=last_activity,
			contact_verified=contact_ok,
			contact_preference=preference,
			preferences=profile.PREFERENCES,
			next_starts_at=next_starts_at,
			next_service_code=next_service,
			approved_service_codes=frozenset(service_catalogue.BY_CODE),
		)
	# X-08: the anchor only, and the exact row count (1 when context was served, 0 when withheld).
	nod_read_audit.note_read(row_count=1 if data["customer_on_file"] else 0, ticket_ids=[ticket_id])
	return data


@ai_method(
	roles=nod_access.NOD_RECORD_ROLES,
	methods=("GET",),
	fields={"ticket_id": text(1, 140)},
)
def ticket_context(ticket_id: str) -> dict[str, Any]:
	"""FLOW-PARITY §2.1: customer and booking context for one authorized open ticket. Flow route only; the single
	field is ``ticket_id``. The result is the fixed (b) + (B1) key set (``flow_context.KEYS``)."""
	_require_flow_request()
	return ticket_context_read(ticket_id)
