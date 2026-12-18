"""KB-TKT site setup: ``HD Ticket`` AI custom fields and the routing teams (docs/12 §3 "KB-TKT tickets").

Idempotent; runs on ``after_install`` and ``after_migrate`` after :func:`ai_call_center.seeding.seed`.
Custom fields use Frappe's own ``create_custom_fields`` (the pattern Helpdesk 16.1.0 uses for its
fields, ``helpdesk/setup/install.py:19``), so no fork and no ``fixtures`` hook. The teams are created
the way Helpdesk creates its own default teams (``helpdesk/setup/install.py:168-174``): ``HD Team``
with no members (``ignore_mandatory``), so the team's native Assignment Rule has no users and never
auto-assigns. An existing team is never modified (staff may add members natively).
"""

from __future__ import annotations

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from ai_call_center.ticket_rules import TEAMS

# Set only by the ai_call_center ticket tools (ticket_guard refuses every other change, every user).
AI_TICKET_FIELDS = ("ai_operation", "ai_session", "ai_last_operation", "ai_handoff_status", "ai_handoff_type")


def custom_fields() -> dict[str, list[dict]]:
	common = {"fieldtype": "Data", "read_only": 1, "no_copy": 1}
	return {
		"HD Ticket": [
			{
				**common,
				"fieldname": "ai_operation",
				"label": "AI Operation",
				"insert_after": "via_customer_portal",
				"description": "AI Operation that created this ticket (immutable)",
			},
			{**common, "fieldname": "ai_session", "label": "AI Session", "insert_after": "ai_operation"},
			{
				**common,
				"fieldname": "ai_last_operation",
				"label": "Last AI Operation",
				"insert_after": "ai_session",
				"description": "Latest AI Operation that updated this ticket",
			},
			{
				**common,
				"fieldname": "ai_handoff_status",
				"label": "AI Handoff Status",
				"insert_after": "ai_last_operation",
			},
			{
				**common,
				"fieldname": "ai_handoff_type",
				"label": "AI Handoff Type",
				"insert_after": "ai_handoff_status",
				"description": "request_type of the latest ticket.escalate (live-transfer scope of handoff grants)",
			},
		]
	}


def ensure_teams() -> None:
	for team in TEAMS:
		if frappe.db.exists("HD Team", team):
			continue
		doc = frappe.new_doc("HD Team")
		doc.team_name = team
		doc.insert(ignore_permissions=True, ignore_mandatory=True)


def setup() -> None:
	"""after_install / after_migrate."""
	create_custom_fields(custom_fields(), ignore_validate=True)
	ensure_teams()
	frappe.db.commit()


def preflight_enabled_slas() -> list[dict]:
	"""Preflight row (S3-11): every enabled ``HD Service Level Agreement`` with its default flag and the
	priorities it covers. Read-only: nothing is seeded, Helpdesk's own install creates the default SLA."""
	rows = frappe.get_all(
		"HD Service Level Agreement",
		filters={"enabled": 1},
		fields=["name", "document_type", "default_sla"],
		order_by="name asc",
	)
	return [
		{
			"name": row.name,
			"document_type": row.document_type,
			"default_sla": bool(row.default_sla),
			"priorities": sorted(
				frappe.get_all(
					"HD Service Level Priority", filters={"parent": row.name}, pluck="priority"
				)
			),
		}
		for row in rows
	]
