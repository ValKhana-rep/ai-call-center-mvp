"""Website reserve form idempotency key on HD Ticket (S3-9b, ``acc_request_ref``).

A second insert of the same reference by the same guest fails with ``frappe.UniqueValidationError``;
the same reference from another guest does not collide; tickets without a reference do not collide;
a Guest session, a malformed reference and a change after insert are refused. The stored value is
the guest-scoped value, never the reference.

No test commits: each test runs in Frappe's test transaction.
"""

from __future__ import annotations

import frappe
from frappe.tests.utils import FrappeTestCase

from ai_call_center.ticket_request_ref import REF_FIELD, guest_scoped_value
from helpdesk.helpdesk.doctype.hd_ticket.api import new as helpdesk_new

REF = "AH-7K3M9Q"
OTHER_REF = "AH-2P9X4D"


def _website_user(stem: str) -> str:
	email = f"{stem}@example.test"
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": stem,
				"user_type": "Website User",
				"send_welcome_email": 0,
			}
		).insert(ignore_permissions=True)
	return email


def _portal_user(stem: str) -> str:
	"""A signed-in customer of the help portal: a Website User with Helpdesk's customer role."""
	email = _website_user(stem)
	user = frappe.get_doc("User", email)
	if "HD Customer" not in [row.role for row in user.roles]:
		user.add_roles("HD Customer")
	return email


class TestTicketRequestRef(FrappeTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.alice = _website_user("ref-alice")
		self.bob = _website_user("ref-bob")

	def _ticket(self, user: str, ref: str | None):
		frappe.set_user(user)
		doc = frappe.get_doc(
			{
				"doctype": "HD Ticket",
				"subject": "Booking request test",
				"description": "<p>test</p>",
				REF_FIELD: ref,
			}
		)
		return doc.insert(ignore_permissions=True)

	def test_second_insert_with_the_same_reference_by_the_same_guest_fails(self) -> None:
		first = self._ticket(self.alice, REF)
		self.assertEqual(first.get(REF_FIELD), guest_scoped_value(self.alice, REF))
		with self.assertRaises(frappe.UniqueValidationError):
			self._ticket(self.alice, REF)

	def test_the_same_reference_from_another_guest_does_not_collide(self) -> None:
		a = self._ticket(self.alice, REF)
		b = self._ticket(self.bob, REF)
		self.assertNotEqual(a.name, b.name)
		self.assertNotEqual(a.get(REF_FIELD), b.get(REF_FIELD))
		self.assertEqual(b.get(REF_FIELD), guest_scoped_value(self.bob, REF))

	def test_the_stored_value_is_the_guest_scoped_value_and_the_reference_is_normalised(self) -> None:
		doc = self._ticket(self.alice, "  ah-7k3m9q ")
		stored = frappe.db.get_value("HD Ticket", doc.name, REF_FIELD)
		self.assertEqual(stored, guest_scoped_value(self.alice, REF))
		self.assertNotEqual(stored, REF)
		self.assertEqual(len(stored), 64)

	def test_tickets_without_a_reference_do_not_collide(self) -> None:
		first = self._ticket(self.alice, None)
		second = self._ticket(self.alice, None)
		self.assertIsNone(first.get(REF_FIELD))
		self.assertIsNone(second.get(REF_FIELD))
		self.assertNotEqual(first.name, second.name)

	def test_a_guest_session_is_refused(self) -> None:
		with self.assertRaises(frappe.ValidationError):
			self._ticket("Guest", REF)

	def test_a_malformed_reference_is_refused(self) -> None:
		for bad in ("AH 7K3M9Q", "x", "AH-7K3M9Q;DROP"):
			with self.subTest(ref=bad), self.assertRaises(frappe.ValidationError):
				self._ticket(self.alice, bad)

	def test_the_reference_cannot_be_changed_after_insert(self) -> None:
		doc = self._ticket(self.alice, OTHER_REF)
		frappe.set_user(self.alice)
		doc.set(REF_FIELD, guest_scoped_value(self.bob, OTHER_REF))
		with self.assertRaises(frappe.ValidationError):
			doc.save(ignore_permissions=True)

	def _portal_ticket(self, user: str, ref: str | None) -> dict:
		"""Insert through the same path the help portal uses: Helpdesk's ``api.new``, not a bare insert."""
		frappe.set_user(user)
		return helpdesk_new({"subject": "Booking request test", "description": "<p>test</p>", REF_FIELD: ref})

	def test_a_portal_customer_insert_through_helpdesk_new_keeps_the_reference(self) -> None:
		# Helpdesk's customer reset empties read-only fields before the ACC hook; the field must survive it
		alice = _portal_user("ref-portal-alice")
		result = self._portal_ticket(alice, REF)
		stored = frappe.db.get_value("HD Ticket", result["name"], REF_FIELD)
		self.assertEqual(stored, guest_scoped_value(alice, REF))

	def test_a_second_portal_insert_with_the_same_reference_fails(self) -> None:
		alice = _portal_user("ref-portal-dup")
		self._portal_ticket(alice, REF)
		with self.assertRaises(frappe.UniqueValidationError):
			self._portal_ticket(alice, REF)

	def test_a_client_supplied_digest_is_rehashed_for_the_session_user(self) -> None:
		# a customer cannot plant another user's digest: the value is re-hashed with the session user
		alice = _portal_user("ref-plant-alice")
		bob = _portal_user("ref-plant-bob")
		bobs_digest = guest_scoped_value(bob, REF)
		result = self._portal_ticket(alice, bobs_digest)
		stored = frappe.db.get_value("HD Ticket", result["name"], REF_FIELD)
		self.assertNotEqual(stored, bobs_digest)
		self.assertEqual(stored, guest_scoped_value(alice, bobs_digest.upper()))
		# the planted value did not take Bob's key: his own insert of the reference still succeeds
		self.assertNotEqual(self._portal_ticket(bob, REF)["name"], result["name"])

	def test_blank_and_whitespace_references_are_stored_as_null(self) -> None:
		alice = _portal_user("ref-blank-alice")
		for blank in ("", "   "):
			with self.subTest(ref=blank):
				result = self._portal_ticket(alice, blank)
				self.assertIsNone(frappe.db.get_value("HD Ticket", result["name"], REF_FIELD))
