"""KB-TKT site setup: ``HD Ticket`` AI custom fields, the routing teams and the callback assignment rule
(docs/12 §3 "KB-TKT tickets"; receptionist S1-9, Council C1 and C4).

Idempotent; runs on ``after_install`` and ``after_migrate`` after :func:`ai_call_center.seeding.seed`.
Custom fields use Frappe's own ``create_custom_fields`` (the pattern Helpdesk 16.1.0 uses for its
fields, ``helpdesk/setup/install.py:19``), so no fork and no ``fixtures`` hook. The teams are created
the way Helpdesk creates its own default teams (``helpdesk/setup/install.py:168-174``): ``HD Team``
with no members (``ignore_mandatory``), so the team's native Assignment Rule has no users and never
auto-assigns. An existing team is never modified (staff may add members natively).

Callback ownership (Council C4): one native HD Ticket Assignment Rule, :data:`CALLBACK_RULE`, on Front Desk.
It round-robins every open Front Desk ticket flagged ``ai_callback`` to a Front Desk member and creates the
ToDo (native ``assign_to``). It is created once and never deleted; its users follow the Front Desk members.
"""

from __future__ import annotations

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from ai_call_center.callback_details import LEVEL as CALLBACK_LEVEL
from ai_call_center.ticket_request_ref import REF_FIELD
from ai_call_center.ticket_rules import CRITICAL_TICKET_TYPE, FRONT_DESK, TEAMS

# Set only by the ai_call_center ticket tools (ticket_guard refuses every other change, every user).
AI_TICKET_FIELDS = (
	"ai_operation",
	"ai_session",
	"ai_last_operation",
	"ai_handoff_status",
	"ai_handoff_type",
	"ai_category",  # the claimed category (or escalation) the ticket was routed for (Council C1)
	"ai_critical",  # the CRITICAL_TERMS safety flag
	"ai_callback",  # callback flag: owned by the native Front Desk callback rule (Council C4, A-5)
	"acc_call_live",  # a live escalation of an open call targets this ticket (notifications.md §6)
	"acc_call_live_since",
	"acc_call_live_key",  # <call_key>:<n> of the live escalation (notifications.md §6)
	"acc_handoff_key",  # <call_key>:<n> of the escalation that owns the handoff (desk-methods.md §4)
	"acc_callback_name",  # S1-4c G1: caller's name from an unverified caller (owner 2026-12-22), level 8
	"acc_callback_number",  # S1-4c G1: callback number, normalised, level 8
	"acc_callback_details_at",  # S1-4c G1: when the two values were saved (cleanup clock), level 8
)
# Native HD Ticket Types this app ensures (Safety is the critical-decision type, ticket_rules).
AI_TICKET_TYPES = ("Booking", "Complaint", "Privacy", CRITICAL_TICKET_TYPE)
CALLBACK_RULE = "Front Desk - Callbacks"  # native Assignment Rule name; created once, never deleted
ASSIGNMENT_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
CALLBACK_CONDITION = f"status_category == 'Open' and agent_group == '{FRONT_DESK}' and ai_callback == 1"
CALLBACK_UNASSIGN = f"agent_group != '{FRONT_DESK}'"
# The defined staff queue (A-5): AI callbacks and messages are open Front Desk tickets, listed by these filters.
STAFF_QUEUE_FILTERS = {"agent_group": FRONT_DESK, "status_category": "Open"}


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
			{
				**common,
				"fieldname": "ai_category",
				"label": "AI Category",
				"insert_after": "ai_handoff_type",
				"description": "Category the AI claimed for this ticket (faq, booking, billing_complaint, ambiguous, "
				"sensitive, escalation); stored for routing reports, the team is always Front Desk",
			},
			{
				"fieldtype": "Check",
				"read_only": 1,
				"no_copy": 1,
				"fieldname": "ai_critical",
				"label": "AI Critical Flag",
				"insert_after": "ai_category",
				"description": "Safety terms matched in the caller's words (critical priority and type)",
			},
			{
				"fieldtype": "Check",
				"read_only": 1,
				"no_copy": 1,
				"fieldname": "ai_callback",
				"label": "AI Callback",
				"insert_after": "ai_critical",
				"description": "Callback owed to the caller: assigned round-robin on Front Desk",
			},
			{
				"fieldtype": "Check",
				"read_only": 1,
				"no_copy": 1,
				"fieldname": "acc_call_live",
				"label": "Customer On The Line",
				"insert_after": "ai_callback",
				"description": "A live escalation of an open AI call targets this ticket",
			},
			{
				"fieldtype": "Datetime",
				"read_only": 1,
				"no_copy": 1,
				"fieldname": "acc_call_live_since",
				"label": "Customer On The Line Since",
				"insert_after": "acc_call_live",
			},
			{
				"fieldtype": "Data",
				"read_only": 1,
				"no_copy": 1,
				"fieldname": "acc_call_live_key",
				"label": "Live Escalation Key",
				"insert_after": "acc_call_live_since",
				"description": "<call_key>:<n> of the live escalation (empty when not live)",
			},
			{
				"fieldtype": "Data",
				"read_only": 1,
				"no_copy": 1,
				"fieldname": "acc_handoff_key",
				"label": "Handoff Escalation Key",
				"insert_after": "acc_call_live_key",
				"description": "<call_key>:<n> of the escalation that owns the handoff",
			},
			# S1-4c G1 (owner decision 2026-12-22, PR G): caller's name and callback number, unverified.
			# Permission level 8 (approved by the coordinator; a deviation from the spec's level 9): the level that
			# System Manager, Agent and Agent Manager read and write natively (Helpdesk DocPerms). A System Manager is
			# staff for these fields only with an HD Agent record: Helpdesk v16.3.0 is_agent() is false for it without one,
			# so it cannot open a ticket that is not its own. No customer role and no
			# Nod role has it, and no DocPerm or nod_access grant is changed. Staff with level 8 write still cannot change
			# the values: ticket_guard refuses every change outside api.ticket.set_callback_details (every user).
			# Out of list view, global search and print.
			{
				**common,
				"fieldname": "acc_callback_name",
				"label": "Caller's name (NOT VERIFIED)",
				"fieldtype": "Data",
				"length": 80,
				"insert_after": "acc_handoff_key",
				"permlevel": CALLBACK_LEVEL,
				"in_list_view": 0,
				"in_global_search": 0,
				"print_hide": 1,
				"search_index": 0,
				"description": "Caller not verified in the session; erased 30 days after saving or 7 days "
				"after the ticket is resolved, whichever is first",
			},
			{
				**common,
				"fieldname": "acc_callback_number",
				"label": "Callback number (NOT VERIFIED)",
				"fieldtype": "Data",
				"length": 16,
				"insert_after": "acc_callback_name",
				"permlevel": CALLBACK_LEVEL,
				"in_list_view": 0,
				"in_global_search": 0,
				"print_hide": 1,
				"search_index": 0,
				"description": "Normalised callback number of an unverified caller (see Caller's name)",
			},
			{
				"fieldtype": "Datetime",
				"read_only": 1,
				"no_copy": 1,
				"fieldname": "acc_callback_details_at",
				"label": "Callback Details Saved At",
				"insert_after": "acc_callback_number",
				"permlevel": CALLBACK_LEVEL,
				"in_list_view": 0,
				"in_global_search": 0,
				"print_hide": 1,
				"search_index": 0,
				"description": "When the caller's name and number were saved (retention clock)",
			},
			{
				# Writable at permlevel 0 so Helpdesk's customer insert keeps it: Helpdesk's reset_read_only_fields
				# (customer_edit_controller.py) empties every read_only field before ACC's before_insert hook runs.
				# Hidden in Desk; immutable after insert through ticket_request_ref.keep_request_ref (before_save).
				**{**common, "read_only": 0},
				"fieldname": REF_FIELD,
				"label": "ACC Request Ref",
				"insert_after": "ai_handoff_type",
				"hidden": 1,
				"unique": 1,
				"description": "Reserve-form idempotency key, scoped to the creating guest (set at insert)",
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


def _front_desk_members() -> list[str]:
	return sorted(
		{str(user) for user in frappe.get_all("HD Team Member", filters={"parent": FRONT_DESK}, pluck="user") if user}
	)


def ensure_callback_rule() -> None:
	"""Create the native round-robin callback rule on Front Desk once (C4). Later runs only keep its users
	equal to the current Front Desk members; the rule itself is never deleted or re-created."""
	members = _front_desk_members()
	if frappe.db.exists("Assignment Rule", CALLBACK_RULE):
		rule = frappe.get_doc("Assignment Rule", CALLBACK_RULE)
		if sorted(row.user for row in rule.users) != members:
			rule.users = []
			for user in members:
				rule.append("users", {"user": user})
			if rule.last_user not in members:
				rule.last_user = None  # the round-robin pointer may name a removed or deleted user (link check)
			rule.save(ignore_permissions=True)
		return
	rule = frappe.new_doc("Assignment Rule")
	rule.name = CALLBACK_RULE  # autoname Prompt keeps a preset name (as Helpdesk HD Team does)
	rule.document_type = "HD Ticket"
	rule.description = "Front Desk callbacks: round robin to a Front Desk member, with a ToDo"
	rule.rule = "Round Robin"
	rule.priority = 2  # above the team's own Support Rotation rule (priority 1)
	rule.assign_condition = CALLBACK_CONDITION
	rule.unassign_condition = CALLBACK_UNASSIGN
	rule.disabled = 0
	for day in ASSIGNMENT_DAYS:
		rule.append("assignment_days", {"day": day})
	for user in members:
		rule.append("users", {"user": user})
	rule.insert(ignore_permissions=True, ignore_mandatory=True)


def setup() -> None:
	"""after_install / after_migrate."""
	create_custom_fields(custom_fields(), ignore_validate=True)
	ensure_teams()
	ensure_ticket_types()
	ensure_callback_rule()
	frappe.db.commit()


def preflight_enabled_slas() -> list[dict]:
	"""Preflight row (S3-11): every enabled ``HD Service Level Agreement`` with its default flag and the
	priorities it covers. Read-only: nothing is seeded, Helpdesk's own install creates the default SLA."""
	rows = frappe.get_all(
		"HD Service Level Agreement",
		filters={"enabled": 1},
		fields=["name", "default_sla"],
		order_by="name asc",
	)
	return [
		{
			"name": row.name,
			"default_sla": bool(row.default_sla),
			"priorities": sorted(
				frappe.get_all(
					"HD Service Level Priority", filters={"parent": row.name}, pluck="priority"
				)
			),
		}
		for row in rows
	]
