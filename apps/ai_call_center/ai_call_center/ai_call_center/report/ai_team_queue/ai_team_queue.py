"""Script Report `AI Team Queue` (NOD-02b; the Nod tool ``team_queue_summary``, document 12 §2.2).

Read-only. Nod calls it with the caller's own API key through Frappe's report API
(``frappe.desk.query_report.run``), which requires a Report role (``AI Team Supervisor`` or
``AI Operations Manager``) AND ``report`` permission on ``HD Ticket``. Rows are the caller's own
teams' tickets only: ``agent_group`` must be one of the caller's enabled ``HD Team`` memberships (an
explicit filter, independent of Helpdesk's ``restrict_tickets_by_agent_group`` setting and of any
team's ``ignore_restrictions``), read with ``frappe.get_all`` inside ``nod_access.sanctioned_read`` (X-07):
``get_all`` does not apply Helpdesk's ``permission_query_conditions``, which treat a user without an active
HD Agent record as a customer, so a Nod-only supervisor with no HD Agent sees its own teams' tickets. The
explicit ``agent_group`` filter is the scope; a caller with any ``User Permission`` is
refused (fail closed). Columns never include the customer identity fields or free text.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

import frappe
from frappe import _
from frappe.utils import escape_html, now_datetime

from ai_call_center import nod_access
from ai_call_center.api.management_read import require_record_reader

STATUS_CATEGORIES = ("Open", "Paused", "Resolved")
MAX_ROWS = 500
QUEUE_FIELDS = (
	"name",
	"subject",
	"status",
	"status_category",
	"priority",
	"ticket_type",
	"agent_group",
	"response_by",
	"resolution_by",
	"modified",
)


def require_caller() -> str:
	"""Defence in depth for direct (non-``query_report``) calls of ``execute``."""
	user = frappe.session.user
	if user == "Guest" or not set(nod_access.NOD_RECORD_ROLES) & set(frappe.get_roles(user)):
		frappe.throw(_("Not permitted to run the team queue report."), frappe.PermissionError)
	try:
		require_record_reader(user)
	except frappe.PermissionError:
		frappe.throw(
			_("Your user is not a Nod record reader (protected ticket fields or an AI service role)."),
			frappe.PermissionError,
		)
	return user


def queue_rows(user: str, filters: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
	category = filters.get("status_category") or "Open"
	if category not in STATUS_CATEGORIES:
		frappe.throw(_("Status Category must be one of {0}.").format(", ".join(STATUS_CATEGORIES)))
	if nod_access.SUPERVISOR_ROLE not in frappe.get_roles(user) or not frappe.has_permission(
		nod_access.TICKET, "read", user=user, ignore_share_permissions=True
	):
		# Read gate (Sol Medium): the report role and a locally granted ``report`` permission do not read tickets.
		# The queue needs the supervisor role AND the doctype-level HD Ticket read, as ``ticket_detail`` does, so a
		# manager with team membership but no ticket read gets no rows.
		frappe.throw(
			_("Your user may not read HD Ticket records; the team queue is not available."),
			frappe.PermissionError,
		)
	if nod_access.has_any_user_permission(user):
		# X-07 fail closed: ``get_all`` ignores every User Permission, including on the doctypes HD Ticket links to.
		frappe.throw(
			_("Your user has a User Permission; the team queue is not available."),
			frappe.PermissionError,
		)
	teams = nod_access.own_teams(user)
	selected = teams
	if filters.get("team"):
		# A team outside the caller's own teams reads as an empty queue (no existence signal).
		selected = [t for t in teams if t == filters["team"]]
	rows: list[dict[str, Any]] = []
	if selected:
		query_filters: list[list[Any]] = [
			["agent_group", "in", selected],
			["status_category", "=", category],
		]
		if filters.get("priority"):
			query_filters.append(["priority", "=", filters["priority"]])
		with nod_access.sanctioned_read():
			# X-07: get_all (ignore_permissions) instead of get_list: Helpdesk's HD Ticket permission hooks treat a
			# user without an active HD Agent record as a customer. The scope is the explicit agent_group filter.
			rows = [
				dict(r)
				for r in frappe.get_all(
					nod_access.TICKET,
					fields=list(QUEUE_FIELDS),
					filters=query_filters,
					order_by="modified desc",
					limit_page_length=MAX_ROWS + 1,
				)
			]
	truncated = len(rows) > MAX_ROWS
	rows = rows[:MAX_ROWS]
	for row in rows:
		row["ticket"] = row.pop("name")
		row["team"] = row.pop("agent_group", None)
	context = {
		"teams": teams,
		"selected": selected,
		"status_category": category,
		"as_of": now_datetime(),
		"truncated": truncated,
		"by_team": Counter(r["team"] for r in rows),
		"by_priority": Counter(r.get("priority") or _("(none)") for r in rows),
	}
	return rows, context


def execute(filters: dict[str, Any] | None = None) -> tuple[list, list, str]:
	user = require_caller()
	rows, context = queue_rows(user, dict(filters or {}))
	return columns(), rows, message(context)


def columns() -> list[dict[str, Any]]:
	return [
		{
			"fieldname": "ticket",
			"label": _("Ticket"),
			"fieldtype": "Link",
			"options": "HD Ticket",
			"width": 90,
		},
		{"fieldname": "subject", "label": _("Subject"), "fieldtype": "Data", "width": 260},
		{"fieldname": "status", "label": _("Status"), "fieldtype": "Data", "width": 100},
		{"fieldname": "status_category", "label": _("Status Category"), "fieldtype": "Data", "width": 110},
		{"fieldname": "priority", "label": _("Priority"), "fieldtype": "Data", "width": 90},
		{"fieldname": "ticket_type", "label": _("Ticket Type"), "fieldtype": "Data", "width": 110},
		{"fieldname": "team", "label": _("Team"), "fieldtype": "Data", "width": 130},
		{"fieldname": "response_by", "label": _("Response By"), "fieldtype": "Datetime", "width": 150},
		{"fieldname": "resolution_by", "label": _("Resolution By"), "fieldtype": "Datetime", "width": 150},
		{"fieldname": "modified", "label": _("Last Modified"), "fieldtype": "Datetime", "width": 150},
	]


def message(context: dict[str, Any]) -> str:
	def counts(counter: Counter) -> str:
		return ", ".join(f"{k}: {v}" for k, v in sorted(counter.items())) or _("none")

	parts = [
		_("Scope: own teams {0}; shown {1}; status category {2}.").format(
			", ".join(context["teams"]) or _("none"),
			", ".join(context["selected"]) or _("none"),
			context["status_category"],
		),
		_("As of {0}. Tickets per team: {1}. Per priority: {2}.").format(
			context["as_of"], counts(context["by_team"]), counts(context["by_priority"])
		),
		_("Customer identity and ticket text are not included; use ticket_detail for one ticket."),
	]
	if context["truncated"]:
		parts.append(_("Truncated to the {0} most recently modified tickets.").format(MAX_ROWS))
	return "<br>".join(escape_html(str(p)) for p in parts)
