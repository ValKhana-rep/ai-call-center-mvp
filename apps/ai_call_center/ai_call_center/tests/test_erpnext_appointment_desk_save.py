"""A Desk save of an Appointment that has a calendar event must work (upstream ERPNext fix 46313d13).

``Document.as_dict()`` never emits ``_assign`` (Frappe 314dec45), so a Desk form save does not send it. ERPNext
16.63.0 (316a03a7) reads ``self._assign`` in ``Appointment.reassign_if_agent_busy``, which ``on_update`` runs for
every saved row that has a calendar event, so ``savedocs`` raises ``AttributeError``. ERPNext 16.64.0 reads the
assignees from the database instead.

EXPECTED ON ERPNext 16.63.0: both tests FAIL with ``AttributeError: ... no attribute '_assign'``. They are BUG
PROOFS, not ``expectedFailure``, and must pass once the pin is 16.64.0 or later.

The row is inserted through the native ``Appointment`` controller, whose ``after_insert`` creates the calendar
event (the AI booking path, ``booking.insert_appointment``, goes through the same controller). The save goes
through the real ``frappe.desk.form.save.savedocs`` route as a staff user, on its own connection, with the
document shaped as the Desk posts it: ``as_dict()`` of a fresh read plus the change, without ``_assign``.
Capacity is 2 and every slot used is free, so no capacity refusal can occur.

The Desk tests call the savedocs handler in-process (``savedocs(payload, "Save")``), not over HTTP, so they do not
cover the HTTP request layer.
"""

from __future__ import annotations

import datetime
from typing import Any

import frappe
from frappe.desk.form.save import savedocs

from ai_call_center.tests.test_book03_capacity import (
	POOL,
	TAG,
	BookingCapacityTestCase,
	future_slots,
	in_connection,
	insert_action,
	run_action,
	set_pool,
)


class TestDeskAppointmentSave(BookingCapacityTestCase):
	def setUp(self) -> None:
		super().setUp()
		set_pool(POOL[:2])
		self.staff = self.residue.user("erpnext-desk", ["Sales User"], keys=False)
		self.slots = future_slots()

	def staff_appointment(self, slot: datetime.datetime, label: str) -> str:
		ok, name = run_action(insert_action(slot, label), user=self.staff.user)
		self.assertTrue(ok, name)
		frappe.db.rollback()
		event = frappe.db.get_value("Appointment", name, "calendar_event")
		self.assertTrue(event, "the scenario needs a row with a calendar event")
		return name

	def desk_doc(self, name: str) -> dict[str, Any]:
		"""An existing document as the Desk posts it (``as_dict()`` leaves ``_assign`` out)."""
		frappe.db.rollback()
		form = frappe.get_doc("Appointment", name).as_dict()
		self.assertNotIn("_assign", form)
		return form

	def desk_save(self, form: dict[str, Any]) -> None:
		payload = frappe.as_json(form)
		ok, value = in_connection(lambda: savedocs(payload, "Save"), user=self.staff.user)
		if not ok:
			raise AssertionError(f"savedocs must save, but raised {value!r}") from value
		frappe.db.rollback()  # fresh snapshot: see what the save committed

	def test_plain_field_edit_saves(self) -> None:
		"""BUG PROOF: FAILS on ERPNext 16.63.0 with ``AttributeError`` for ``_assign``."""
		name = self.staff_appointment(next(self.slots), "desk-edit")
		event = frappe.db.get_value("Appointment", name, "calendar_event")
		form = self.desk_doc(name)
		form["customer_name"] = f"{TAG} desk-edit renamed"
		self.desk_save(form)
		row = frappe.db.get_value("Appointment", name, ["customer_name", "calendar_event"], as_dict=True)
		self.assertEqual(row.customer_name, f"{TAG} desk-edit renamed")
		self.assertEqual(row.calendar_event, event)

	def test_staff_move_to_free_time_saves(self) -> None:
		"""BUG PROOF: FAILS on ERPNext 16.63.0 with ``AttributeError`` for ``_assign``."""
		name = self.staff_appointment(next(self.slots), "desk-move")
		target = next(self.slots)
		form = self.desk_doc(name)
		form["scheduled_time"] = str(target)
		self.desk_save(form)
		row = frappe.db.get_value("Appointment", name, ["scheduled_time", "calendar_event"], as_dict=True)
		self.assertEqual(row.scheduled_time, target)
		self.assertEqual(frappe.db.get_value("Event", row.calendar_event, "starts_on"), target)
