"""BOOK-03 site setup: ``Appointment`` AI custom fields and the booking-pool seed opt-out (docs/12 §3
"BOOK-03 booking tools").

Idempotent; runs on ``after_install`` and ``after_migrate`` after :func:`ai_call_center.seeding.seed`.
Custom fields use Frappe's own ``create_custom_fields`` (no fork, no ``fixtures`` hook, ADR-031). The
fields are written only by the ``ai_call_center.api.booking`` methods: ``booking_guard`` refuses every
other change, for every user including ``Administrator`` (OC-10).
"""

from __future__ import annotations

import frappe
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


def setup() -> None:
	"""after_install / after_migrate."""
	create_custom_fields(custom_fields(), ignore_validate=True)
	frappe.db.commit()
