"""S3-1 Azure Haven service catalogue (plan 4.1; addendum A-4): spa treatments on the native pooled capacity,
the 90-minute Event, exact interval capacity, cancel and holiday behaviour, the legacy-row rule, the
service-change refusal, the restaurant table request as a booking-category ticket, and the MIS count.

The expected values are literals copied from the website content (``content/site-data.mjs``), never the
production constants (E-14). Every test asserts that the ``Email Queue`` and the ``Lead`` count are unchanged
(``BookingToolsTestCase.tearDown``). Requests run over HTTP on their own connections, so every fixture the tests
write is committed and removed again in cleanup.
"""

from __future__ import annotations

import dataclasses
import datetime
from typing import Any

import frappe
from frappe.utils import add_days, get_datetime, getdate

from ai_call_center import booking, mis, service_catalogue
from ai_call_center.boundary import InvalidRequest
from ai_call_center.tests.support import Response, events_for, http, unique
from ai_call_center.tests.test_book03_3_tools import REASON, BookingToolsTestCase
from ai_call_center.tests.test_book03_capacity import POOL, appointment, set_pool

DINING = "/api/method/ai_call_center.api.dining.request_table"
TICKET = "/api/method/ai_call_center.api.ticket.create_ticket"
HOLIDAY_LIST = "Demo Clinic Holidays"  # seed/03_appointment_booking_settings.json
SUNRISE = "sunrise-sound-bath"
SALT = "salt-and-cedar-ritual"
CATALOGUE = [
	("sunrise-sound-bath", "Sunrise Sound Bath", 45),
	("blue-mountain-coffee-scrub", "Blue Mountain Coffee Scrub", 60),
	("sea-moss-body-wrap", "Sea Moss Body Wrap", 60),
	("bamboo-deep-tissue", "Bamboo Deep Tissue", 75),
	("salt-and-cedar-ritual", "Salt & Cedar Ritual", 90),
	("twilight-couples-massage", "Twilight Couples\u2019 Massage", 90),
]
# Last start on the 30-minute grid whose whole treatment ends by 20:00 (the availability row).
LAST_START = {
	"sunrise-sound-bath": (19, 15),
	"blue-mountain-coffee-scrub": (19, 0),
	"sea-moss-body-wrap": (19, 0),
	"bamboo-deep-tissue": (18, 30),
	"salt-and-cedar-ritual": (18, 30),
	"twilight-couples-massage": (18, 30),
}


def sid(start: datetime.datetime, code: str) -> str:
	return f"slot-{start:%Y%m%d-%H%M}-{code}"


def at(day: datetime.date, hour: int, minute: int = 0) -> datetime.datetime:
	return datetime.datetime.combine(day, datetime.time(hour, minute))


class CatalogueTestCase(BookingToolsTestCase):
	def find_for(self, session: dict[str, str], day: datetime.date, code: str) -> Response:
		return self.call("find_slots", session, {"service_code": code, "local_date": day.isoformat()})

	def offered(self, session: dict[str, str], day: datetime.date, code: str) -> set[str]:
		response = self.find_for(session, day, code)
		self.assertEqual(response.status, 200, response.body)
		return {slot["slot_id"] for slot in response.message["data"]["slots"]}

	def book_code(self, session: dict[str, str], start: datetime.datetime, code: str) -> Response:
		token = self.confirmed(session, action="book", slot_id=sid(start, code))
		return self.call("book", session, {"slot_id": sid(start, code), "confirmation_token": token})

	def cancel_ok(self, session: dict[str, str], made: dict[str, Any]) -> None:
		body = {
			"appointment_id": made["appointment_id"],
			"expected_version": made["version"],
			"reason": REASON,
		}
		token = self.confirmed(session, action="cancel", **body)
		response = self.call("cancel", session, {**body, "confirmation_token": token})
		self.assertEqual(response.status, 200, response.body)

	def event_of(self, appointment_name: str) -> Any:
		frappe.db.rollback()
		calendar = frappe.db.get_value("Appointment", appointment_name, "calendar_event")
		return frappe.db.get_value("Event", calendar, ["starts_on", "ends_on", "status"], as_dict=True)


class TestCatalogue(CatalogueTestCase):
	def test_catalogue_is_the_six_website_treatments_without_prices(self) -> None:
		rows = [(s.code, s.name, s.minutes) for s in service_catalogue.SPA_SERVICES]
		self.assertEqual(rows, CATALOGUE)
		self.assertEqual({f.name for f in dataclasses.fields(service_catalogue.Service)}, {"code", "name", "minutes"})

	def test_slot_grid_per_service_on_a_day(self) -> None:
		session = self.verified_session()
		day = next(self.slots).date()
		for code, _name, minutes in CATALOGUE:
			with self.subTest(code=code):
				response = self.find_for(session, day, code)
				self.assertEqual(response.status, 200, response.body)
				offers = response.message["data"]["slots"]
				starts = [get_datetime(offer["starts_at"]) for offer in offers]
				hour, minute = LAST_START[code]
				self.assertEqual(starts[0].time(), datetime.time(8, 0))
				self.assertEqual(starts[-1].time(), datetime.time(hour, minute))
				self.assertEqual(len(starts), ((hour * 60 + minute) - 8 * 60) // 30 + 1)
				for offer in offers:
					self.assertEqual(offer["service_code"], code)
					self.assertTrue(offer["slot_id"].endswith(f"-{code}"), offer["slot_id"])
					self.assertEqual(
						get_datetime(offer["ends_at"]) - get_datetime(offer["starts_at"]),
						datetime.timedelta(minutes=minutes),
					)

	def test_unknown_code_and_old_grammar_slot_are_refused(self) -> None:
		session = self.verified_session()
		day = next(self.slots).date()
		response = self.find_for(session, day, "no-such-treatment")
		self.assertError(response, 400, "invalid_request")
		with self.assertRaises(InvalidRequest) as unknown:
			service_catalogue.service("no-such-treatment")
		self.assertEqual(unknown.exception.reason, "service_code_unknown")
		with self.assertRaises(InvalidRequest) as old:
			booking.parse_slot_id(f"slot-{at(day, 9):%Y%m%d-%H%M}")
		self.assertEqual(old.exception.reason, "slot_id_invalid")
		old_body = {"action": "book", "slot_id": f"slot-{at(day, 9):%Y%m%d-%H%M}"}
		self.assertError(self.call("propose_booking", session, old_body), 400, "invalid_request")

	def test_ninety_minute_treatment_has_a_ninety_minute_event_and_keeps_it_on_reschedule(self) -> None:
		session = self.verified_session()
		start = next(self.slots)
		made = self.book_code(session, start, SALT)
		self.assertEqual(made.status, 200, made.body)
		data = made.message["data"]
		self.assertEqual(get_datetime(data["ends_at"]) - get_datetime(data["starts_at"]), datetime.timedelta(minutes=90))
		frappe.db.rollback()
		appt = frappe.db.get_value("Appointment", data["appointment_id"], ["ai_service_code"], as_dict=True)
		self.assertEqual(appt.ai_service_code, SALT)
		event = self.event_of(data["appointment_id"])
		self.assertEqual(event.ends_on - event.starts_on, datetime.timedelta(minutes=90))

		later = start + datetime.timedelta(hours=3)
		token = self.confirmed(
			session,
			action="reschedule",
			appointment_id=data["appointment_id"],
			slot_id=sid(later, SALT),
			expected_version=data["version"],
		)
		response = self.call(
			"reschedule",
			session,
			{
				"appointment_id": data["appointment_id"],
				"new_slot_id": sid(later, SALT),
				"expected_version": data["version"],
				"confirmation_token": token,
			},
		)
		self.assertEqual(response.status, 200, response.body)
		event = self.event_of(data["appointment_id"])
		self.assertEqual(event.starts_on, later)
		self.assertEqual(event.ends_on - event.starts_on, datetime.timedelta(minutes=90))

	def test_overlapping_treatment_is_refused_and_end_is_exclusive(self) -> None:
		session = self.verified_session()
		start = next(self.slots)
		overlap = start + datetime.timedelta(minutes=30)
		long_token = self.confirmed(session, action="book", slot_id=sid(start, SALT))
		overlap_token = self.confirmed(session, action="book", slot_id=sid(overlap, SALT))
		first = self.call("book", session, {"slot_id": sid(start, SALT), "confirmation_token": long_token})
		self.assertEqual(first.status, 200, first.body)
		second = self.call("book", session, {"slot_id": sid(overlap, SALT), "confirmation_token": overlap_token})
		self.assertError(second, 409, "slot_no_longer_available")
		self.assertEqual(self.denial(second).reason, "slot_capacity_full")
		refused = self.call("propose_booking", session, {"action": "book", "slot_id": sid(overlap, SALT)})
		self.assertError(refused, 409, "slot_no_longer_available")

		offered = self.offered(session, start.date(), SALT)
		self.assertNotIn(sid(start, SALT), offered)
		self.assertNotIn(sid(overlap, SALT), offered)
		self.assertIn(sid(start + datetime.timedelta(minutes=90), SALT), offered)  # end-exclusive
		self.assertEqual(self.book_code(session, start + datetime.timedelta(minutes=90), SUNRISE).status, 200)

	def test_cancel_frees_the_slot_and_closes_the_event(self) -> None:
		session = self.verified_session()
		start = next(self.slots)
		made = self.book_code(session, start, SALT)
		self.assertEqual(made.status, 200, made.body)
		data = made.message["data"]
		self.cancel_ok(session, data)
		self.assertIn(sid(start, SALT), self.offered(session, start.date(), SALT))
		again = self.book_code(session, start, SALT)
		self.assertEqual(again.status, 200, again.body)
		self.assertEqual(self.event_of(data["appointment_id"]).status, "Closed")

	def test_holiday_offers_nothing_and_refuses_a_proposal(self) -> None:
		day = next(self.slots).date()
		self.add_holiday(day)
		session = self.verified_session()
		self.assertEqual(self.offered(session, day, SALT), set())
		response = self.call(
			"propose_booking", session, {"action": "book", "slot_id": sid(at(day, 9), SALT)}
		)
		self.assertError(response, 409, "slot_no_longer_available")

	def add_holiday(self, day: datetime.date) -> None:
		holiday_list = frappe.get_doc("Holiday List", HOLIDAY_LIST)
		holiday_list.append("holidays", {"holiday_date": day, "description": unique("holiday")})
		holiday_list.save(ignore_permissions=True)
		frappe.db.commit()
		frappe.clear_document_cache("Holiday List", HOLIDAY_LIST)
		self.addCleanup(self.remove_holiday, day)

	def remove_holiday(self, day: datetime.date) -> None:
		frappe.db.rollback()
		holiday_list = frappe.get_doc("Holiday List", HOLIDAY_LIST)
		holiday_list.holidays = [row for row in holiday_list.holidays if getdate(row.holiday_date) != day]
		holiday_list.save(ignore_permissions=True)
		frappe.db.commit()
		frappe.clear_document_cache("Holiday List", HOLIDAY_LIST)

	def test_legacy_row_without_a_code_blocks_only_its_own_grid_window(self) -> None:
		day = next(self.slots).date()
		frappe.get_doc(appointment(at(day, 10), "legacy")).insert(ignore_permissions=True)  # no ai_service_code
		frappe.db.commit()
		session = self.verified_session()
		self.assertEqual(self.book_code(session, at(day, 10, 30), SUNRISE).status, 200)
		refused = self.call(
			"propose_booking", session, {"action": "book", "slot_id": sid(at(day, 9, 30), SUNRISE)}
		)
		self.assertError(refused, 409, "slot_no_longer_available")

	def test_capacity_two_refuses_a_third_and_checks_the_peak_not_the_start(self) -> None:
		set_pool(POOL[:2])
		day = next(self.slots).date()
		session = self.verified_session()
		self.assertEqual(self.book_code(session, at(day, 10), SUNRISE).status, 200)
		self.assertEqual(self.book_code(session, at(day, 10), SUNRISE).status, 200)
		third = self.call("propose_booking", session, {"action": "book", "slot_id": sid(at(day, 10), SUNRISE)})
		self.assertError(third, 409, "slot_no_longer_available")

	def test_capacity_peak_refuses_a_long_treatment_over_two_overlapping_bookings(self) -> None:
		set_pool(POOL[:2])
		day = next(self.slots).date()
		session = self.verified_session()
		self.assertEqual(self.book_code(session, at(day, 10), SUNRISE).status, 200)
		self.assertEqual(self.book_code(session, at(day, 10, 30), SUNRISE).status, 200)
		refused = self.call("propose_booking", session, {"action": "book", "slot_id": sid(at(day, 10), SALT)})
		self.assertError(refused, 409, "slot_no_longer_available")

	def test_capacity_two_accepts_a_long_treatment_when_the_bookings_do_not_overlap(self) -> None:
		set_pool(POOL[:2])
		day = next(self.slots).date()
		session = self.verified_session()
		self.assertEqual(self.book_code(session, at(day, 10), SUNRISE).status, 200)
		self.assertEqual(self.book_code(session, at(day, 11), SUNRISE).status, 200)
		self.assertEqual(self.book_code(session, at(day, 10), SALT).status, 200)

	def test_reschedule_to_another_treatment_is_refused(self) -> None:
		session = self.verified_session()
		start = next(self.slots)
		made = self.book_ok(session, start)
		body = {
			"action": "reschedule",
			"appointment_id": made["appointment_id"],
			"slot_id": sid(start + datetime.timedelta(hours=3), SALT),
			"expected_version": made["version"],
		}
		response = self.call("propose_booking", session, body)
		self.assertRefused(response, 403, "policy_refused", "service_change_not_supported")


class TestRequestTable(BookingToolsTestCase):
	def request_table(self, session: dict[str, str], body: dict[str, Any], key: str | None = None) -> Response:
		headers = {
			**self.ai.auth,
			**session,
			"Idempotency-Key": key or unique("key"),
			**self.residue.correlation("request_table"),
		}
		return http("POST", DINING, headers=headers, json_body=body)

	def remove_ticket(self, name: str) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		if frappe.db.exists("HD Ticket", name):
			frappe.delete_doc("HD Ticket", name, ignore_permissions=True, force=True, delete_permanently=True)
		frappe.db.commit()

	def ticket_row(self, name: str) -> Any:
		frappe.db.rollback()
		return frappe.db.get_value(
			"HD Ticket", name, ["subject", "agent_group", "priority", "ticket_type"], as_dict=True
		)

	def table_body(self, day: datetime.date, **extra: Any) -> dict[str, Any]:
		return {"outlet_code": "the-cascade", "local_date": day.isoformat(), "local_time": "19:00", "party_size": 4, **extra}

	def test_table_request_is_a_front_desk_question_ticket_with_no_appointment(self) -> None:
		day = next(self.slots).date()
		session = self.verified_session()
		appointments = frappe.db.count("Appointment")
		response = self.request_table(session, self.table_body(day))
		self.assertEqual(response.status, 200, response.body)
		self.addCleanup(self.remove_ticket, response.message["data"]["ticket_id"])
		ticket = self.ticket_row(response.message["data"]["ticket_id"])
		self.assertEqual(ticket.subject, f"Table request: The Cascade, {day.isoformat()} 19:00, party of 4")
		self.assertEqual((ticket.agent_group, ticket.priority, ticket.ticket_type), ("Front Desk", "Medium", "Question"))
		self.assertEqual(frappe.db.count("Appointment"), appointments)
		events = [e.event_type for e in events_for(response.message["operation_id"])]
		self.assertEqual(events, ["ticket.created"])

	def test_outlet_hours_are_enforced_only_where_published(self) -> None:
		day = next(self.slots).date()
		session = self.verified_session()
		early = self.request_table(session, self.table_body(day, local_time="17:00"))
		self.assertRefused(early, 403, "policy_refused", "outside_outlet_hours")
		sorrel = self.request_table(
			session, {"outlet_code": "sorrel-and-sea-moss", "local_date": day.isoformat(), "local_time": "07:00", "party_size": 2}
		)
		self.assertEqual(sorrel.status, 200, sorrel.body)
		self.addCleanup(self.remove_ticket, sorrel.message["data"]["ticket_id"])

	def test_invalid_fields_are_400(self) -> None:
		day = next(self.slots).date()
		session = self.verified_session()
		for body in (
			self.table_body(day, party_size=0),
			self.table_body(day, party_size=21),
			self.table_body(day, outlet_code="unknown-outlet"),
			self.table_body(day, local_time="7:00"),
		):
			with self.subTest(body=body):
				self.assertEqual(self.request_table(session, body).status, 400)

	def test_past_time_is_refused(self) -> None:
		session = self.verified_session()
		yesterday = add_days(getdate(), -1)
		response = self.request_table(session, self.table_body(yesterday, local_time="12:00"))
		self.assertRefused(response, 403, "policy_refused", "requested_time_in_past")

	def test_same_key_replay_returns_the_same_ticket(self) -> None:
		day = next(self.slots).date()
		session = self.verified_session()
		key = unique("key")
		first = self.request_table(session, self.table_body(day), key=key)
		self.assertEqual(first.status, 200, first.body)
		self.addCleanup(self.remove_ticket, first.message["data"]["ticket_id"])
		again = self.request_table(session, self.table_body(day), key=key)
		self.assertEqual(again.status, 200, again.body)
		self.assertEqual(again.message["data"]["ticket_id"], first.message["data"]["ticket_id"])

	def test_room_stay_is_a_booking_category_ticket_with_no_appointment(self) -> None:
		session = self.verified_session()
		appointments = frappe.db.count("Appointment")
		headers = {**self.ai.auth, **session, "Idempotency-Key": unique("key"), **self.residue.correlation("room")}
		body = {"category": "booking", "issue": "Two nights from Friday, one room.", "summary": "Room stay request"}
		response = http("POST", TICKET, headers=headers, json_body=body)
		self.assertEqual(response.status, 200, response.body)
		self.addCleanup(self.remove_ticket, response.message["data"]["ticket_id"])
		ticket = self.ticket_row(response.message["data"]["ticket_id"])
		self.assertEqual((ticket.agent_group, ticket.ticket_type), ("Front Desk", "Question"))
		self.assertEqual(frappe.db.count("Appointment"), appointments)

	def test_mis_counts_table_requests_as_tickets_created_by_ai(self) -> None:
		values = mis.operation_values(
			[
				{"kind": "ticket.request_table", "status": "committed"},
				{"kind": "ticket.create_ticket", "status": "committed"},
				{"kind": "ticket.create_ticket", "status": "failed"},
			]
		)
		self.assertEqual(values["tickets_created_by_ai"].value, 2)
