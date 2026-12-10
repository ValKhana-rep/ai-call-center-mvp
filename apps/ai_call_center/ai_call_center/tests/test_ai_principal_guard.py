"""Security guard: an AI principal is never given a staff or manager desk role (runs on a bench, hosted CI shard).

The pure role rules are checked without a bench in ``tests/test_ai_principal_guard.py`` at the repository root.

Users are created here and deleted in ``tearDown``; nothing is left behind for the CI residue check.
"""

from __future__ import annotations

import itertools
import json
from typing import Any

import frappe
from frappe.tests.utils import FrappeTestCase

from ai_call_center import ai_principal_guard as guard
from ai_call_center.tests.support import http
from ai_call_center.tests.test_boundary import BoundaryTestCase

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

	def test_giving_an_existing_staff_user_an_ai_role_is_refused_and_changes_nothing(self) -> None:
		for desk in sorted(guard.DESK_ROLES):
			with self.subTest(desk=desk):
				name = self.user([desk])
				doc = frappe.get_doc("User", name)
				doc.append("roles", {"role": "AI Receptionist"})
				with self.assertRaises(frappe.PermissionError):
					doc.save(ignore_permissions=True)
				self.assertEqual({row.role for row in frappe.get_doc("User", name).roles}, {desk})


REFUSAL = "An AI principal cannot also hold a staff role"
HAS_ROLE_ROUTES = {
	"v1": ("/api/resource/Has Role", "/api/resource/Has Role/{}"),
	"v2": ("/api/v2/document/Has Role", "/api/v2/document/Has Role/{}"),
}


class TestDirectHasRoleWrites(BoundaryTestCase):
	"""Frappe's REST API writes a ``Has Role`` row on its own, without running ``User.validate``: ``POST`` inserts the
	row, ``PUT`` saves the row before it re-saves the user. The ``Has Role`` hook closes both, over HTTP, for a
	System Manager (the only staff role that may write the roles field)."""

	def setUp(self) -> None:
		super().setUp()
		self.admin = self.residue.user("hr-admin", ["System Manager"])
		self.ai = self.residue.user("hr-ai", ["AI Receptionist"], keys=False)
		self.agent = self.residue.user("hr-agent", ["Agent"], keys=False)

	def roles(self, user: str) -> set[str]:
		frappe.db.rollback()  # the request committed on another connection
		return set(frappe.get_all("Has Role", filters={"parenttype": "User", "parent": user}, pluck="role"))

	def row(self, user: str, role: str) -> str:
		frappe.db.rollback()
		return frappe.db.get_value("Has Role", {"parenttype": "User", "parent": user, "role": role}, "name")

	def post(self, version: str, user: str, role: str) -> Any:
		return http(
			"POST",
			HAS_ROLE_ROUTES[version][0],
			headers=self.admin.auth,
			json_body={"parent": user, "parenttype": "User", "parentfield": "roles", "role": role},
		)

	def put(self, version: str, row: str, role: str) -> Any:
		return http("PUT", HAS_ROLE_ROUTES[version][1].format(row), headers=self.admin.auth, json_body={"role": role})

	def assertRefusedByTheGuard(self, response: Any) -> None:
		self.assertEqual(response.status, 403, response.body)
		self.assertIn(REFUSAL, json.dumps(response.body), response.body)

	def test_a_direct_has_role_insert_giving_an_ai_principal_a_desk_role_is_refused(self) -> None:
		for version, role in itertools.product(HAS_ROLE_ROUTES, sorted(guard.DESK_ROLES)):
			with self.subTest(version=version, role=role):
				self.assertRefusedByTheGuard(self.post(version, self.ai.user, role))
				self.assertEqual(self.roles(self.ai.user), {"AI Receptionist"})

	def test_a_direct_has_role_insert_giving_a_desk_user_an_ai_role_is_refused(self) -> None:
		for version, role in itertools.product(HAS_ROLE_ROUTES, sorted(guard.AI_PRINCIPAL_ROLES)):
			with self.subTest(version=version, role=role):
				self.assertRefusedByTheGuard(self.post(version, self.agent.user, role))
				self.assertEqual(self.roles(self.agent.user), {"Agent"})

	def test_a_direct_has_role_update_to_a_desk_role_is_refused_and_the_row_is_unchanged(self) -> None:
		for version in HAS_ROLE_ROUTES:
			with self.subTest(version=version):
				created = self.post(version, self.ai.user, "Sales User")  # allowed: control that the route works
				self.assertEqual(created.status, 200, created.body)
				row = self.row(self.ai.user, "Sales User")
				self.assertTrue(row, "the allowed row was stored")
				self.assertRefusedByTheGuard(self.put(version, row, "Agent"))
				self.assertEqual(self.roles(self.ai.user), {"AI Receptionist", "Sales User"})
				self.assertEqual(frappe.db.get_value("Has Role", row, "role"), "Sales User")
				frappe.delete_doc("Has Role", row, ignore_permissions=True, force=True)
				frappe.db.commit()

	def test_a_direct_has_role_update_giving_a_desk_user_an_ai_role_is_refused(self) -> None:
		created = self.post("v1", self.agent.user, "Sales User")
		self.assertEqual(created.status, 200, created.body)
		row = self.row(self.agent.user, "Sales User")
		self.assertRefusedByTheGuard(self.put("v1", row, "AI Automation"))
		self.assertEqual(self.roles(self.agent.user), {"Agent", "Sales User"})

	def test_direct_has_role_writes_that_do_not_combine_the_roles_are_accepted(self) -> None:
		"""Positive control: the refusals above come from the guard, not from permissions or the route."""
		for version in HAS_ROLE_ROUTES:
			with self.subTest(version=version):
				created = self.post(version, self.ai.user, "Sales User")
				self.assertEqual(created.status, 200, created.body)
				row = self.row(self.ai.user, "Sales User")
				self.assertTrue(row)
				updated = self.put(version, row, "Stock User")
				self.assertEqual(updated.status, 200, updated.body)
				self.assertEqual(self.roles(self.ai.user), {"AI Receptionist", "Stock User"})
				frappe.delete_doc("Has Role", row, ignore_permissions=True, force=True)
				frappe.db.commit()
		agent_row = self.post("v1", self.agent.user, "Stock User")
		self.assertEqual(agent_row.status, 200, agent_row.body)
		self.assertEqual(self.roles(self.agent.user), {"Agent", "Stock User"})
