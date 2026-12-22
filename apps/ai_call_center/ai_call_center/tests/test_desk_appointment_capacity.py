"""Desk appointment saves must respect the AI treatment length (BOOK-03 capacity, S3-1). FAILING TESTS (step 1).

An AI treatment occupies ``[start, start + minutes)`` (``booking.require_free``, ``_open_intervals`` and
``peak``). A Desk save only gets ERPNext's native check (``count_overlapping_appointments``), which uses one
global ``appointment_duration`` on START times. So a staff save can overlap a running 90-minute treatment
and still succeed. ``booking_guard.appointment_validate`` checks AI principals and protected fields only.

Every staff write here goes through the real ``frappe.desk.form.save.savedocs`` route, run in-process as a
Sales User on its own connection. Cases 1 to 3 are the BUG PROOFS: they must FAIL on current main (the
save succeeds). They are not ``expectedFailure``. Cases 4 to 6 pin behaviour that must keep passing.

The AI treatment is written inside ``booking_guard.ai_booking_write()`` with a 90-minute ``ai_service_code``,
as ``booking.insert_appointment`` does. Times are on the first future working day whose availability covers
10:00 to 13:00 (``working_day``), so the cases do not depend on the calendar of the day they run.
"""

from __future__ import annotations

import datetime
import json
from typing import Any

import frappe
from frappe.desk.form.save import savedocs
from frappe.utils import add_days, cint, getdate, to_timedelta

from ai_call_center import booking_guard, service_catalogue
from ai_call_center.tests.test_book03_capacity import (
	CAPACITY_ERROR,
	POOL,
	SETTINGS,
	TAG,
	BookingCapacityTestCase,
	appointment,
	booked,
	in_connection,
	insert_action,
	is_capacity_error,
	run_action,
	set_pool,
)

AI_CODE = "salt-and-cedar-ritual"  # a 90-minute treatment in service_catalogue
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def working_day() -> datetime.date:
	"""The first future day whose configured availability covers 10:00 to 13:00 (not a holiday)."""
	from erpnext.setup.doctype.holiday_list.holiday_list import is_holiday

	config = frappe.get_cached_doc(SETTINGS)
	window_start, window_end = datetime.timedelta(hours=10), datetime.timedelta(hours=13)
	for offset in range(1, cint(config.advance_booking_days)):
		day = add_days(getdate(), offset)
		if is_holiday(config.holiday_list, day):
			continue
		for row in config.availability_of_slots:
			if (
				row.day_of_week == WEEKDAYS[day.weekday()]
				and to_timedelta(row.from_time) <= window_start
				and to_timedelta(row.to_time) >= window_end
			):
				return day
	raise AssertionError("no future working day covers 10:00 to 13:00, so these scenarios cannot run")


class TestDeskAppointmentCapacity(BookingCapacityTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.assertEqual(service_catalogue.service(AI_CODE).minutes, 90, "the scenarios need a 90-minute treatment")
		self.day = working_day()
		self.staff = self.residue.user("book03-desk", ["Sales User"], keys=False)

	def at(self, hour: int, minute: int = 0) -> datetime.datetime:
		return datetime.datetime.combine(self.day, datetime.time(hour, minute))

	def ai_treatment(self, hour: int) -> str:
		"""An AI-booked 90-minute treatment at ``hour``:00, written inside ``ai_booking_write`` like the AI path."""

		def act() -> str:
			with booking_guard.ai_booking_write():
				doc = frappe.get_doc(appointment(self.at(hour), "ai-treatment", ai_service_code=AI_CODE))
				doc.insert()
			return str(doc.name)

		ok, value = in_connection(act)
		self.assertTrue(ok, value)
		return value

	def staff_insert(self, hour: int, minute: int, label: str) -> str:
		ok, value = run_action(insert_action(self.at(hour, minute), label), user=self.staff.user)
		self.assertTrue(ok, value)
		return value

	def desk_doc(self, name: str) -> dict[str, Any]:
		"""The form document the Desk loads for ``name`` (committed state, fresh read)."""
		frappe.db.rollback()
		return frappe.get_doc("Appointment", name).as_dict()

	def desk_save(self, form: dict[str, Any]) -> tuple[bool, Any]:
		"""Save ``form`` through the Desk ``savedocs`` route as the staff user, on its own connection."""
		payload = json.dumps(form, default=str)
		return in_connection(lambda: savedocs(payload, "Save"), user=self.staff.user)

	def new_form(self, hour: int, minute: int, label: str) -> dict[str, Any]:
		return {"__islocal": 1, **appointment(self.at(hour, minute), label)}

	def assert_refused(self, outcome: tuple[bool, Any]) -> None:
		ok, value = outcome
		self.assertFalse(ok, "the staff save must be refused: it overlaps the running AI treatment")
		self.assertTrue(is_capacity_error(value), value)
		self.assertIn(CAPACITY_ERROR, str(value))

	def test_1_capacity_one_refuses_new_staff_save_inside_ai_treatment(self) -> None:
		"""BUG PROOF (must fail on main). Capacity 1. AI 90-minute treatment at 10:00 (ends 11:30). A staff
		savedocs of a NEW appointment at 11:00 overlaps it by 30 minutes, so it must be refused and no row
		written. On main the native window (10:30 to 11:30 on start times) misses 10:00, so it is saved."""
		set_pool(POOL[:1])
		self.ai_treatment(10)
		self.assert_refused(self.desk_save(self.new_form(11, 0, "staff-new-11")))
		frappe.db.rollback()
		self.assertEqual(booked(self.at(11)), [], "a refused save writes no row")

	def test_2_capacity_one_refuses_staff_move_into_ai_treatment(self) -> None:
		"""BUG PROOF (must fail on main). Capacity 1. A staff appointment at 12:00 is moved by savedocs to 11:00,
		inside the AI treatment that runs 10:00 to 11:30. The move must be refused and the row keep 12:00."""
		set_pool(POOL[:1])
		name = self.staff_insert(12, 0, "staff-move")
		self.ai_treatment(10)
		form = self.desk_doc(name)
		form["scheduled_time"] = str(self.at(11))
		self.assert_refused(self.desk_save(form))
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Appointment", name, "scheduled_time"), self.at(12))

	def test_3_capacity_one_refuses_reopen_into_ai_treatment(self) -> None:
		"""BUG PROOF (must fail on main). Capacity 1. A staff appointment at 11:00 is created while no AI treatment
		exists, then closed. An AI 90-minute treatment is booked at 10:00. Reopening the staff row (status back
		to Open) by savedocs overlaps the running treatment and must be refused, leaving it Closed."""
		set_pool(POOL[:1])
		name = self.staff_insert(11, 0, "staff-reopen")
		closed = self.desk_doc(name)
		closed["status"] = "Closed"
		ok, value = self.desk_save(closed)
		self.assertTrue(ok, value)
		self.ai_treatment(10)
		form = self.desk_doc(name)
		form["status"] = "Open"
		self.assert_refused(self.desk_save(form))
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Appointment", name, "status"), "Closed")

	def test_4_capacity_one_allows_staff_save_at_treatment_end(self) -> None:
		"""Capacity 1. AI 90-minute treatment at 10:00 ends at 11:30 (end-exclusive), so a staff save at 11:30 is free."""
		set_pool(POOL[:1])
		self.ai_treatment(10)
		ok, value = self.desk_save(self.new_form(11, 30, "staff-at-end"))
		self.assertTrue(ok, value)
		frappe.db.rollback()
		self.assertEqual(len(booked(self.at(11, 30))), 1)

	def test_5_capacity_two_allows_staff_save_inside_ai_treatment(self) -> None:
		"""Capacity 2. The AI treatment takes one agent, so a staff save at 11:00 inside it still has a free agent."""
		set_pool(POOL[:2])
		self.ai_treatment(10)
		ok, value = self.desk_save(self.new_form(11, 0, "staff-two-agents"))
		self.assertTrue(ok, value)
		frappe.db.rollback()
		self.assertEqual(len(booked(self.at(11))), 1)

	def test_6_plain_edit_of_overlapping_row_is_allowed(self) -> None:
		"""Capacity 1. The overlap already exists: a staff row at 11:00 (Closed, created while no AI treatment
		existed) overlaps the AI treatment at 10:00. Editing an unrelated plain field by savedocs is not a
		capacity change and must still be allowed."""
		set_pool(POOL[:1])
		name = self.staff_insert(11, 0, "staff-overlap")
		closed = self.desk_doc(name)
		closed["status"] = "Closed"
		ok, value = self.desk_save(closed)
		self.assertTrue(ok, value)
		self.ai_treatment(10)
		form = self.desk_doc(name)
		form["customer_name"] = f"{TAG} renamed"
		ok, value = self.desk_save(form)
		self.assertTrue(ok, value)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Appointment", name, "customer_name"), f"{TAG} renamed")
