"""Security guard: an AI principal is never given a staff or manager desk role (runs on a bench, hosted CI shard).

The pure role rules are checked without a bench in ``tests/test_ai_principal_guard.py`` at the repository root.

Users are created here and deleted in ``tearDown``; nothing is left behind for the CI residue check.
"""

from __future__ import annotations

import frappe
from frappe.tests.utils import FrappeTestCase

from ai_call_center import ai_principal_guard as guard

PREFIX = "ai-principal-guard"


class AIPrincipalGuardCase(FrappeTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.users: list[str] = []

	def tearDown(self) -> None:
		frappe.set_user("Administrator")
		for user in self.users:
			if frappe.db.exists("User", user):
				frappe.delete_doc("User", user, ignore_permissions=True, force=True, delete_permanently=True)
		frappe.db.commit()
		super().tearDown()

	def user(self, roles: list[str]) -> str:
		email = f"{PREFIX}-{frappe.generate_hash(length=10)}@example.test"
		doc = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "AIG",
				"send_welcome_email": 0,
				"roles": [{"role": role} for role in roles],
			}
		).insert(ignore_permissions=True)
		self.users.append(doc.name)
		frappe.db.commit()
		return doc.name


class TestAIPrincipalGuard(AIPrincipalGuardCase):
	def test_a_save_that_gives_an_ai_principal_a_desk_role_is_refused(self) -> None:
		for roles in (
			["AI Receptionist", guard.STAFF_ROLE],
			["AI Trusted Runtime", guard.MANAGER_ROLE],
			["AI Automation", guard.MANAGER_ROLE],
		):
			with self.subTest(roles=roles), self.assertRaises(frappe.PermissionError):
				self.user(roles)

	def test_adding_a_desk_role_later_is_refused_and_changes_nothing(self) -> None:
		name = self.user(["AI Receptionist"])
		doc = frappe.get_doc("User", name)
		doc.append("roles", {"role": guard.MANAGER_ROLE})
		with self.assertRaises(frappe.PermissionError):
			doc.save(ignore_permissions=True)
		self.assertEqual({row.role for row in frappe.get_doc("User", name).roles}, {"AI Receptionist"})
		self.assertEqual(frappe.get_doc("User", name).get_blocked_modules(), [])

	def test_an_unrelated_edit_of_an_ai_principal_is_not_refused(self) -> None:
		name = self.user(["AI Receptionist"])
		doc = frappe.get_doc("User", name)
		doc.first_name = "AIGb"
		doc.save(ignore_permissions=True)

	def test_ai_role_table_matches_the_boundary(self) -> None:
		self.assertEqual(guard.ai_principal_roles(), guard.AI_PRINCIPAL_ROLES)
