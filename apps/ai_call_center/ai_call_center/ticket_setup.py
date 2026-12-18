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

from ai_call_center.ticket_rules import CRITICAL_TICKET_TYPE, TEAMS

# Set only by the ai_call_center ticket tools (ticket_guard refuses every other change, every user).
AI_TICKET_FIELDS = ("ai_operation", "ai_session", "ai_last_operation", "ai_handoff_status", "ai_handoff_type")
# Native HD Ticket Types this app ensures (Safety is the critical-decision type, ticket_rules).
AI_TICKET_TYPES = ("Booking", "Complaint", "Privacy", CRITICAL_TICKET_TYPE)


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


def ensure_ticket_types() -> None:
	# HD Ticket.ticket_type is a Link to HD Ticket Type. These four are ours, not Helpdesk defaults
	# (contract acc-receptionist/1, expected-records.md section 1). Created as plain, enabled types
	# like the Helpdesk defaults (is_system stays 0).
	for ticket_type in AI_TICKET_TYPES:
		if frappe.db.exists("HD Ticket Type", ticket_type):
			continue
		doc = frappe.new_doc("HD Ticket Type")
		doc.name = ticket_type
		doc.insert(ignore_permissions=True, ignore_mandatory=True)


def setup() -> None:
	"""after_install / after_migrate."""
	create_custom_fields(custom_fields(), ignore_validate=True)
	ensure_teams()
	ensure_ticket_types()
	frappe.db.commit()
