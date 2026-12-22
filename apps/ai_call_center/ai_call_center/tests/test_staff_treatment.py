"""Staff pick the treatment on an Appointment (``Appointment.staff_service_code``).

One ``test_ruling_*`` case per owner ruling, plus the capacity, value and form contracts. The verified-session and
staff fixtures come from ``BookingToolsTestCase``; rows made here carry the ``BOOK03 `` customer name, so its
cleanup removes them.
"""

from __future__ import annotations

import datetime
import json
from typing import Any

import frappe
from frappe.desk.form.assign_to import clear as clear_assignments
from frappe.utils import cint, get_datetime, to_timedelta

from ai_call_center import booking_guard, booking_setup, service_catalogue
from ai_call_center.boundary import ProtectedRecordError
from ai_call_center.tests.support import Principal, Response, http
from ai_call_center.tests.test_book03_3_tools import (
	OTHER_CUSTOMER,
	REASON,
	SEED_CUSTOMER,
	BookingToolsTestCase,
)
from ai_call_center.tests.test_book03_capacity import (
	POOL,
	SETTINGS,
	Outcome,
	appointment,
	in_connection,
	is_capacity_error,
	set_pool,
)

FIELD = "staff_service_code"
SHORT = "sunrise-sound-bath"  # 45 minutes
LONG = "salt-and-cedar-ritual"  # 90 minutes
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def minutes(count: int) -> datetime.timedelta:
	return datetime.timedelta(minutes=count)


def sid(start: datetime.datetime, code: str) -> str:
	return f"slot-{start:%Y%m%d-%H%M}-{code}"


def closing_time(day: datetime.date) -> datetime.datetime:
	rows = frappe.get_cached_doc(SETTINGS).availability_of_slots
	ends = [to_timedelta(row.to_time) for row in rows if row.day_of_week == WEEKDAYS[day.weekday()]]
	return datetime.datetime.combine(day, datetime.time()) + max(ends)


class TestStaffTreatment(BookingToolsTestCase):
	def staff_row(
		self, start: datetime.datetime, code: str | None, label: str = "staff", party: str = SEED_CUSTOMER
	) -> str:
		"""A booking staff made for the seeded customer (or ``party``), written through the native controller."""
		values = appointment(start, label, party=party)
		if code:
			values[FIELD] = code
		ok, value = in_connection(lambda: str(frappe.get_doc(values).insert().name))
		self.assertTrue(ok, value)
		return value

	def staff_save(self, name: str, **values: Any) -> Outcome:
		def act() -> None:
			doc = frappe.get_doc("Appointment", name)
			doc.update(values)
			doc.save()

		return in_connection(act)

	def offers(self, session: dict[str, str], day: datetime.date, code: str = SHORT) -> set[str]:
		response = self.call("find_slots", session, {"service_code": code, "local_date": day.isoformat()})
		self.assertEqual(response.status, 200, response.body)
		return {slot["slot_id"] for slot in response.message["data"]["slots"]}

	def version(self, name: str) -> str:
		return str(self.appointment(name).modified)

	def rest(
		self, who: Principal | dict[str, str], method: str, path: str, body: dict[str, Any]
	) -> tuple[Response, list[Any]]:
		auth = who.auth if isinstance(who, Principal) else who
		correlation = self.residue.correlation("staff-treatment")
		response = http(method, path, headers={**auth, **correlation}, json_body=body)
		return response, self.residue.audit_by_correlation(correlation["X-Correlation-ID"])

	@staticmethod
	def warnings(response: Response) -> list[str]:
		messages = [json.loads(m) for m in json.loads(response.body.get("_server_messages") or "[]")]
		return [m["message"] for m in messages if m.get("indicator") == "orange"]

	def ai_row(self, start: datetime.datetime, code: str, label: str = "ai") -> str:
		"""A booking with an AI service code (as the AI and the synthetic data loader write it)."""
		values = appointment(start, label, party=SEED_CUSTOMER, ai_service_code=code)

		def act() -> str:
			with booking_guard.ai_booking_write():
				return str(frappe.get_doc(values).insert().name)

		ok, value = in_connection(act)
		self.assertTrue(ok, value)
		return value

	def assign(self, name: str, agent: str) -> None:
		"""Put the booking on ``agent``, whoever the native controller picked."""

		def act() -> None:
			clear_assignments("Appointment", name, ignore_permissions=True)
			frappe.get_doc("Appointment", name).assign_agent(agent)

		ok, value = in_connection(act)
		self.assertTrue(ok, value)

	@staticmethod
	def assigned(name: str) -> list[str]:
		frappe.db.rollback()
		return frappe.parse_json(frappe.db.get_value("Appointment", name, "_assign") or "[]")

	def participants(self, name: str) -> list[tuple[str, str]]:
		event = self.appointment(name).calendar_event
		rows = frappe.get_all(
			"Event Participants",
			filters={"parent": event},
			fields=["reference_doctype", "reference_docname"],
			order_by="idx asc",
		)
		return [(row.reference_doctype, row.reference_docname) for row in rows]

	@staticmethod
	def todos(name: str, status: str) -> set[str]:
		frappe.db.rollback()
		filters = {"reference_type": "Appointment", "reference_name": name, "status": status}
		return set(frappe.get_all("ToDo", filters=filters, pluck="allocated_to"))

	@staticmethod
	def open_todo_names(name: str) -> list[str]:
		frappe.db.rollback()
		filters = {"reference_type": "Appointment", "reference_name": name, "status": "Open"}
		return frappe.get_all("ToDo", filters=filters, pluck="name")

	# --- the owner's rulings ---------------------------------------------------------------------------

	def test_ruling_i_ai_cannot_reschedule_a_staff_booking(self) -> None:
		session = self.verified_session()
		start, later, third = next(self.slots), next(self.slots), next(self.slots)
		name = self.staff_row(start, SHORT)
		body = {
			"action": "reschedule",
			"appointment_id": name,
			"slot_id": sid(later, SHORT),
			"expected_version": self.version(name),
		}
		response = self.call("propose_booking", session, body)
		self.assertRefused(response, 403, "policy_refused", "staff_booking_not_reschedulable")
		# AI cancel of a staff row is unchanged.
		self.propose_ok(
			session, action="cancel", appointment_id=name, expected_version=self.version(name), reason=REASON
		)

		# Execution refuses too: an AI row that is a staff row by the time the confirmed move runs.
		set_pool(POOL[:2])
		booked = self.book_ok(session, later)
		token = self.confirmed(
			session,
			action="reschedule",
			slot_id=sid(third, SHORT),
			appointment_id=booked["appointment_id"],
			expected_version=booked["version"],
		)
		frappe.db.rollback()
		frappe.db.set_value(
			"Appointment",
			booked["appointment_id"],
			{"ai_service_code": None, FIELD: SHORT},
			update_modified=False,
		)
		frappe.db.commit()
		response = self.call(
			"reschedule",
			session,
			{
				"appointment_id": booked["appointment_id"],
				"new_slot_id": sid(third, SHORT),
				"expected_version": booked["version"],
				"confirmation_token": token,
			},
		)
		self.assertRefused(response, 403, "policy_refused", "staff_booking_not_reschedulable")
		self.assertEqual(get_datetime(self.appointment(booked["appointment_id"]).scheduled_time), later)

	def test_ruling_ii_staff_treatment_past_closing_time_warns_but_saves(self) -> None:
		set_pool(POOL[:2])
		day = next(self.slots).date()
		closing = closing_time(day)
		staff = self.residue.user("staff-treatment-late", ["Sales User"])
		for label, start, expected in (("fits", closing - minutes(90), 0), ("late", closing - minutes(30), 1)):
			with self.subTest(label):
				body = appointment(start, label, **{FIELD: LONG})
				response, _ = self.rest(staff, "POST", "/api/resource/Appointment", body)
				self.assertEqual(response.status, 200, response.body)
				warnings = self.warnings(response)
				self.assertEqual(len(warnings), expected, warnings)
				self.assertEqual(self.appointment(response.body["data"]["name"]).get(FIELD), LONG)
		self.assertIn(f"{closing + minutes(60):%H:%M}", warnings[0])  # when the treatment ends
		self.assertIn(f"{closing:%H:%M}", warnings[0])  # when closing time is

	def test_ruling_iii_staff_cannot_change_the_treatment_on_an_ai_booking(self) -> None:
		session = self.verified_session()
		name = self.book_ok(session, next(self.slots))["appointment_id"]
		staff = self.residue.user("staff-treatment-ai", ["Sales User"])
		for who, label in ((staff, "staff"), (self.admin_auth(), "administrator")):
			with self.subTest(label):
				response, rows = self.rest(who, "PUT", f"/api/resource/Appointment/{name}", {FIELD: LONG})
				self.assertEqual(response.status, 403, response.body)
				self.assertEqual([r.reason for r in rows], [f"protected_field_update:{FIELD}"])
				self.assertFalse(self.appointment(name).get(FIELD))

		# A row with a service code and no AI operation (as the synthetic data loader writes it) is covered too.
		values = appointment(next(self.slots), "loader", ai_service_code=SHORT)

		def loader_row() -> str:
			with booking_guard.ai_booking_write():
				return str(frappe.get_doc(values).insert().name)

		ok, loader = in_connection(loader_row)
		self.assertTrue(ok, loader)
		ok, value = self.staff_save(loader, **{FIELD: LONG})
		self.assertFalse(ok, "a treatment on a row with an AI service code must be refused")
		self.assertIsInstance(value, ProtectedRecordError)

	def test_ruling_iv_existing_rows_are_not_backfilled_and_count_30_minutes(self) -> None:
		self.assertEqual(cint(frappe.db.get_single_value(SETTINGS, "appointment_duration")), 30)
		session = self.verified_session()
		start = next(self.slots)
		name = self.staff_row(start, None)
		booking_setup.setup()  # the after_migrate step
		ok, value = self.staff_save(name, customer_details="synthetic staff note")
		self.assertTrue(ok, value)
		self.assertFalse(self.appointment(name).get(FIELD))
		offers = self.offers(session, start.date())
		self.assertNotIn(sid(start, SHORT), offers)
		self.assertIn(sid(start + minutes(30), SHORT), offers)

	def test_ruling_vi_other_is_never_bookable_by_the_ai(self) -> None:
		self.assertNotIn("other", service_catalogue.BY_CODE)
		session = self.verified_session()
		start = next(self.slots)
		found = self.call("find_slots", session, {"service_code": "other", "local_date": str(start.date())})
		self.assertEqual(found.status, 400, found.body)
		body = {"action": "book", "slot_id": sid(start, "other")}
		self.assertEqual(self.call("propose_booking", session, body).status, 400)
		# A staff "Other" row is a fixed 30 minutes.
		self.staff_row(start, "other")
		offers = self.offers(session, start.date())
		self.assertNotIn(sid(start, SHORT), offers)
		self.assertIn(sid(start + minutes(30), SHORT), offers)

	def test_ruling_v_only_a_verified_customer_is_told_the_staff_treatment(self) -> None:
		set_pool(POOL[:2])
		session = self.verified_session()
		named = self.staff_row(next(self.slots), LONG, "named")
		other = self.staff_row(next(self.slots), "other", "other")
		blank = self.staff_row(next(self.slots), None, "blank")
		response = self.call("get_my_appointments", session)
		self.assertEqual(response.status, 200, response.body)
		told = {a["appointment_id"]: a["service_code"] for a in response.message["data"]["appointments"]}
		self.assertEqual((told[named], told[other], told[blank]), (LONG, None, None))
		_session_id, anonymous = self.session()
		refused = self.call("get_my_appointments", anonymous)
		self.assertRefused(refused, 403, "policy_refused", "verification_required")

	def test_ruling_v_another_customers_staff_booking_is_not_in_the_answer(self) -> None:
		set_pool(POOL[:2])
		session = self.verified_session()
		own = self.staff_row(next(self.slots), SHORT, "own")
		next(self.slots)
		theirs = self.staff_row(next(self.slots), LONG, "theirs", party=OTHER_CUSTOMER)
		row = self.appointment(theirs)
		self.assertEqual((row.party, row.status, row.get(FIELD)), (OTHER_CUSTOMER, "Open", LONG))
		response = self.call("get_my_appointments", session)
		self.assertEqual(response.status, 200, response.body)
		told = {a["appointment_id"]: a["service_code"] for a in response.message["data"]["appointments"]}
		self.assertEqual(told.get(own), SHORT)
		self.assertNotIn(theirs, told)
		self.assertNotIn(LONG, told.values())

	# --- capacity, values and the Desk form -------------------------------------------------------------

	def test_staff_treatment_length_holds_capacity(self) -> None:
		session = self.verified_session()
		start = next(self.slots)
		self.staff_row(start, LONG)
		offers = self.offers(session, start.date())
		self.assertNotIn(sid(start + minutes(60), SHORT), offers)
		self.assertIn(sid(start + minutes(90), SHORT), offers)

	def test_only_a_longer_treatment_is_capacity_checked_again(self) -> None:
		start = next(self.slots)
		first = self.staff_row(start, None, "first")
		self.staff_row(start + minutes(60), None, "second")
		ok, value = self.staff_save(first, **{FIELD: LONG})
		self.assertFalse(ok, "lengthening into a full interval must be refused")
		self.assertTrue(is_capacity_error(value), value)
		# An existing overlap stays editable: unrelated edits, shortening and clearing all save.
		set_pool(POOL[:2])
		ok, value = self.staff_save(first, **{FIELD: LONG})
		self.assertTrue(ok, value)
		set_pool(POOL[:1])
		for values in ({"customer_details": "synthetic staff note"}, {FIELD: SHORT}, {FIELD: ""}):
			with self.subTest(values=values):
				ok, value = self.staff_save(first, **values)
				self.assertTrue(ok, value)

	def test_a_treatment_outside_the_list_is_refused(self) -> None:
		name = self.staff_row(next(self.slots), None)
		ok, value = self.staff_save(name, **{FIELD: "no-such-treatment"})
		self.assertFalse(ok)
		self.assertIsInstance(value, frappe.ValidationError)

	def test_form_field_contract_after_a_repeated_setup(self) -> None:
		booking_setup.setup()
		booking_setup.setup()
		frappe.clear_cache(doctype="Appointment")
		meta = frappe.get_meta("Appointment")
		field = meta.get_field(FIELD)
		self.assertEqual((field.label, field.fieldtype), ("Treatment", "Select"))
		codes = [service.code for service in service_catalogue.SPA_SERVICES]
		self.assertEqual(field.options.split("\n"), ["", *codes, "other"])
		self.assertTrue(field.mandatory_depends_on)
		self.assertEqual(cint(meta.quick_entry), 0, "quick entry would skip the form's required rule")
		self.assertNotIn(FIELD, booking_setup.AI_APPOINTMENT_FIELDS)
		boot = frappe._dict()
		booking_setup.boot_treatments(boot)
		names = [[service.code, service.name] for service in service_catalogue.SPA_SERVICES]
		self.assertEqual(boot.acc_treatments, [*names, ["other", "Other (30 minutes)"]])

	# --- an agent is never on two bookings that overlap by treatment length -----------------------------

	def test_auto_assign_skips_an_agent_in_a_longer_treatment(self) -> None:
		x, y = POOL[:2]
		set_pool(POOL[:2])
		base = next(self.slots)
		self.assign(self.ai_row(base, LONG), x)  # 90 minutes
		# y is the busier agent of the day, so only the overlap can keep x off the next booking.
		for offset in (180, 240):
			self.assign(self.staff_row(base + minutes(offset), None, f"load-{offset}"), y)
		new = self.staff_row(base + minutes(60), None, "new")
		self.assertEqual(self.assigned(new), [y])

	def test_extending_a_booking_into_an_overlap_reassigns_it(self) -> None:
		x, y = POOL[:2]
		set_pool(POOL[:2])
		base = next(self.slots)
		first = self.staff_row(base, None, "first")
		second = self.staff_row(base + minutes(60), None, "second")
		self.assign(first, x)
		self.assign(second, x)
		participants = self.participants(first)
		ok, value = self.staff_save(first, **{FIELD: LONG})
		self.assertTrue(ok, value)
		self.assertEqual((self.assigned(first), self.assigned(second)), ([y], [x]))
		# The ToDo follows as natively; the Event participants are written at creation only, as natively.
		self.assertEqual(self.todos(first, "Open"), {y})
		self.assertIn(x, self.todos(first, "Cancelled"))
		self.assertEqual(self.participants(first), participants)

	def test_moving_a_booking_into_a_longer_treatment_reassigns_it(self) -> None:
		x, y = POOL[:2]
		set_pool(POOL[:2])
		base = next(self.slots)
		longer = self.staff_row(base, LONG, "longer")
		moved = self.staff_row(base + minutes(180), None, "moved")
		self.assign(longer, x)
		self.assign(moved, x)
		ok, value = self.staff_save(moved, scheduled_time=str(base + minutes(60)))
		self.assertTrue(ok, value)
		self.assertEqual((self.assigned(moved), self.assigned(longer)), ([y], [x]))
		self.assertEqual(self.todos(moved, "Open"), {y})

	def assert_event_interval(self, name: str, start: datetime.datetime, length: int) -> None:
		frappe.db.rollback()
		event = self.appointment(name).calendar_event
		times = frappe.db.get_value("Event", event, ["starts_on", "ends_on"], as_dict=True)
		self.assertEqual(
			(get_datetime(times.starts_on), get_datetime(times.ends_on)), (start, start + minutes(length))
		)

	def test_a_move_with_a_longer_treatment_in_one_save_uses_the_new_interval(self) -> None:
		x, y = POOL[:2]
		set_pool(POOL[:2])
		base = next(self.slots)
		other = self.staff_row(base + minutes(60), None, "other")
		moved = self.staff_row(base + minutes(180), SHORT, "moved")
		self.assign(other, x)
		self.assign(moved, x)
		# Only the new length reaches the other booking: 45 minutes from base would end before it.
		ok, value = self.staff_save(moved, scheduled_time=str(base), **{FIELD: LONG})
		self.assertTrue(ok, value)
		self.assert_event_interval(moved, base, 90)
		self.assertEqual((self.assigned(moved), self.assigned(other)), ([y], [x]))
		self.assertEqual(self.todos(moved, "Open"), {y})

	def test_a_move_with_a_shorter_treatment_in_one_save_uses_the_new_interval(self) -> None:
		x = POOL[0]
		set_pool(POOL[:2])
		base = next(self.slots)
		other = self.staff_row(base + minutes(60), None, "other")
		moved = self.staff_row(base + minutes(180), LONG, "moved")
		self.assign(other, x)
		self.assign(moved, x)
		original = self.open_todo_names(moved)
		# The old length from base would overlap the other booking; the new one does not.
		ok, value = self.staff_save(moved, scheduled_time=str(base), **{FIELD: SHORT})
		self.assertTrue(ok, value)
		self.assert_event_interval(moved, base, 45)
		self.assertEqual(self.assigned(moved), [x])
		self.assertEqual(self.open_todo_names(moved), original)

	def test_nobody_free_leaves_the_assignment_as_it_is(self) -> None:
		x, y = POOL[:2]
		set_pool(POOL[:2])
		base = next(self.slots)
		self.assign(self.staff_row(base, None, "early"), x)
		self.assign(self.staff_row(base + minutes(60), None, "late"), y)
		moved = self.staff_row(base + minutes(180), LONG, "moved")
		self.assign(moved, x)
		# Capacity allows the move (the other two never run together), but each agent overlaps part of it.
		original = self.open_todo_names(moved)
		self.assertEqual(len(original), 1)
		ok, value = self.staff_save(moved, scheduled_time=str(base))
		self.assertTrue(ok, value)
		self.assertEqual(self.assigned(moved), [x])
		self.assertEqual(self.open_todo_names(moved), original)  # the same ToDo, still Open

	def test_nobody_free_leaves_a_new_booking_unassigned(self) -> None:
		x, y = POOL[:2]
		set_pool(POOL[:2])
		base = next(self.slots)
		self.assign(self.staff_row(base, None, "early"), x)
		self.assign(self.staff_row(base + minutes(60), None, "late"), y)
		self.assertEqual(self.assigned(self.staff_row(base, LONG, "new")), [])

	def test_without_an_overlap_the_assignment_stays(self) -> None:
		x = POOL[0]
		set_pool(POOL[:2])
		base = next(self.slots)
		first = self.staff_row(base, None, "first")
		second = self.staff_row(base + minutes(120), None, "second")
		self.assign(first, x)
		self.assign(second, x)
		for values in ({FIELD: LONG}, {"scheduled_time": str(base + minutes(180))}):
			with self.subTest(values=values):
				ok, value = self.staff_save(first, **values)
				self.assertTrue(ok, value)
				self.assertEqual(self.assigned(first), [x])

	def test_an_unverified_booking_does_not_block_its_assignee(self) -> None:
		x, y = POOL[:2]
		set_pool(POOL[:2])
		base = next(self.slots)
		unverified = self.staff_row(base, None, "unverified")
		self.assign(unverified, x)
		frappe.db.rollback()
		frappe.db.set_value("Appointment", unverified, "status", "Unverified", update_modified=False)
		frappe.db.commit()
		# y is the busier agent of the day, so x is picked unless the Unverified row counts.
		for offset in (180, 240):
			self.assign(self.staff_row(base + minutes(offset), None, f"load-{offset}"), y)
		new = self.staff_row(base, None, "new")
		self.assertEqual(self.assigned(new), [x])

	def test_shortening_a_treatment_keeps_the_assignment(self) -> None:
		x = POOL[0]
		set_pool(POOL[:2])
		base = next(self.slots)
		first = self.staff_row(base, LONG, "first")
		second = self.staff_row(base + minutes(30), None, "second")
		self.assign(first, x)
		self.assign(second, x)  # still overlaps the shortened treatment
		original = self.open_todo_names(first)
		ok, value = self.staff_save(first, **{FIELD: SHORT})
		self.assertTrue(ok, value)
		self.assertEqual(self.assigned(first), [x])
		self.assertEqual(self.open_todo_names(first), original)

	def closed_on_x(self, start: datetime.datetime) -> str:
		"""A 90-minute staff booking on the first pool agent, then closed (it keeps its assignee)."""
		name = self.staff_row(start, LONG, "reopened")
		self.assign(name, POOL[0])
		ok, value = self.staff_save(name, status="Closed")
		self.assertTrue(ok, value)
		return name

	def test_reopening_a_booking_into_an_overlap_reassigns_it(self) -> None:
		x, y = POOL[:2]
		set_pool(POOL[:2])
		base = next(self.slots)
		reopened = self.closed_on_x(base)
		other = self.staff_row(base + minutes(60), None, "other")
		self.assign(other, x)
		ok, value = self.staff_save(reopened, status="Open")
		self.assertTrue(ok, value)
		self.assertEqual((self.assigned(reopened), self.assigned(other)), ([y], [x]))
		self.assertEqual(self.todos(reopened, "Open"), {y})
		self.assertIn(x, self.todos(reopened, "Cancelled"))

	def test_reopening_a_booking_without_an_overlap_keeps_its_agent(self) -> None:
		x = POOL[0]
		set_pool(POOL[:2])
		base = next(self.slots)
		reopened = self.closed_on_x(base)
		self.assign(self.staff_row(base + minutes(120), None, "other"), x)
		ok, value = self.staff_save(reopened, status="Open")
		self.assertTrue(ok, value)
		self.assertEqual(self.assigned(reopened), [x])
		self.assertEqual(self.todos(reopened, "Open"), {x})
