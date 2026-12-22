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
from frappe.custom.doctype.property_setter.property_setter import make_property_setter
from frappe.utils import cint

from ai_call_center import service_catalogue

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
# Staff pick the treatment of their own bookings here. Not an AI field: booking_guard refuses it on an AI booking.
STAFF_SERVICE_FIELD = "staff_service_code"


def custom_fields() -> dict[str, list[dict]]:
	common = {"read_only": 1, "no_copy": 1}
	return {
		APPOINTMENT: [
			{
				"fieldname": STAFF_SERVICE_FIELD,
				"fieldtype": "Select",
				"label": "Treatment",
				"insert_after": "status",
				# A code removed from the catalogue must stay listed here, or a later save of a row holding it fails.
				"options": "\n".join(("", *service_catalogue.BY_CODE, service_catalogue.OTHER_CODE)),
				# Desk form rules only (Frappe does not enforce them on the server): required on a new booking and
				# once set (public/js/appointment_treatment.js sets __treatment_was_set); fixed on an AI booking.
				"mandatory_depends_on": "eval:!doc.ai_service_code && (doc.__islocal || doc.__treatment_was_set)",
				"read_only_depends_on": "eval:doc.ai_service_code",
			},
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


def _log_removed_agent_rows(rows: list[Any]) -> None:
	"""Logs the names and the granted rights of the Agent Appointment rows the setup deletes (no other values)."""
	removed = [
		{
			"name": row.name,
			"permlevel": cint(row.permlevel),
			"if_owner": cint(row.if_owner),
			"rights": sorted(right for right in AGENT_APPOINTMENT_RIGHTS if cint(row.get(right))),
		}
		for row in rows
	]
	frappe.logger("ai_call_center.booking_setup", allow_site=True).info(
		{"event": "agent_appointment_perm_rows_removed", "removed": removed}
	)


def ensure_agent_appointment_read() -> None:
	"""Idempotent. ``setup_custom_perms`` first copies the standard Appointment DocPerms (a no-op once the site has
	Custom DocPerm rows for Appointment), so every existing row of another role (Employee, Sales Manager, Sales User,
	System Manager, ...) is preserved. For the Agent role on Appointment, the single exact grant (permlevel 0,
	if_owner 0) is kept and updated to exactly AGENT_APPOINTMENT_RIGHTS (the oldest one, if several), and every other
	Agent row on Appointment (a duplicate, or one with if_owner 1 that could grant write) is deleted. The removed rows'
	names and granted rights are logged; no other role's row is ever touched."""
	frappe.permissions.setup_custom_perms(APPOINTMENT)
	rows = frappe.get_all(
		"Custom DocPerm",
		filters={"parent": APPOINTMENT, "role": AGENT_ROLE},
		fields=["name", "permlevel", "if_owner", *AGENT_APPOINTMENT_RIGHTS],
		order_by="creation asc, name asc",
	)
	exact = [row for row in rows if cint(row.permlevel) == 0 and cint(row.if_owner) == 0]
	keep = exact[0].name if exact else None
	extra = [row for row in rows if row.name != keep]
	if extra:
		_log_removed_agent_rows(extra)
		frappe.db.delete("Custom DocPerm", {"name": ["in", [row.name for row in extra]]})
	if keep:
		frappe.db.set_value("Custom DocPerm", keep, AGENT_APPOINTMENT_RIGHTS, update_modified=False)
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


def boot_treatments(bootinfo: Any) -> None:
	"""``extend_bootinfo``: the Treatment field's values and the names staff see (no second copy in JavaScript)."""
	names = [[service.code, service.name] for service in service_catalogue.SPA_SERVICES]
	bootinfo["acc_treatments"] = [*names, [service_catalogue.OTHER_CODE, "Other (30 minutes)"]]


def setup() -> None:
	"""after_install / after_migrate."""
	create_custom_fields(custom_fields(), ignore_validate=True)
	# Quick entry does not run the form script, so it is off: every new booking uses the full form.
	make_property_setter(
		APPOINTMENT, None, "quick_entry", 0, "Check", for_doctype=True, validate_fields_for_doctype=False
	)
	ensure_agent_appointment_read()
	frappe.db.commit()
