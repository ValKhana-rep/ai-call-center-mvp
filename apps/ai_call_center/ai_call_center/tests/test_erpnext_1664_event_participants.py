"""Records 16.64.0 behaviour for coordinator review; not a filter.

ERPNext 16.64.0 ``Appointment.get_event_participants`` adds an ``Employee`` participant for each assigned agent that has
an Employee record. ``event_guard`` lets a portal customer read their booking's Event and its participant rows, so these
tests write down what that customer now sees of the staff agent. A failure here means the exposure changed.

The booking goes through the published AI booking tool. The customer is a Website User linked to the booking's Customer
through a Contact (the L-21 setup). Every read is real HTTP with that user's API key.

Scope: the Desk ``savedocs`` cases live in ``test_erpnext_appointment_desk_save.py`` and call the savedocs handler
in-process. They do not cover the HTTP request layer. This module's Desk read (``getdoc``) is HTTP, but no test here
calls ``savedocs``.

Recorded per participant row: the Employee row carries ``reference_doctype`` and ``reference_docname`` (the Employee ID)
and no e-mail (no Contact is linked to the Employee). Both rows also carry the standard row fields (``owner`` and
``modified_by`` name the user that wrote the row). The agent's user ID, e-mail and the Employee's name do not appear.
"""

from __future__ import annotations

import json
from typing import Any

import frappe
from frappe.desk.doctype.notification_settings.notification_settings import create_notification_settings

from ai_call_center.tests.support import Principal, Response, http, unique
from ai_call_center.tests.test_book03_3_tools import BookingToolsTestCase
from ai_call_center.tests.test_book03_capacity import set_pool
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

	def fetch(
		self, portal: Principal, route: str, path: str, query: dict[str, str] | None = None
	) -> Response:
		headers = {"Accept": "application/json", **portal.auth, **self.residue.correlation("ep")}
		response = http("GET", path, headers=headers, query=query)
		self.assertEqual(response.status, 200, f"{route}: the customer's read is allowed: {response.body}")
		text = frappe.as_json(response.body)
		for label, secret in (
			("agent user ID / e-mail", self.agent.user),
			("Employee name", self.employee_name),
			("Employee company_email", self.employee_email),
		):
			self.assertNotIn(secret, text, f"{route}: {label} must not appear anywhere in the response")
		return response

	def assert_rows(self, route: str, rows: list[dict[str, Any]], customer_email: str | None) -> None:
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
			customer.get("reference_docname"), SEED_CUSTOMER, f"{route}: Customer row reference_docname"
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
		_name, event = self.ai_booking()
		portal = self.portal_customer()
		customer_email = (
			frappe.db.get_value(PARTICIPANTS, {"parent": event, "reference_doctype": "Customer"}, "email")
			or None
		)
		child_query = json.dumps(["name", {"event_participants": CHILD_FIELDS}])
		by_name = json.dumps({"name": event})

		route = "desk getdoc"
		response = self.fetch(
			portal,
			route,
			"/api/method/frappe.desk.form.load.getdoc",
			{"doctype": EVENT, "name": event},
		)
		self.assert_rows(route, response.body["docs"][0]["event_participants"], customer_email)
		self.assertNotIn(
			f"{EMPLOYEE}::{self.employee}",
			response.body.get("_link_titles") or {},
			f"{route}: _link_titles has no title for the Employee",
		)

		route = "v1 /api/resource/Event/<name>"
		response = self.fetch(portal, route, f"/api/resource/Event/{event}")
		self.assert_rows(route, response.body["data"]["event_participants"], customer_email)

		route = "v2 /api/v2/document/Event/<name>"
		response = self.fetch(portal, route, f"/api/v2/document/Event/{event}")
		self.assert_rows(route, response.body["data"]["event_participants"], customer_email)

		route = "frappe.client.get Event"
		response = self.fetch(
			portal, route, "/api/method/frappe.client.get", {"doctype": EVENT, "name": event}
		)
		self.assert_rows(route, response.message["event_participants"], customer_email)

		route = "frappe.client.get_list Event with event_participants"
		response = self.fetch(
			portal,
			route,
			"/api/method/frappe.client.get_list",
			{"doctype": EVENT, "fields": child_query, "filters": by_name},
		)
		self.assertEqual([row["name"] for row in response.message], [event], route)
		self.assert_rows(route, response.message[0]["event_participants"], customer_email)

		for route, path in (
			("v1 list /api/resource/Event with event_participants", "/api/resource/Event"),
			("v2 list /api/v2/document/Event with event_participants", "/api/v2/document/Event"),
		):
			response = self.fetch(portal, route, path, {"fields": child_query, "filters": by_name})
			self.assertEqual([row["name"] for row in response.body["data"]], [event], route)
			self.assert_rows(route, response.body["data"][0]["event_participants"], customer_email)

		route = "frappe.client.get_list Event Participants (child rows)"
		response = self.fetch(
			portal,
			route,
			"/api/method/frappe.client.get_list",
			{
				"doctype": PARTICIPANTS,
				"parent": EVENT,
				"filters": json.dumps({"parent": event, "parenttype": EVENT}),
				"fields": json.dumps(["*"]),
			},
		)
		self.assert_rows(route, response.message, customer_email)
