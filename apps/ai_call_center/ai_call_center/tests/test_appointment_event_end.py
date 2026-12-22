"""The calendar Event's end must follow a staff move of an AI booking.

The fix is ``GuardedAppointment.sync_calendar_event`` in ``booking_guard.py``.

The AI path sets the booking Event's ``ends_on`` to start plus the treatment's minutes (``booking.insert_appointment``).
ERPNext's ``Appointment.sync_calendar_event`` moves only ``starts_on`` and saves the Event, so a Desk move by staff
leaves the old end behind: ``Event.validate`` refuses a move to a later day (it compares dates only), a later move
on the same day can leave the end before the start, and a move to an earlier day leaves the end too late.

Every staff write goes through the real ``frappe.desk.form.save.savedocs`` route, run in-process on its own
connection. The booking itself is made and confirmed through the real booking tools (``BookingToolsTestCase``),
with two agents in the pool so a capacity check cannot interfere.

Without the fix (main before this PR) the three ``test_bug_proof_*`` cases FAIL (they are not ``expectedFailure``):
next day raises a ``ValidationError``; later the same day and earlier day save, and fail on the Event end.
The two ``test_guard_*`` cases pass either way and must keep passing. With the fix all five pass.

Needs ERPNext 16.64.0 (#152): its ``Appointment.validate_calendar_event`` refuses a save that changes
``calendar_event``, so the end the fix writes can only reach the appointment's own Event. Every move also asserts
that the appointment still links to the same Event.
"""

from __future__ import annotations

import datetime
from typing import Any

import frappe
from frappe.desk.form.save import savedocs
from frappe.utils import get_datetime

from ai_call_center import service_catalogue
from ai_call_center.tests.test_book03_3_tools import BookingToolsTestCase
from ai_call_center.tests.test_book03_capacity import POOL, future_slots, in_connection, set_pool

AI_CODE = "salt-and-cedar-ritual"  # a 90-minute treatment in service_catalogue
MINUTES = 90
BOOKED_AT = datetime.time(10, 0)
LATER_AT = datetime.time(12, 0)  # 120 minutes after BOOKED_AT, so past the booked end (11:30)


def ai_slot_id(start: datetime.datetime) -> str:
	return f"slot-{start:%Y%m%d-%H%M}-{AI_CODE}"


def bookable_days(count: int) -> list[datetime.date]:
	"""The first ``count`` future days on which a 90-minute treatment can start at both 10:00 and 12:00."""
	starts: dict[datetime.date, set[datetime.time]] = {}
	for slot in future_slots(minutes=MINUTES):
		starts.setdefault(slot.date(), set()).add(slot.time())
	days = sorted(day for day, times in starts.items() if {BOOKED_AT, LATER_AT} <= times)
	if len(days) < count:
		raise AssertionError(f"fewer than {count} future working days cover the slots, so these cases cannot run")
	return days[:count]


class TestAppointmentEventEnd(BookingToolsTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.assertEqual(service_catalogue.service(AI_CODE).minutes, MINUTES, "the cases need a 90-minute treatment")
		set_pool(POOL[:2])
		self.earlier_day, self.booked_day, self.next_day = bookable_days(3)
		self.staff = self.residue.user("event-end-desk", ["Sales User"], keys=False)
		self.customer = self.verified_session()

	def ai_booking(self) -> dict[str, Any]:
		"""A 90-minute treatment at 10:00 on the middle day: propose, confirm and book through the AI tools."""
		start = datetime.datetime.combine(self.booked_day, BOOKED_AT)
		slot = ai_slot_id(start)
		token = self.confirmed(self.customer, action="book", slot_id=slot)
		response = self.call("book", self.customer, {"slot_id": slot, "confirmation_token": token})
		self.assertEqual(response.status, 200, response.body)
		booked = response.message["data"]
		booked["calendar_event"] = self.assert_event(booked["appointment_id"], start)
		return booked

	def desk_doc(self, name: str) -> dict[str, Any]:
		"""An existing document as the Desk posts it: the full ``as_dict()`` of a fresh read."""
		frappe.db.rollback()
		return frappe.get_doc("Appointment", name).as_dict()

	def assert_event(self, appointment: str, start: datetime.datetime, event: str | None = None) -> str:
		"""The appointment and its Event start at ``start``; the Event ends one treatment length later.

		With ``event``, the appointment must still link to that same Event. Returns the linked Event's name."""
		frappe.db.rollback()
		row = frappe.db.get_value("Appointment", appointment, ["scheduled_time", "calendar_event"], as_dict=True)
		self.assertEqual(get_datetime(row.scheduled_time), start)
		self.assertTrue(row.calendar_event, "the appointment must link a calendar Event")
		if event is not None:
			self.assertEqual(row.calendar_event, event, "the appointment must keep its own Event")
		values = frappe.db.get_value("Event", row.calendar_event, ["starts_on", "ends_on"], as_dict=True)
		self.assertEqual(get_datetime(values.starts_on), start)
		self.assertEqual(
			get_datetime(values.ends_on),
			start + datetime.timedelta(minutes=MINUTES),
			"the Event end must follow the appointment's new time",
		)
		return row.calendar_event

	def staff_save(self, form: dict[str, Any]) -> tuple[bool, Any]:
		"""Post ``form`` through the real ``savedocs`` route as the staff user, on its own connection."""
		payload = frappe.as_json(form)
		return in_connection(lambda: savedocs(payload, "Save"), user=self.staff.user)

	def staff_move(self, day: datetime.date, time: datetime.time) -> None:
		"""Book through the AI, then move the booking to ``day`` ``time`` by a staff Desk save."""
		booked = self.ai_booking()
		start = datetime.datetime.combine(day, time)
		form = self.desk_doc(booked["appointment_id"])
		form["scheduled_time"] = str(start)
		ok, value = self.staff_save(form)
		if not ok:
			raise AssertionError(f"savedocs must save, but raised {value!r}") from value
		self.assert_event(booked["appointment_id"], start, event=booked["calendar_event"])

	def other_event(self) -> tuple[str, datetime.datetime, datetime.datetime]:
		"""A committed private Event that belongs to no appointment, deleted after the test."""
		starts = datetime.datetime.combine(self.next_day, datetime.time(15, 0))
		ends = starts + datetime.timedelta(minutes=30)
		event = frappe.get_doc(
			{
				"doctype": "Event",
				"subject": "event-end-test unrelated Event",
				"event_type": "Private",
				"starts_on": starts,
				"ends_on": ends,
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.addCleanup(self.delete_event, event.name)
		return event.name, starts, ends

	@staticmethod
	def delete_event(name: str) -> None:
		frappe.db.rollback()
		if frappe.db.exists("Event", name):
			frappe.delete_doc("Event", name, ignore_permissions=True, force=True, delete_permanently=True)
		frappe.db.commit()

	def test_bug_proof_staff_move_to_the_next_day_moves_the_event_end(self) -> None:
		"""BUG PROOF (must fail on main): the stale end is on an earlier date, so the save is refused."""
		self.staff_move(self.next_day, BOOKED_AT)

	def test_bug_proof_staff_move_later_the_same_day_moves_the_event_end(self) -> None:
		"""BUG PROOF (must fail on main): the save succeeds and the Event ends (11:30) before it starts (12:00)."""
		self.staff_move(self.booked_day, LATER_AT)

	def test_bug_proof_staff_move_to_an_earlier_day_moves_the_event_end(self) -> None:
		"""BUG PROOF (must fail on main): the save succeeds and the Event still ends on the old, later day."""
		self.staff_move(self.earlier_day, BOOKED_AT)

	def test_guard_staff_save_cannot_relink_the_calendar_event(self) -> None:
		"""Passes on main with #152. A staff save that moves the booking AND points it at another Event is refused by
		ERPNext's ``validate_calendar_event``, so the other Event keeps its times and the booking keeps its own Event."""
		booked = self.ai_booking()
		booked_start = datetime.datetime.combine(self.booked_day, BOOKED_AT)
		other, other_starts, other_ends = self.other_event()
		form = self.desk_doc(booked["appointment_id"])
		form["calendar_event"] = other
		form["scheduled_time"] = str(datetime.datetime.combine(self.next_day, BOOKED_AT))
		ok, value = self.staff_save(form)
		self.assertFalse(ok, "a save that changes calendar_event must be refused")
		self.assertIsInstance(value, frappe.ValidationError)
		self.assertIn("cannot be set by hand", str(value))
		frappe.db.rollback()
		values = frappe.db.get_value("Event", other, ["starts_on", "ends_on"], as_dict=True)
		self.assertEqual(get_datetime(values.starts_on), other_starts, "the other Event's start must not change")
		self.assertEqual(get_datetime(values.ends_on), other_ends, "the other Event's end must not change")
		self.assert_event(booked["appointment_id"], booked_start, event=booked["calendar_event"])

	def test_guard_ai_reschedule_sets_the_event_end(self) -> None:
		"""Passes on main. The AI path's own reschedule (to the next day) sets the Event end itself."""
		booked = self.ai_booking()
		start = datetime.datetime.combine(self.next_day, BOOKED_AT)
		slot = ai_slot_id(start)
		token = self.confirmed(
			self.customer,
			action="reschedule",
			slot_id=slot,
			appointment_id=booked["appointment_id"],
			expected_version=booked["version"],
		)
		response = self.call(
			"reschedule",
			self.customer,
			{
				"appointment_id": booked["appointment_id"],
				"new_slot_id": slot,
				"expected_version": booked["version"],
				"confirmation_token": token,
			},
		)
		self.assertEqual(response.status, 200, response.body)
		self.assert_event(booked["appointment_id"], start, event=booked["calendar_event"])
