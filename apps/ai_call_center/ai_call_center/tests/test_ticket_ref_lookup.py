"""``ticket_ref.find_my_ticket`` (S3-9b): the owner-only lookup of a reserve-form reference.

Owner only: a user gets their own ticket for a reference and never another user's, whatever the subject
text says. A Guest is refused (403), a malformed reference is refused (417), and the lookup still works
after the subject is edited.

No test commits: each test runs in Frappe's test transaction.
"""

from __future__ import annotations

import frappe
from frappe.tests.utils import FrappeTestCase

from ai_call_center.api.ticket_ref import find_my_ticket
from ai_call_center.ticket_request_ref import REF_FIELD
from helpdesk.helpdesk.doctype.hd_ticket.api import new as helpdesk_new

REF = "AH-7K3M9Q"


def _portal_user(stem: str) -> str:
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
	user = frappe.get_doc("User", email)
	if "HD Customer" not in [row.role for row in user.roles]:
		user.add_roles("HD Customer")
	return email


class TestFindMyTicket(FrappeTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.alice = _portal_user("lookup-alice")
		self.bob = _portal_user("lookup-bob")

	def _portal_ticket(self, user: str, ref: str) -> str:
		frappe.set_user(user)
		return helpdesk_new({"subject": "Booking request test", "description": "<p>test</p>", REF_FIELD: ref})["name"]

	def test_the_owner_gets_their_own_ticket(self) -> None:
		name = self._portal_ticket(self.alice, REF)
		frappe.set_user(self.alice)
		self.assertEqual(find_my_ticket(REF), {"ticket": name})

	def test_another_users_ticket_for_the_same_reference_is_not_returned(self) -> None:
		self._portal_ticket(self.alice, REF)
		frappe.set_user(self.bob)
		self.assertEqual(find_my_ticket(REF), {"ticket": None})

	def test_the_reference_is_normalised_before_the_lookup(self) -> None:
		name = self._portal_ticket(self.alice, REF)
		frappe.set_user(self.alice)
		self.assertEqual(find_my_ticket("  ah-7k3m9q "), {"ticket": name})

	def test_a_reference_with_no_ticket_returns_null(self) -> None:
		frappe.set_user(self.alice)
		self.assertEqual(find_my_ticket("AH-ZZZZZZ"), {"ticket": None})

	def test_a_guest_is_refused(self) -> None:
		self._portal_ticket(self.alice, REF)
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			find_my_ticket(REF)

	def test_a_malformed_reference_is_refused(self) -> None:
		frappe.set_user(self.alice)
		for bad in ("", "   ", None, "AH 7K3M9Q", "x", "AH-7K3M9Q;DROP"):
			with self.subTest(ref=bad), self.assertRaises(frappe.ValidationError):
				find_my_ticket(bad)

	def test_the_lookup_works_after_the_subject_is_edited(self) -> None:
		name = self._portal_ticket(self.alice, REF)
		frappe.db.set_value("HD Ticket", name, "subject", "Edited by the agent")
		frappe.set_user(self.alice)
		self.assertEqual(find_my_ticket(REF), {"ticket": name})
