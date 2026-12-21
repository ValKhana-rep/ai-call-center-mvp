"""L-21 Event privacy: a Website User reads only the Events they own or participate in (``event_guard``).

ERPNext books every appointment as a Public ``Event`` whose only participant is the customer, and the ``All`` role
reads Public Events, so a portal guest could read every booking Event natively. These tests pin the deny-by-default
scope on the native read paths: ``frappe.has_permission`` (document level), ``Document.check_permission`` (what
``frappe.get_doc`` callers hit) and ``frappe.get_list`` (the permission query conditions). A Desk user keeps the
native rules. The matrix rows in ``tests/data/role_matrix.json`` (``guest_a`` on ``Event`` and ``Event Participants``)
are evaluated by ``test_s3_4_role_matrix``.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import now_datetime

from ai_call_center import event_guard
from ai_call_center.tests.support import unique

SYSTEM_MANAGER = "System Manager"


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

	def test_owner_reads_their_event(self) -> None:
		with as_user(self.guest_a):
			self.assertTrue(frappe.has_permission("Event", "read", doc=self.owned, user=self.guest_a))
			frappe.get_doc("Event", self.owned).check_permission("read")
		self.assertEqual(self._listed(self.guest_a).count(self.owned), 1)

	def test_participant_reads_the_event(self) -> None:
		with as_user(self.guest_a):
			self.assertTrue(frappe.has_permission("Event", "read", doc=self.participated, user=self.guest_a))
			frappe.get_doc("Event", self.participated).check_permission("read")
		self.assertEqual(self._listed(self.guest_a).count(self.participated), 1)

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
		row = frappe.db.get_value("Event Participants", {"parent": self.participated}, "name")
		other_row = frappe.db.get_value("Event Participants", {"parent": self.stranger}, "name")
		self.assertTrue(row and other_row)
		with as_user(self.guest_a):
			for name, expected in ((row, True), (other_row, False)):
				allowed = frappe.has_permission(
					"Event Participants", "read", doc=name, parent_doctype="Event", user=self.guest_a
				)
				self.assertEqual(bool(allowed), expected, name)

	def test_desk_user_keeps_native_access(self) -> None:
		with as_user(self.desk):
			self.assertTrue(frappe.has_permission("Event", "read", doc=self.stranger, user=self.desk))
		self.assertEqual(self._listed(self.desk).count(self.stranger), 1)

	def test_the_scope_is_empty_for_desk_and_administrator(self) -> None:
		self.assertEqual(event_guard.event_query_conditions(user=self.desk, doctype="Event"), "")
		self.assertEqual(event_guard.event_participant_query_conditions(user="Administrator"), "")
		self.assertTrue(event_guard.event_has_permission(self.stranger, "read", user=self.desk))
		self.assertTrue(event_guard.event_has_permission(self.stranger, "read", user="Administrator"))
