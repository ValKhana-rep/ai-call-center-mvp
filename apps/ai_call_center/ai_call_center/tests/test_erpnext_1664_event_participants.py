"""ERPNext 16.64.0 adds the staff agent's ``Employee`` to a booking Event; the portal customer reads none of it (L-69).

ERPNext 16.64.0 ``Appointment.get_event_participants`` adds an ``Employee`` participant for each assigned agent that has
an Employee record. ``event_guard`` gives a Website User no Event and no participant row, so the customer of the booking
sees nothing of the staff agent: a document read is refused (403 ``PermissionError``) and a list is empty. Staff read the
same routes as before, with both rows.

The first booking goes through the published AI booking tool; the second is made as the Desk makes it, by a staff user
(the Event's ``owner``). The customer is a Website User linked to the booking's Customer through a Contact (the L-21
setup). Every read is real HTTP with the reader's API key.

Scope: the Desk ``savedocs`` cases live in ``test_erpnext_appointment_desk_save.py`` and call the savedocs handler
in-process. They do not cover the HTTP request layer. This module's Desk read (``getdoc``) is HTTP, but no test here
calls ``savedocs``.

Recorded per participant row, as staff see it: the Employee row carries ``reference_doctype`` and ``reference_docname``
(the Employee ID) and no e-mail (no Contact is linked to the Employee). Both rows also carry the standard row fields
(``owner`` and ``modified_by`` name the user that wrote the row).
"""

from __future__ import annotations

import json
from typing import Any

import frappe
from frappe.desk.doctype.notification_settings.notification_settings import create_notification_settings

from ai_call_center.tests.support import Principal, Response, error_type, http, unique
from ai_call_center.tests.test_book03_3_tools import BookingToolsTestCase
from ai_call_center.tests.test_book03_capacity import insert_action, run_action, set_pool
from ai_call_center.tests.test_sec02e_verification import SEED_CUSTOMER

EVENT = "Event"
PARTICIPANTS = "Event Participants"
EMPLOYEE = "Employee"
CHILD_FIELDS = ["reference_doctype", "reference_docname", "email", "attending"]
STANDARD_ROW_FIELDS = {
	"name",
	"owner",
	"creation",
	"modified",
	"modified_by",
	"docstatus",
	"idx",
	"parent",
	"parentfield",
	"parenttype",
	"doctype",
}


class TestEmployeeEventParticipant(BookingToolsTestCase):
	def setUp(self) -> None:
		self.employee = unique("ep-emp")
		# Registered first, so it runs last: after the booking records that link the Employee are purged.
		self.addCleanup(self.drop_employee, self.employee)
		super().setUp()
		self.agent = self.residue.user("ep-agent", ["Sales User"], keys=False)
		create_notification_settings(self.agent.user)  # idempotent
		frappe.db.set_value("Notification Settings", self.agent.user, "enable_email_notifications", 0)
		self.employee_name = unique("ep-staffname")
		self.employee_email = f"{unique('ep-work')}@example.test"
		# ``db_insert``: the CI site has no Company, and only the ``user_id`` link matters to the booking.
		frappe.get_doc(
			{
				"doctype": EMPLOYEE,
				"name": self.employee,
				"employee": self.employee,
				"first_name": self.employee_name,
				"employee_name": self.employee_name,
				"user_id": self.agent.user,
				"company_email": self.employee_email,
				"status": "Active",
			}
		).db_insert()
		frappe.db.commit()
		set_pool([self.agent.user])

	@staticmethod
	def drop_employee(name: str) -> None:
		frappe.db.rollback()
		frappe.db.delete(EMPLOYEE, {"name": name})
		frappe.db.commit()

	@staticmethod
	def drop_views(event: str) -> None:
		frappe.db.rollback()
		frappe.db.delete("View Log", {"reference_doctype": EVENT, "reference_name": event})
		frappe.db.commit()

	def ai_booking(self) -> tuple[str, str]:
		"""A booking through the published AI tool (``book_ok`` asserts HTTP 200): (Appointment, Event)."""
		booked = self.book_ok(self.verified_session(), next(self.slots))
		frappe.db.rollback()  # fresh snapshot: the request committed on another connection
		name = booked["appointment_id"]
		event = frappe.db.get_value("Appointment", name, "calendar_event")
		self.assertTrue(event, "the AI booking has a calendar Event")
		self.addCleanup(self.drop_views, event)
		return name, str(event)

	def portal_customer(self) -> Principal:
		"""A Website User whose Contact links the booking's Customer (removed by the residue cleanup)."""
		portal = self.residue.user("ep-portal", [])
		frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": unique("ep-contact"),
				"email_ids": [{"email_id": portal.user, "is_primary": 1}],
				"links": [{"link_doctype": "Customer", "link_name": SEED_CUSTOMER}],
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.assertEqual(frappe.db.get_value("User", portal.user, "user_type"), "Website User")
		return portal

	def desk_booking(self) -> tuple[str, str, Principal]:
		"""A booking a staff user makes through the native controller, as the Desk does: (Appointment, Event, staff)."""
		staff = self.residue.user("ep-desk", ["Sales User"])
		ok, name = run_action(insert_action(next(self.slots), "ep-desk"), user=staff.user)
		self.assertTrue(ok, name)
		frappe.db.rollback()
		event = frappe.db.get_value("Appointment", name, "calendar_event")
		self.assertTrue(event, "the Desk booking has a calendar Event")
		self.addCleanup(self.drop_views, event)
		return str(name), str(event), staff

	def get(self, reader: Principal, path: str, query: dict[str, str] | None = None) -> Response:
		headers = {"Accept": "application/json", **reader.auth, **self.residue.correlation("ep")}
		return http("GET", path, headers=headers, query=query)

	@staticmethod
	def event_routes(event: str) -> list[tuple[str, str, dict[str, str] | None, str]]:
		"""The eight native read routes of one Event: (route, path, query, shape of the answer)."""
		child_query = json.dumps(["name", {"event_participants": CHILD_FIELDS}])
		by_name = json.dumps({"name": event})
		return [
			(
				"desk getdoc",
				"/api/method/frappe.desk.form.load.getdoc",
				{"doctype": EVENT, "name": event},
				"getdoc",
			),
			("v1 /api/resource/Event/<name>", f"/api/resource/Event/{event}", None, "data"),
			("v2 /api/v2/document/Event/<name>", f"/api/v2/document/Event/{event}", None, "data"),
			(
				"frappe.client.get Event",
				"/api/method/frappe.client.get",
				{"doctype": EVENT, "name": event},
				"message",
			),
			(
				"frappe.client.get_list Event with event_participants",
				"/api/method/frappe.client.get_list",
				{"doctype": EVENT, "fields": child_query, "filters": by_name},
				"message list",
			),
			(
				"v1 list /api/resource/Event with event_participants",
				"/api/resource/Event",
				{"fields": child_query, "filters": by_name},
				"data list",
			),
			(
				"v2 list /api/v2/document/Event with event_participants",
				"/api/v2/document/Event",
				{"fields": child_query, "filters": by_name},
				"data list",
			),
			(
				"frappe.client.get_list Event Participants (child rows)",
				"/api/method/frappe.client.get_list",
				{
					"doctype": PARTICIPANTS,
					"parent": EVENT,
					"filters": json.dumps({"parent": event, "parenttype": EVENT}),
					"fields": json.dumps(["*"]),
				},
				"message rows",
			),
		]

	def assert_customer_reads_nothing(self, portal: Principal, event: str) -> None:
		for route, path, query, shape in self.event_routes(event):
			with self.subTest(reader="portal customer", route=route):
				response = self.get(portal, path, query)
				body: Any = response.body
				if shape in ("getdoc", "data", "message"):
					self.assertEqual(response.status, 403, f"{route}: {body}")
					self.assertEqual(error_type(body), "PermissionError", f"{route}: {body}")
				else:
					self.assertEqual(response.status, 200, f"{route}: {body}")
					rows = body["data"] if shape == "data list" else response.message
					self.assertEqual(rows, [], route)
				text = frappe.as_json(body)
				for label, secret in (
					("agent user ID / e-mail", self.agent.user),
					("Employee name", self.employee_name),
					("Employee company_email", self.employee_email),
					("Employee ID", self.employee),
				):
					self.assertNotIn(secret, text, f"{route}: {label} must not appear anywhere in the response")

	def assert_staff_read(self, staff: Principal, event: str, customer: str) -> None:
		customer_email = (
			frappe.db.get_value(PARTICIPANTS, {"parent": event, "reference_doctype": "Customer"}, "email")
			or None
		)
		for route, path, query, shape in self.event_routes(event):
			with self.subTest(reader="staff", route=route):
				response = self.get(staff, path, query)
				self.assertEqual(response.status, 200, f"{route}: {response.body}")
				body: Any = response.body
				if shape == "getdoc":
					rows = body["docs"][0]["event_participants"]
				elif shape == "data":
					rows = body["data"]["event_participants"]
				elif shape == "message":
					rows = response.message["event_participants"]
				elif shape == "message rows":
					rows = response.message
				else:
					found = body["data"] if shape == "data list" else response.message
					self.assertEqual([row["name"] for row in found], [event], route)
					rows = found[0]["event_participants"]
				self.assert_rows(route, rows, customer, customer_email)

	def assert_rows(
		self, route: str, rows: list[dict[str, Any]], customer_name: str, customer_email: str | None
	) -> None:
		by_doctype = {row.get("reference_doctype"): row for row in rows}
		self.assertEqual(len(rows), 2, f"{route}: event_participants has two rows: {rows}")
		self.assertEqual(set(by_doctype), {"Customer", EMPLOYEE}, f"{route}: event_participants doctypes")
		for doctype, row in by_doctype.items():
			self.assertLessEqual(
				set(row),
				STANDARD_ROW_FIELDS | set(CHILD_FIELDS),
				f"{route}: unexpected field on the {doctype} row",
			)
		staff = by_doctype[EMPLOYEE]
		self.assertEqual(
			staff.get("reference_docname"), self.employee, f"{route}: Employee row reference_docname"
		)
		self.assertFalse(staff.get("email"), f"{route}: Employee row email is empty")
		self.assertEqual(
			{
				key
				for key, value in staff.items()
				if key not in STANDARD_ROW_FIELDS and value not in (None, "")
			},
			{"reference_doctype", "reference_docname"},
			f"{route}: non-empty Employee row fields besides the standard ones",
		)
		customer = by_doctype["Customer"]
		self.assertEqual(
			customer.get("reference_docname"), customer_name, f"{route}: Customer row reference_docname"
		)
		self.assertEqual(customer.get("email") or None, customer_email, f"{route}: Customer row email")

	def test_ai_booking_assigns_the_employee_agent_and_succeeds(self) -> None:
		"""The AI principal is blind to Event and Communication; the booking still writes all of them."""
		name, event = self.ai_booking()
		self.assertEqual(
			frappe.parse_json(frappe.db.get_value("Appointment", name, "_assign") or "[]"), [self.agent.user]
		)
		self.assertTrue(frappe.db.exists(EVENT, event))
		self.assertTrue(
			frappe.db.exists(
				"ToDo",
				{"reference_type": "Appointment", "reference_name": name, "allocated_to": self.agent.user},
			)
		)
		event_comms = frappe.get_all(
			"Communication", filters={"reference_doctype": EVENT, "reference_name": event}, pluck="name"
		)
		self.assertTrue(event_comms, "the Event has a Communication")
		# ERPNext 16.64.0 Employee has allow_events_in_timeline=1, so frappe's Event.sync_communication creates
		# a second Communication whose Communication Link is the Employee (add_link on Communication).
		employee_comms = frappe.get_all(
			"Communication Link",
			filters={
				"parenttype": "Communication",
				"parent": ("in", event_comms),
				"link_doctype": EMPLOYEE,
				"link_name": self.employee,
			},
			pluck="parent",
		)
		self.assertEqual(len(employee_comms), 1, "exactly one Communication links the Employee to the Event")
		rows = frappe.get_all(
			PARTICIPANTS,
			filters={"parent": event, "parenttype": EVENT},
			fields=["reference_doctype", "reference_docname"],
			order_by="idx asc",
		)
		self.assertEqual(
			[(row.reference_doctype, row.reference_docname) for row in rows],
			[("Customer", SEED_CUSTOMER), (EMPLOYEE, self.employee)],
		)

	def test_what_the_portal_customer_sees_of_the_event_participants(self) -> None:
		"""Nothing: not one of the eight routes gives the booking's customer the Event or a participant row."""
		_name, event = self.ai_booking()
		portal = self.portal_customer()
		self.assert_customer_reads_nothing(portal, event)
		self.assert_staff_read(self.residue.user("ep-staff", ["Sales User"]), event, SEED_CUSTOMER)

	def test_a_desk_made_booking_is_read_by_its_staff_owner_and_not_by_the_customer(self) -> None:
		name, event, staff = self.desk_booking()
		self.assertEqual(frappe.db.get_value(EVENT, event, "owner"), staff.user)
		party = str(frappe.db.get_value("Appointment", name, "party"))
		self.assertEqual(party, SEED_CUSTOMER)
		portal = self.portal_customer()
		self.assert_customer_reads_nothing(portal, event)
		self.assert_staff_read(staff, event, party)
