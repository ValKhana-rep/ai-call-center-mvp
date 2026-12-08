"""BOOK-03 site setup: ``Appointment`` AI custom fields and the booking-pool seed opt-out (docs/12 §3
"BOOK-03 booking tools").

Idempotent; runs on ``after_install`` and ``after_migrate`` after :func:`ai_call_center.seeding.seed`.
Custom fields use Frappe's own ``create_custom_fields`` (no fork, no ``fixtures`` hook, ADR-031). The
fields are written only by the ``ai_call_center.api.booking`` methods: ``booking_guard`` refuses every
other change, for every user including ``Administrator`` (OC-10).
"""

from __future__ import annotations

from typing import Any

import frappe
import frappe.permissions
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import cint

APPOINTMENT = "Appointment"
# Set only by the booking tools (docs/12 §3 OC-3, OC-6): booking_guard refuses every other change.
AI_APPOINTMENT_FIELDS = (
	"ai_service_code",
	"ai_resource",
	"ai_operation",
	"ai_last_operation",
	"ai_cancelled_at",
	"ai_cancel_reason",
)
# Site config switch (B3): set to 0 so that seeding never refills an emptied booking agent pool.
SEED_POOL_CONFIG_KEY = "ai_call_center_seed_booking_pool"


def custom_fields() -> dict[str, list[dict]]:
	common = {"read_only": 1, "no_copy": 1}
	return {
		APPOINTMENT: [
			{
				"fieldname": "ai_section",
				"fieldtype": "Section Break",
				"label": "AI Booking",
				"insert_after": "verification_token",
				"collapsible": 1,
			},
			{
				**common,
				"fieldname": "ai_service_code",
				"fieldtype": "Data",
				"label": "AI Service",
				"insert_after": "ai_section",
			},
			{
				**common,
				"fieldname": "ai_resource",
				"fieldtype": "Data",
				"label": "AI Resource",
				"insert_after": "ai_service_code",
			},
			{
				**common,
				"fieldname": "ai_operation",
				"fieldtype": "Data",
				"label": "AI Operation",
				"insert_after": "ai_resource",
				"description": "AI Operation that booked this appointment (immutable)",
			},
			{
				**common,
				"fieldname": "ai_last_operation",
				"fieldtype": "Data",
				"label": "Last AI Operation",
				"insert_after": "ai_operation",
				"description": "Latest AI Operation that changed this appointment",
			},
			{
				**common,
				"fieldname": "ai_cancelled_at",
				"fieldtype": "Datetime",
				"label": "AI Cancelled At",
				"insert_after": "ai_last_operation",
				"description": "Set when the appointment was cancelled (Closed) through the AI tools (OC-6)",
			},
			{
				**common,
				"fieldname": "ai_cancel_reason",
				"fieldtype": "Small Text",
				"label": "AI Cancel Reason",
				"insert_after": "ai_cancelled_at",
			},
		]
	}


def seed_booking_pool_enabled() -> bool:
	"""Whether seeding may fill an EMPTY ``Appointment Booking Settings`` agent pool (default on: the
	synthetic pilot seed). An operator who empties the pool on purpose sets the site config key to 0,
	and ``after_migrate`` then never refills it (B3). An empty pool never books through the AI tools
	either way (``booking.lock_capacity``)."""
	value = frappe.conf.get(SEED_POOL_CONFIG_KEY)
	return True if value is None else bool(cint(value))


# Owner decision 2026-12-08 (Council option B; US-E1 / E2E-12, E2E-40): the Helpdesk ``Agent`` role reads
# Appointments, read-only. Exactly one Custom DocPerm row on Appointment, permlevel 0, read and report; every other
# right 0. Business-wide read: not scoped to the ticket's customer (documented limitation; per-customer scoping is
# post-MVP). booking_guard's booking-blind hooks still deny AI role holders and Nod-only principals.
AGENT_ROLE = "Agent"
AGENT_APPOINTMENT_RIGHTS: dict[str, int] = {
	"read": 1,
	"write": 0,
	"create": 0,
	"delete": 0,
	"submit": 0,
	"cancel": 0,
	"amend": 0,
	"mask": 0,
	"report": 1,
	"export": 0,
	"import": 0,
	"share": 0,
	"print": 0,
	"email": 0,
	"select": 0,
}


# The exact key of the Agent grant row. Only rows with this key are ever updated or deleted by the setup.
AGENT_KEY: dict[str, Any] = {"parent": APPOINTMENT, "role": AGENT_ROLE, "permlevel": 0, "if_owner": 0}


def ensure_agent_appointment_read() -> None:
	"""Idempotent. ``setup_custom_perms`` first copies the standard Appointment DocPerms (a no-op once the site has
	Custom DocPerm rows for Appointment), so every existing row (Employee, Sales Manager, Sales User, System
	Manager, ...) is preserved. The Agent row is then inserted when missing or updated to exactly the grant. If
	several rows carry the exact Agent key (an earlier run), the oldest is kept and the other exact-key duplicates
	are deleted; rows of any other key or role are never touched."""
	frappe.permissions.setup_custom_perms(APPOINTMENT)
	rows = frappe.get_all("Custom DocPerm", filters=AGENT_KEY, pluck="name", order_by="creation asc, name asc")
	if rows:
		frappe.db.set_value("Custom DocPerm", rows[0], AGENT_APPOINTMENT_RIGHTS, update_modified=False)
		if rows[1:]:
			frappe.db.delete("Custom DocPerm", {"name": ["in", rows[1:]], **AGENT_KEY})
	else:
		frappe.get_doc(
			{
				"doctype": "Custom DocPerm",
				"parent": APPOINTMENT,
				"parenttype": "DocType",
				"parentfield": "permissions",
				"role": AGENT_ROLE,
				"permlevel": 0,
				"if_owner": 0,
				**AGENT_APPOINTMENT_RIGHTS,
			}
		).insert(ignore_permissions=True)
	frappe.clear_cache(doctype=APPOINTMENT)


def setup() -> None:
	"""after_install / after_migrate."""
	create_custom_fields(custom_fields(), ignore_validate=True)
	ensure_agent_appointment_read()
	frappe.db.commit()
