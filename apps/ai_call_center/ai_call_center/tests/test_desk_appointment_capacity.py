"""Desk appointment saves must respect the AI treatment length (BOOK-03 capacity, S3-1). FAILING TESTS (step 1).

An AI treatment occupies ``[start, start + minutes)`` (``booking.require_free``, ``_open_intervals`` and
``peak``). A Desk save only gets ERPNext's native check (``count_overlapping_appointments``), which uses one
global ``appointment_duration`` on START times. So a staff save can overlap a running 90-minute treatment
and still succeed. ``booking_guard.appointment_validate`` checks AI principals and protected fields only.

Every write under test goes through the real ``frappe.desk.form.save.savedocs`` route, run in-process on its
own connection, with the document shaped as the Desk sends it (:meth:`new_form`, :meth:`desk_doc`).

Expected on current main: cases 1, 2, 3, 8, 9, 10 and 12 are BUG PROOFS and must FAIL because the capacity check does
not refuse (the save succeeds). They are not ``expectedFailure``. Cases 4 to 7, 11, 13 and 14 pin behaviour that
passes on main and must keep passing.

The AI treatment is written inside ``booking_guard.ai_booking_write()`` with a 90-minute ``ai_service_code``,
as ``booking.insert_appointment`` does. Times are on the first future working day whose availability covers
10:00 to 13:00 (``working_day``), so the cases do not depend on the calendar of the day they run.
"""

from __future__ import annotations

import contextvars
import datetime
import json
import threading
from typing import Any
from unittest.mock import patch

import frappe
from frappe.desk.form.save import savedocs
from frappe.utils import add_days, cint, getdate, to_timedelta
from frappe.utils.data import get_system_timezone

from ai_call_center import booking_guard, service_catalogue
from ai_call_center.tests.support import SITE, Response, http
from ai_call_center.tests.test_book03_capacity import (
	CAPACITY_ERROR,
	POOL,
	SETTINGS,
	TAG,
	BookingCapacityTestCase,
	Outcome,
	appointment,
	booked,
	in_connection,
	insert_action,
	is_capacity_error,
	is_snapshot_conflict,
	isolation_settings,
	run_action,
	set_pool,
	wait_for_capacity_lock_statements,
)

AI_CODE = "salt-and-cedar-ritual"  # a 90-minute treatment in service_catalogue
PORTAL_ROUTE = "/api/method/erpnext.www.book_appointment.index.create_appointment"  # native web booking, Guest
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
		minutes = service_catalogue.service(AI_CODE).minutes
		self.assertEqual(minutes, 90, "the scenarios need a 90-minute treatment")
		duration = cint(frappe.db.get_single_value(SETTINGS, "appointment_duration"))
		self.assertLess(
			duration,
			60,
			"the native appointment_duration must stay under 60 minutes, so ERPNext's start-time count cannot see "
			"a 10:00 treatment from an 11:00 save; a refusal at 11:00 then comes only from the new check",
		)
		self.day = working_day()
		self.staff = self.residue.user("book03-desk", ["Sales User"], keys=False)

	def at(self, hour: int, minute: int = 0) -> datetime.datetime:
		return datetime.datetime.combine(self.day, datetime.time(hour, minute))

	def ai_values(self, hour: int, label: str) -> dict[str, Any]:
		return appointment(self.at(hour), label, ai_service_code=AI_CODE)

	def ai_treatment(self, hour: int) -> str:
		"""An AI-booked 90-minute treatment at ``hour``:00, written inside ``ai_booking_write`` like the AI path."""

		def act() -> str:
			with booking_guard.ai_booking_write():
				doc = frappe.get_doc(self.ai_values(hour, "ai-treatment"))
				doc.insert()
			return str(doc.name)

		ok, value = in_connection(act)
		self.assertTrue(ok, value)
		return value

	def staff_insert(self, hour: int, minute: int, label: str) -> str:
		ok, value = run_action(insert_action(self.at(hour, minute), label), user=self.staff.user)
		self.assertTrue(ok, value)
		return value

	def existing_overlap(self, label: str) -> str:
		"""An OPEN staff row at 11:00 that already overlaps an AI treatment at 10:00 (capacity 1). The staff row
		is written while no AI treatment exists; the treatment is then added while the pool holds two agents."""
		set_pool(POOL[:1])
		name = self.staff_insert(11, 0, label)
		set_pool(POOL[:2])
		self.ai_treatment(10)
		set_pool(POOL[:1])
		self.assertEqual(frappe.db.get_value("Appointment", name, "status"), "Open")
		return name

	def desk_doc(self, name: str) -> dict[str, Any]:
		"""An existing document as the Desk posts it: the full ``as_dict()`` of a fresh read (with ``modified``
		for ``check_if_latest``), plus ``_assign``.

		``as_dict()`` leaves ``_assign`` out, and ERPNext's ``Appointment.on_update`` reads ``self._assign``
		unconditionally for a saved row, so without the key ``savedocs`` raises ``AttributeError`` before any
		capacity outcome can be observed. The stored value is carried so these cases test capacity only.

		The ``_assign`` carry is a workaround for ERPNext 16.63.0 (the pin in ``deploy/pins.json``). Upstream
		commit 46313d13 ("fix(crm): read appointment assignees from the database on save", in v16.64.0) removes
		the need for it. The ERPNext 16.64.0 pin-bump PR, or whichever PR merges second, removes this carry."""
		frappe.db.rollback()
		doc = frappe.get_doc("Appointment", name)
		return {**doc.as_dict(), "_assign": doc.get("_assign")}

	def new_form(self, hour: int, minute: int, label: str) -> dict[str, Any]:
		"""A new document as the Desk posts it: ``new_doc`` defaults, ``__islocal`` and a ``new-...`` name."""
		doc = frappe.new_doc("Appointment")
		doc.update(appointment(self.at(hour, minute), label))
		return {**doc.as_dict(), "__islocal": 1, "name": f"new-appointment-{frappe.generate_hash(length=10)}"}

	def desk_save(self, form: dict[str, Any], *, user: str | None = None) -> Outcome:
		"""Save ``form`` through the Desk ``savedocs`` route (staff user by default), on its own connection."""
		payload = frappe.as_json(form)
		return in_connection(lambda: savedocs(payload, "Save"), user=user or self.staff.user)

	def assert_allowed(self, outcome: Outcome) -> None:
		ok, value = outcome
		if not ok:
			raise AssertionError(f"savedocs must save, but raised {value!r}") from value

	def assert_refused(self, outcome: Outcome) -> None:
		ok, value = outcome
		if ok:
			self.fail("capacity check did not refuse: savedocs saved a row that overlaps the AI treatment")
		if not is_capacity_error(value):
			message = f"savedocs raised something other than {CAPACITY_ERROR!r}: {value!r}"
			raise AssertionError(message) from value

	def test_1_capacity_one_refuses_new_staff_save_inside_ai_treatment(self) -> None:
		"""BUG PROOF (must fail on main). Capacity 1. AI 90-minute treatment at 10:00 (ends 11:30). A staff
		savedocs of a NEW appointment at 11:00 overlaps it by 30 minutes, so it must be refused and no row
		written. On main the native window (10:30 to 11:30 on start times) misses 10:00, so it is saved."""
		set_pool(POOL[:1])
		self.ai_treatment(10)
		self.assert_refused(self.desk_save(self.new_form(11, 0, "staff-new-11")))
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
		self.assert_allowed(self.desk_save(closed))
		self.ai_treatment(10)
		form = self.desk_doc(name)
		form["status"] = "Open"
		self.assert_refused(self.desk_save(form))
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Appointment", name, "status"), "Closed")

	def test_4_capacity_one_allows_staff_save_at_treatment_end(self) -> None:
		"""Passes on main. Capacity 1. AI 90-minute treatment at 10:00 ends at 11:30 (end-exclusive), so a staff
		save at 11:30 is free."""
		set_pool(POOL[:1])
		self.ai_treatment(10)
		self.assert_allowed(self.desk_save(self.new_form(11, 30, "staff-at-end")))
		self.assertEqual(len(booked(self.at(11, 30))), 1)

	def test_5_capacity_two_allows_staff_save_inside_ai_treatment(self) -> None:
		"""Passes on main. Capacity 2. The AI treatment takes one agent, so a staff save at 11:00 inside it still
		has a free agent."""
		set_pool(POOL[:2])
		self.ai_treatment(10)
		self.assert_allowed(self.desk_save(self.new_form(11, 0, "staff-two-agents")))
		self.assertEqual(len(booked(self.at(11))), 1)

	def test_6_plain_edit_of_existing_open_overlap_is_allowed(self) -> None:
		"""Passes on main. Capacity 1. An OPEN staff row at 11:00 already overlaps the AI treatment at 10:00.
		Editing an unrelated plain field by savedocs is not a capacity change and must still be allowed."""
		name = self.existing_overlap("staff-overlap")
		form = self.desk_doc(name)
		form["customer_name"] = f"{TAG} renamed"
		self.assert_allowed(self.desk_save(form))
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Appointment", name, "customer_name"), f"{TAG} renamed")

	def test_7_closing_existing_open_overlap_is_allowed(self) -> None:
		"""Passes on main. Capacity 1. The existing open overlapping row can always be closed by savedocs."""
		name = self.existing_overlap("staff-close")
		form = self.desk_doc(name)
		form["status"] = "Closed"
		self.assert_allowed(self.desk_save(form))
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Appointment", name, "status"), "Closed")

	def test_8_desk_save_waiting_on_the_capacity_lock_is_refused_after_the_ai_commit(self) -> None:
		"""BUG PROOF (must fail on main). Capacity 1, two real connections (see :meth:`race_against_ai_commit`).
		After the AI treatment commits, the waiting staff savedocs at 11:00 must be refused with the capacity
		error. On main it is saved.

		OFF is set explicitly so the waiting save deterministically reaches the capacity check. Case 10 covers
		ON, the server default."""
		results = self.race_against_ai_commit("OFF")
		self.assert_allowed(results["ai"])
		self.assert_refused(results["desk"])
		self.assertEqual(booked(self.at(11)), [], "a refused save writes no row")
		self.assertEqual(len(booked(self.at(10))), 1)

	def race_against_ai_commit(self, isolation: str) -> dict[str, Outcome]:
		"""Capacity 1, two real connections. A (the AI path) takes the native capacity lock, inserts a 90-minute
		treatment at 10:00 and holds its transaction. B, a staff savedocs at 11:00, waits on that lock. Once A
		commits, the outcomes are returned under ``ai`` and ``desk``. B sets ``innodb_snapshot_isolation`` to
		``isolation`` when the server supports it."""
		from erpnext.crm.doctype.appointment.appointment import lock_booking_capacity

		if isolation not in ("OFF", "ON"):
			raise ValueError(isolation)
		set_pool(POOL[:1])
		payload = frappe.as_json(self.new_form(11, 0, "staff-race"))
		ai_values = self.ai_values(10, "ai-race")
		site, sites_path, staff = SITE(), frappe.local.sites_path, self.staff.user
		holding, release, saving = threading.Event(), threading.Event(), threading.Event()
		connections: dict[str, int] = {}
		results: dict[str, Outcome] = {}

		def run(key: str, user: str, act: Any, started: threading.Event) -> None:
			try:
				frappe.init(site, sites_path=sites_path)
				frappe.connect()
				try:
					frappe.set_user(user)
					connections[key] = int(frappe.db.sql("SELECT CONNECTION_ID()")[0][0])
					act()
					frappe.db.commit()
					results[key] = (True, None)
				finally:
					frappe.db.rollback()
					frappe.destroy()
			except BaseException as exc:  # surfaced by the test thread
				results[key] = (False, exc)
			finally:
				started.set()

		def ai_write() -> None:
			lock_booking_capacity()
			with booking_guard.ai_booking_write():
				frappe.get_doc(ai_values).insert()
			holding.set()
			release.wait(120)

		def desk_write() -> None:
			if isolation_settings()[0]:
				frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {isolation}")
			saving.set()
			savedocs(payload, "Save")

		ai_args = ("ai", "Administrator", ai_write, holding)
		desk_args = ("desk", staff, desk_write, saving)
		ai = threading.Thread(target=run, args=ai_args, context=contextvars.Context())
		desk = threading.Thread(target=run, args=desk_args, context=contextvars.Context())
		ai.start()
		try:
			self.assertTrue(holding.wait(60), "the AI path never wrote its treatment")
			self.assertNotIn("ai", results, results)  # A is still inside its transaction
			desk.start()
			self.assertTrue(saving.wait(60), "the Desk save never started")
			self.assertNotIn("desk", results, results)
			wait_for_capacity_lock_statements({connections["desk"]}, connections["ai"])
		finally:
			release.set()
			ai.join(60)
			if desk.ident is not None:
				desk.join(60)
		self.assertFalse(ai.is_alive() or desk.is_alive(), "a race thread did not finish")
		return results

	def test_9_administrator_save_inside_ai_treatment_is_refused(self) -> None:
		"""BUG PROOF (must fail on main). Capacity 1. Non-AI writers get the same check: ``Administrator`` saving
		a new appointment at 11:00 over the AI treatment must be refused."""
		set_pool(POOL[:1])
		self.ai_treatment(10)
		self.assert_refused(self.desk_save(self.new_form(11, 0, "admin-new-11"), user="Administrator"))
		self.assertEqual(booked(self.at(11)), [], "a refused save writes no row")

	def test_10_desk_save_waiting_on_the_capacity_lock_under_snapshot_isolation_on(self) -> None:
		"""BUG PROOF (must fail on main). The race of case 8 with ``innodb_snapshot_isolation`` ON, the server
		default. Under ON a waiter that read before the AI commit can end in MariaDB 1020 (``QueryDeadlockError``)
		instead of reaching the capacity check, so either outcome is accepted: the capacity error, or 1020 (which
		is never mapped to the capacity message). On main the save succeeds, which fails the case. In both
		accepted outcomes no staff row is written and the AI treatment remains."""
		if not isolation_settings()[0]:
			self.skipTest("innodb_snapshot_isolation is not supported on this server")
		results = self.race_against_ai_commit("ON")
		self.assert_allowed(results["ai"])
		ok, value = results["desk"]
		if ok:
			self.fail("capacity check did not refuse: savedocs saved a row that overlaps the AI treatment")
		if not (is_capacity_error(value) or is_snapshot_conflict(value)):
			message = f"savedocs raised neither {CAPACITY_ERROR!r} nor MariaDB 1020: {value!r}"
			raise AssertionError(message) from value
		self.assertEqual(booked(self.at(11)), [], "a refused save writes no row")
		self.assertEqual(len(booked(self.at(10))), 1, "the AI treatment remains")

	def test_11_close_and_move_in_one_save_is_allowed(self) -> None:
		"""Passes on main. Capacity 1. A staff row at 12:00 is moved to 11:00 and closed in ONE savedocs, while an AI
		treatment runs 10:00 to 11:30. A Closed row holds no capacity, so the save must succeed and persist both
		changes."""
		set_pool(POOL[:1])
		name = self.staff_insert(12, 0, "staff-close-move")
		self.ai_treatment(10)
		form = self.desk_doc(name)
		form["scheduled_time"] = str(self.at(11))
		form["status"] = "Closed"
		self.assert_allowed(self.desk_save(form))
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Appointment", name, "scheduled_time"), self.at(11))
		self.assertEqual(frappe.db.get_value("Appointment", name, "status"), "Closed")

	def portal_book(self, hour: int, minute: int, label: str) -> tuple[Response, Any]:
		"""POST the native web booking route, anonymously (Guest, no cookies), with the portal switched on for this
		test only. ERPNext's ``create_appointment`` inserts the Appointment as ``Unverified`` and sends a
		confirmation e-mail; that e-mail is patched here so the Email Queue check in ``tearDown`` holds."""
		frappe.db.set_single_value(SETTINGS, "enable_appointment_portal", 1)
		frappe.db.commit()
		frappe.clear_document_cache(SETTINGS, SETTINGS)
		self.addCleanup(self.disable_portal)
		slot = self.at(hour, minute)
		payload = {
			"date": slot.date().isoformat(),
			"time": slot.time().isoformat(),
			"tz": get_system_timezone(),
			"contact": json.dumps({"name": f"{TAG} {label}", "email": "alex.rivera@example.test"}),
		}
		with patch.object(frappe, "sendmail") as sendmail:
			response = http("POST", PORTAL_ROUTE, data=payload)
		return response, sendmail

	def disable_portal(self) -> None:
		frappe.db.rollback()
		frappe.db.set_single_value(SETTINGS, "enable_appointment_portal", 0)
		frappe.db.commit()
		frappe.clear_document_cache(SETTINGS, SETTINGS)

	def test_12_portal_web_booking_inside_ai_treatment_is_refused(self) -> None:
		"""BUG PROOF (must fail on main). Capacity 1. AI 90-minute treatment at 10:00 (ends 11:30). A web booking at
		11:00 through the native portal route (Guest) must be refused with the capacity error, and no row written.
		On main ERPNext's native count (start times, 30-minute duration) misses the 10:00 treatment, so it saves."""
		set_pool(POOL[:1])
		self.ai_treatment(10)
		response, _ = self.portal_book(11, 0, "portal-refused")
		self.assertNotEqual(response.status, 200, "the portal booking inside the treatment must not succeed")
		self.assertIn(CAPACITY_ERROR, str(response.body))
		self.assertEqual(booked(self.at(11)), [], "a refused save writes no row")

	def test_13_portal_web_booking_at_treatment_end_is_accepted(self) -> None:
		"""Passes on main. Capacity 1. AI treatment 10:00 to 11:30 (end-exclusive). A web booking at 11:30 through the
		native portal route is accepted as an Unverified appointment."""
		set_pool(POOL[:1])
		self.ai_treatment(10)
		response, sendmail = self.portal_book(11, 30, "portal-at-end")
		self.assertEqual(response.status, 200, response.body)
		rows = booked(self.at(11, 30))
		self.assertEqual(len(rows), 1, "the accepted portal booking is written once")
		self.assertEqual(rows[0].status, "Unverified")
		self.assertEqual(sendmail.call_count, 1, "the native confirmation e-mail is the one e-mail attempted")

	def test_14_empty_pool_staff_save_inside_ai_treatment_is_allowed(self) -> None:
		"""Passes on main. An empty agent list means unlimited capacity, as natively, so a staff save at 11:00 inside
		the AI treatment is not refused by the new check."""
		set_pool([])
		self.ai_treatment(10)
		self.assert_allowed(self.desk_save(self.new_form(11, 0, "staff-empty-pool")))
		self.assertEqual(len(booked(self.at(11))), 1)
