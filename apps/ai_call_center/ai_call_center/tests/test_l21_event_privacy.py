"""L-21 / L-69 Event privacy: a Website User reads no ``Event`` at all (``event_guard``).

ERPNext books every appointment as a Public ``Event`` whose only participant is the customer, and the ``All`` role
reads Public Events, so a portal guest could read every booking Event natively. These tests pin the deny on the
native read paths: ``frappe.has_permission`` (document level), ``Document.check_permission`` (what
``frappe.get_doc`` callers hit) and ``frappe.get_list`` (the permission query conditions), also for an Event the
Website User owns or participates in. A Desk user keeps the native rules. The matrix rows in
``tests/data/role_matrix.json`` (``guest_a`` on ``Event`` and ``Event Participants``) are evaluated by
``test_s3_4_role_matrix``.

The calendar method ``get_events`` and the Desk notification counter read Events outside the permission hooks, so
they are pinned separately over real HTTP (``TestEventCalendarRoute``).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import getdate, now_datetime

from ai_call_center import desk_guard, event_guard
from ai_call_center.tests.support import Principal, Residue, Response, http, unique

SYSTEM_MANAGER = "System Manager"
ACCEPT = {"Accept": "application/json"}
GET_EVENTS = "/api/method/frappe.desk.doctype.event.event.get_events"
COUNTER_ROUTES = ("get_notifications", "get_notification_info")


@contextmanager
def as_user(user: str) -> Iterator[None]:
	frappe.set_user(user)
	try:
		yield
	finally:
		frappe.set_user("Administrator")


class TestEventPrivacy(FrappeTestCase):
	def setUp(self) -> None:
		frappe.set_user("Administrator")
		self.guest_a = self._user("guest-a", website=True)  # owns one Event and is a participant of another
		self.guest_b = self._user("guest-b", website=True)  # linked to no booking Customer
		self.desk = self._user("desk", roles=[SYSTEM_MANAGER])
		self.customer_a = self._customer()
		self._contact(self.guest_a, self.customer_a)
		self.customer_other = self._customer()  # the party of a booking that guest A does not own
		self.owned = self._event(owner=self.guest_a, customer=self.customer_other)
		self.participated = self._event(owner=self.desk, customer=self.customer_a)
		self.stranger = self._event(owner=self.desk, customer=self.customer_other)

	def _cleanup(self, doctype: str, name: str) -> None:
		self.addCleanup(
			lambda: frappe.delete_doc(doctype, name, force=True, ignore_permissions=True, ignore_missing=True)
		)

	def _user(self, label: str, *, website: bool = False, roles: list[str] | None = None) -> str:
		doc = frappe.get_doc(
			{
				"doctype": "User",
				"email": f"{unique(label)}@example.test",
				"first_name": "L21",
				"last_name": label,
				"send_welcome_email": 0,
				"user_type": "Website User" if website else "System User",
				"roles": [{"role": role} for role in roles or []],
			}
		).insert(ignore_permissions=True)
		self._cleanup("User", doc.name)
		return str(doc.name)

	def _customer(self) -> str:
		doc = frappe.get_doc(
			{"doctype": "Customer", "customer_name": unique("l21-customer"), "customer_type": "Individual"}
		)
		doc.flags.ignore_links = True
		doc.insert(ignore_permissions=True)
		self._cleanup("Customer", doc.name)
		return str(doc.name)

	def _contact(self, user: str, customer: str) -> None:
		doc = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": unique("l21-contact"),
				"email_ids": [{"email_id": user, "is_primary": 1}],
				"links": [{"link_doctype": "Customer", "link_name": customer}],
			}
		).insert(ignore_permissions=True)
		self._cleanup("Contact", doc.name)

	def _event(self, *, owner: str, customer: str) -> str:
		"""A booking-shaped Public Event (the party is its only participant), owned by ``owner``."""
		doc = frappe.get_doc(
			{
				"doctype": "Event",
				"subject": unique("Appointment with l21"),
				"starts_on": now_datetime(),
				"event_type": "Public",
				"send_reminder": 0,
				"event_participants": [{"reference_doctype": "Customer", "reference_docname": customer}],
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value("Event", doc.name, "owner", owner, update_modified=False)
		self._cleanup("Event", doc.name)
		return str(doc.name)

	def _listed(self, user: str) -> list[str]:
		names = [self.owned, self.participated, self.stranger]
		with as_user(user):
			return frappe.get_list("Event", filters={"name": ["in", names]}, pluck="name")

	def _assert_denied(self, user: str, event: str) -> None:
		with as_user(user):
			self.assertFalse(frappe.has_permission("Event", "read", doc=event, user=user), event)
			self.assertRaises(frappe.PermissionError, frappe.get_doc("Event", event).check_permission, "read")

	def test_owner_is_denied_their_event(self) -> None:
		self._assert_denied(self.guest_a, self.owned)
		self.assertEqual(self._listed(self.guest_a), [])

	def test_participant_is_denied_the_event(self) -> None:
		self._assert_denied(self.guest_a, self.participated)
		self.assertEqual(self._listed(self.guest_a), [])

	def test_another_guest_is_denied_by_get_doc_has_permission_and_get_list(self) -> None:
		for event in (self.owned, self.participated, self.stranger):
			with as_user(self.guest_b):
				self.assertFalse(frappe.has_permission("Event", "read", doc=event, user=self.guest_b), event)
				self.assertRaises(frappe.PermissionError, frappe.get_doc("Event", event).check_permission, "read")
		self.assertEqual(self._listed(self.guest_b), [])

	def test_guest_does_not_read_a_booking_they_are_not_on(self) -> None:
		with as_user(self.guest_a):
			self.assertFalse(frappe.has_permission("Event", "read", doc=self.stranger, user=self.guest_a))
		self.assertEqual(self._listed(self.guest_a).count(self.stranger), 0)

	def test_participant_rows_follow_their_event(self) -> None:
		"""The guest may read neither Event, so neither row."""
		row = frappe.db.get_value("Event Participants", {"parent": self.participated}, "name")
		other_row = frappe.db.get_value("Event Participants", {"parent": self.stranger}, "name")
		self.assertTrue(row and other_row)
		with as_user(self.guest_a):
			for name in (row, other_row):
				allowed = frappe.has_permission(
					"Event Participants", "read", doc=name, parent_doctype="Event", user=self.guest_a
				)
				self.assertFalse(allowed, name)
			listed = frappe.get_list(
				"Event Participants",
				filters={"name": ["in", [row, other_row]]},
				parent_doctype="Event",
				pluck="name",
			)
		self.assertEqual(listed, [])

	def test_desk_user_keeps_native_access(self) -> None:
		with as_user(self.desk):
			self.assertTrue(frappe.has_permission("Event", "read", doc=self.stranger, user=self.desk))
		self.assertEqual(self._listed(self.desk).count(self.stranger), 1)

	def test_the_scope_is_empty_for_desk_and_administrator(self) -> None:
		self.assertEqual(event_guard.event_query_conditions(user=self.desk, doctype="Event"), "")
		self.assertEqual(event_guard.event_participant_query_conditions(user="Administrator"), "")
		self.assertTrue(event_guard.event_has_permission(self.stranger, "read", user=self.desk))
		self.assertTrue(event_guard.event_has_permission(self.stranger, "read", user="Administrator"))
		# No document: the doctype-level check stays allowed; the list condition is what empties a list.
		self.assertTrue(event_guard.event_has_permission(None, "read", user=self.guest_a))


class TestEventCalendarRoute(FrappeTestCase):
	"""The calendar method and the Desk counter, over real HTTP with API-key auth, on a committed booking-shaped
	Event. A Website User gets nothing from either; a Desk calendar user keeps both."""

	def setUp(self) -> None:
		frappe.set_user("Administrator")
		self.residue = Residue()
		self.addCleanup(self.residue.cleanup)  # runs last: the records below are removed first
		self.guest = self.residue.user("l21-cal-guest", [])  # no Contact, no link to any booking
		self.staff = self.residue.user("l21-cal-staff", ["Sales User"])
		self.assertTrue(event_guard.is_website_user(self.guest.user))
		self.assertFalse(event_guard.is_website_user(self.staff.user))
		customer = frappe.get_doc(
			{"doctype": "Customer", "customer_name": unique("l21-cal-customer"), "customer_type": "Individual"}
		)
		customer.flags.ignore_links = True
		customer.insert(ignore_permissions=True)
		self.addCleanup(self._drop, "Customer", str(customer.name))
		self.subject = unique("Appointment with l21-cal")
		event = frappe.get_doc(
			{
				"doctype": "Event",
				"subject": self.subject,
				"starts_on": now_datetime().replace(hour=12, minute=0, second=0, microsecond=0),
				"event_type": "Public",
				"send_reminder": 0,
				"event_participants": [{"reference_doctype": "Customer", "reference_docname": customer.name}],
			}
		).insert(ignore_permissions=True)
		self.event = str(event.name)
		self.addCleanup(self._drop, "Event", self.event)
		frappe.db.commit()

	@staticmethod
	def _drop(doctype: str, name: str) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		if doctype == "Event":
			frappe.db.delete("Communication", {"reference_doctype": doctype, "reference_name": name})
			frappe.db.delete("DocShare", {"share_doctype": doctype, "share_name": name})
		frappe.delete_doc(doctype, name, force=True, ignore_permissions=True, ignore_missing=True)
		frappe.db.commit()

	def _calendar(self, principal: Principal) -> Response:
		day = getdate().isoformat()
		return http(
			"GET", GET_EVENTS, headers={**ACCEPT, **principal.auth}, query={"start": day, "end": day}
		)

	def _counter(self, principal: Principal, route: str) -> Response:
		# The counters answer only on a site whose setup wizard is complete; the test site's is not.
		with patch.object(frappe, "is_setup_complete", return_value=True):
			return http(
				"GET",
				f"/api/method/frappe.desk.notifications.{route}",
				headers={**ACCEPT, **principal.auth},
			)

	def _assert_no_booking_text(self, response: Response) -> None:
		text = frappe.as_json(response.body)
		self.assertNotIn(self.event, text)
		self.assertNotIn(self.subject, text)

	def _assert_refused(self, response: Response) -> None:
		self.assertEqual(response.status, 403, response.body)
		body: Any = response.body
		self.assertEqual(body.get("exc_type"), "PermissionError", body)
		self._assert_no_booking_text(response)

	def test_a_website_user_is_refused_the_calendar_route(self) -> None:
		self._assert_refused(self._calendar(self.guest))

	def test_a_website_user_gets_no_count_from_the_notification_counter_routes(self) -> None:
		"""The counter has no refusal of its own: a refused principal gets a zero count and the request succeeds."""
		for route in COUNTER_ROUTES:
			with self.subTest(route=route):
				response = self._counter(self.guest, route)
				self.assertEqual(response.status, 200, response.body)
				message: Any = response.message
				self.assertEqual(message["open_count_doctype"].get("Event", 0), 0, message)
				self._assert_no_booking_text(response)

	def test_a_website_user_gets_no_count_or_rows_from_the_counter_in_process(self) -> None:
		frappe.set_user(self.guest.user)
		try:
			self.assertEqual(desk_guard.get_todays_events(), 0)
			self.assertEqual(desk_guard.get_todays_events(as_list=True), [])
		finally:
			frappe.set_user("Administrator")

	def test_a_desk_calendar_user_keeps_the_calendar_and_the_counter(self) -> None:
		listed = self._calendar(self.staff)
		self.assertEqual(listed.status, 200, listed.body)
		rows: Any = listed.message
		self.assertIn(self.event, [row["name"] for row in rows])
		for route in COUNTER_ROUTES:
			with self.subTest(route=route):
				response = self._counter(self.staff, route)
				self.assertEqual(response.status, 200, response.body)
				message: Any = response.message
				self.assertGreaterEqual(message["open_count_doctype"].get("Event", 0), 1, message)

	def test_a_shared_event_is_refused_on_the_calendar_route_and_read_as_a_document(self) -> None:
		"""The calendar method is closed to every Website User, a DocShare included. The share still grants the normal
		document read (Frappe applies shares past every ``has_permission`` hook), which this change leaves as it is."""
		frappe.share.add_docshare(
			"Event", self.event, self.guest.user, read=1, flags={"ignore_share_permission": True}
		)
		frappe.db.commit()
		read = http("GET", f"/api/resource/Event/{self.event}", headers={**ACCEPT, **self.guest.auth})
		self.assertEqual(read.status, 200, read.body)
		body: Any = read.body
		self.assertEqual(body["data"]["name"], self.event)
		self._assert_refused(self._calendar(self.guest))
