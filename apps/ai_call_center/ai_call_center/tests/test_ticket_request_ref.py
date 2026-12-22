"""Website reserve form idempotency key on HD Ticket (S3-9b, ``acc_request_ref``).

A second insert of the same reference by the same guest fails with ``frappe.UniqueValidationError``;
the same reference from another guest does not collide; tickets without a reference do not collide;
a Guest session, a malformed reference and a change after insert are refused. The stored value is
the guest-scoped value, never the reference.

Isolation: Helpdesk's ``api.new`` commits, so the transaction rollback cannot undo the tickets these
tests create. Every test therefore uses its own reference, tracks the tickets it
creates in ``self.tickets``, and deletes exactly those rows as Administrator in ``tearDown``.
The two portal users are fixed and created once per class: per-test users trip Frappe's
per-hour user-creation throttle when CI runs the module twice, and the per-test reference
already keeps the stored values apart. ``tearDownClass`` deletes the audit rows that
the users' role changes write (``staff_session_revocation``, since an app-clock mark in
``setUpClass``), so CI's end-of-shard residue check passes.
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import now_datetime
from helpdesk.helpdesk.doctype.hd_ticket.api import new as helpdesk_new

from ai_call_center.ticket_request_ref import REF_FIELD, guest_scoped_value


def _unique_ref() -> str:
	"""A reference in the reserve form's AH-XXXXXX shape that no other test uses."""
	return f"AH-{frappe.generate_hash(length=8).upper()}"


def _website_user(stem: str) -> str:
	"""A Website User created as Administrator; the caller's session user is restored afterwards."""
	email = f"{stem}@example.test"
	previous = frappe.session.user
	frappe.set_user("Administrator")
	try:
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
	finally:
		frappe.set_user(previous)
	return email


def _portal_user(stem: str) -> str:
	"""A signed-in customer of the help portal: a Website User with Helpdesk's customer role, added as Administrator."""
	email = _website_user(stem)
	previous = frappe.session.user
	frappe.set_user("Administrator")
	try:
		user = frappe.get_doc("User", email)
		if "HD Customer" not in [row.role for row in user.roles]:
			user.add_roles("HD Customer")
	finally:
		frappe.set_user(previous)
	return email


class TestTicketRequestRef(FrappeTestCase):
	alice: str
	bob: str
	_log_mark: Any

	@classmethod
	def setUpClass(cls) -> None:
		super().setUpClass()
		frappe.set_user("Administrator")
		# Mark taken before the users exist (their role changes write audit rows after it)
		cls._log_mark = now_datetime()  # the app clock, the one that stamps creation
		# Portal customers, not bare Website Users: Helpdesk's after_insert opens a Communication as the session user
		cls.alice = _portal_user("ref-alice-s3-9b")
		cls.bob = _portal_user("ref-bob-s3-9b")
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls) -> None:
		frappe.set_user("Administrator")
		# Flush a scheduled staff-session revocation first (its after_commit writes the row)
		frappe.db.commit()
		frappe.db.sql(
			"DELETE FROM `tabAI Action Log` WHERE action = %s AND creation >= %s",
			("staff_session_revocation", cls._log_mark),
		)
		frappe.db.commit()
		super().tearDownClass()

	def setUp(self) -> None:
		super().setUp()
		frappe.set_user("Administrator")
		self.tickets: list[str] = []
		self.ref = _unique_ref()
		self.other_ref = _unique_ref()

	def tearDown(self) -> None:
		frappe.set_user("Administrator")
		for name in self.tickets:
			frappe.db.delete("HD Ticket", {"name": name})
		frappe.db.commit()
		super().tearDown()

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
		inserted = doc.insert(ignore_permissions=True)
		self.tickets.append(inserted.name)
		return inserted

	def test_second_insert_with_the_same_reference_by_the_same_guest_fails(self) -> None:
		first = self._ticket(self.alice, self.ref)
		self.assertEqual(first.get(REF_FIELD), guest_scoped_value(self.alice, self.ref))
		with self.assertRaises(frappe.UniqueValidationError):
			self._ticket(self.alice, self.ref)

	def test_the_same_reference_from_another_guest_does_not_collide(self) -> None:
		a = self._ticket(self.alice, self.ref)
		b = self._ticket(self.bob, self.ref)
		self.assertNotEqual(a.name, b.name)
		self.assertNotEqual(a.get(REF_FIELD), b.get(REF_FIELD))
		self.assertEqual(b.get(REF_FIELD), guest_scoped_value(self.bob, self.ref))

	def test_the_stored_value_is_the_guest_scoped_value_and_the_reference_is_normalised(self) -> None:
		doc = self._ticket(self.alice, f"  {self.ref.lower()} ")
		stored = frappe.db.get_value("HD Ticket", doc.name, REF_FIELD)
		self.assertEqual(stored, guest_scoped_value(self.alice, self.ref))
		self.assertNotEqual(stored, self.ref)
		self.assertEqual(len(stored), 64)

	def test_tickets_without_a_reference_do_not_collide(self) -> None:
		first = self._ticket(self.alice, None)
		second = self._ticket(self.alice, None)
		self.assertIsNone(first.get(REF_FIELD))
		self.assertIsNone(second.get(REF_FIELD))
		self.assertNotEqual(first.name, second.name)

	def test_a_guest_session_is_refused(self) -> None:
		with self.assertRaises(frappe.ValidationError):
			self._ticket("Guest", self.ref)

	def test_a_malformed_reference_is_refused(self) -> None:
		for bad in ("AH 7K3M9Q", "x", "AH-7K3M9Q;DROP"):
			with self.subTest(ref=bad), self.assertRaises(frappe.ValidationError):
				self._ticket(self.alice, bad)

	def test_the_reference_cannot_be_changed_after_insert(self) -> None:
		doc = self._ticket(self.alice, self.other_ref)
		frappe.set_user(self.alice)
		doc.set(REF_FIELD, guest_scoped_value(self.bob, self.other_ref))
		with self.assertRaises(frappe.ValidationError):
			doc.save(ignore_permissions=True)

	def _portal_ticket(self, user: str, ref: str | None) -> dict:
		"""Insert through the same path the help portal uses: Helpdesk's ``api.new``, not a bare insert."""
		frappe.set_user(user)
		result = helpdesk_new({"subject": "Booking request test", "description": "<p>test</p>", REF_FIELD: ref})
		self.tickets.append(result["name"])
		return result

	def test_a_portal_customer_insert_through_helpdesk_new_keeps_the_reference(self) -> None:
		# Helpdesk's customer reset empties read-only fields before the ACC hook; the field must survive it
		alice = _portal_user(f"ref-portal-alice-{frappe.generate_hash(length=8)}")
		result = self._portal_ticket(alice, self.ref)
		stored = frappe.db.get_value("HD Ticket", result["name"], REF_FIELD)
		self.assertEqual(stored, guest_scoped_value(alice, self.ref))

	def test_a_second_portal_insert_with_the_same_reference_fails(self) -> None:
		alice = _portal_user(f"ref-portal-dup-{frappe.generate_hash(length=8)}")
		self._portal_ticket(alice, self.ref)
		with self.assertRaises(frappe.UniqueValidationError):
			self._portal_ticket(alice, self.ref)

	def test_a_client_supplied_digest_is_rehashed_for_the_session_user(self) -> None:
		# a customer cannot plant another user's digest: the value is re-hashed with the session user
		alice = _portal_user(f"ref-plant-alice-{frappe.generate_hash(length=8)}")
		bob = _portal_user(f"ref-plant-bob-{frappe.generate_hash(length=8)}")
		bobs_digest = guest_scoped_value(bob, self.ref)
		result = self._portal_ticket(alice, bobs_digest)
		stored = frappe.db.get_value("HD Ticket", result["name"], REF_FIELD)
		self.assertNotEqual(stored, bobs_digest)
		self.assertEqual(stored, guest_scoped_value(alice, bobs_digest.upper()))
		# the planted value did not take Bob's key: his own insert of the reference still succeeds
		self.assertNotEqual(self._portal_ticket(bob, self.ref)["name"], result["name"])

	def test_blank_and_whitespace_references_are_stored_as_null(self) -> None:
		alice = _portal_user(f"ref-blank-alice-{frappe.generate_hash(length=8)}")
		for blank in ("", "   "):
			with self.subTest(ref=blank):
				result = self._portal_ticket(alice, blank)
				self.assertIsNone(frappe.db.get_value("HD Ticket", result["name"], REF_FIELD))
