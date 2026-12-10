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
NATIVE_REFUSAL = "Insufficient Permission Level"
HAS_ROLE_ROUTES = {
	"v1": ("/api/resource/Has Role", "/api/resource/Has Role/{}"),
	"v2": ("/api/v2/document/Has Role", "/api/v2/document/Has Role/{}"),
}


class TestDirectHasRoleWrites(BoundaryTestCase):
	"""Frappe's REST API writes a ``Has Role`` row on its own, without running ``User.validate``: ``POST`` inserts the
	row, ``PUT`` saves the row before it re-saves the user. The ``Has Role`` row hook closes both.

	Who can reach those writes (Frappe v16.65, ``frappe/permissions.py`` ``has_child_permission``): the ``roles`` field
	of ``User`` is permlevel 1 and the standard permlevel-1 rule of ``System Manager`` is ``read`` + ``write`` only, with
	no ``create``. A child row is checked at the permlevel of its parent field, so:

	* ``PUT`` (``write``) is open to a ``System Manager`` and to ``Administrator``;
	* ``POST`` (``create``) is refused natively ("Insufficient Permission Level for User") to every principal except
	  ``Administrator``, who is not subject to permission checks.

	So the ``PUT`` tests run as both principals, the ``POST`` guard tests run as ``Administrator`` (its API key, over
	HTTP), and a separate test pins that a ``System Manager`` is refused natively on ``POST``: the hook is then defence
	in depth for that route (it also covers a principal that is later granted ``create`` at permlevel 1). Rows that a
	``PUT`` changes are seeded in-process, as ``Residue.user`` does for AI + desk fixtures, because the seeding ``POST``
	is not available to a ``System Manager``."""

	def setUp(self) -> None:
		super().setUp()
		self.sysmgr = self.residue.user("hr-admin", ["System Manager"])
		self.principals = {"administrator": self.admin_auth(), "system_manager": self.sysmgr.auth}
		self.ai = self.residue.user("hr-ai", ["AI Receptionist"], keys=False)
		self.agent = self.residue.user("hr-agent", ["Agent"], keys=False)

	def roles(self, user: str) -> set[str]:
		frappe.db.rollback()  # the request committed on another connection
		return set(frappe.get_all("Has Role", filters={"parenttype": "User", "parent": user}, pluck="role"))

	def row(self, user: str, role: str) -> str:
		frappe.db.rollback()
		return frappe.db.get_value("Has Role", {"parenttype": "User", "parent": user, "role": role}, "name")

	def seed(self, user: str, role: str) -> str:
		"""A committed ``Has Role`` row written without document events (the rows go with the user in cleanup)."""
		frappe.get_doc(
			{
				"doctype": "Has Role",
				"parent": user,
				"parenttype": "User",
				"parentfield": "roles",
				"role": role,
			}
		).db_insert()
		frappe.db.commit()
		row = self.row(user, role)
		self.assertTrue(row, "the seeded row was stored")
		return row

	def fresh(self, label: str, role: str) -> str:
		return self.residue.user(label, [role], keys=False).user

	def post(self, version: str, headers: dict[str, str], user: str, role: str) -> Any:
		return http(
			"POST",
			HAS_ROLE_ROUTES[version][0],
			headers=headers,
			json_body={"parent": user, "parenttype": "User", "parentfield": "roles", "role": role},
		)

	def put(self, version: str, headers: dict[str, str], row: str, role: str) -> Any:
		return http("PUT", HAS_ROLE_ROUTES[version][1].format(row), headers=headers, json_body={"role": role})

	def assertRefusedByTheGuard(self, response: Any) -> None:
		self.assertEqual(response.status, 403, response.body)
		self.assertIn(REFUSAL, json.dumps(response.body), response.body)

	def test_a_direct_has_role_insert_giving_an_ai_principal_a_desk_role_is_refused(self) -> None:
		for version, role in itertools.product(HAS_ROLE_ROUTES, sorted(guard.DESK_ROLES)):
			with self.subTest(version=version, role=role):
				self.assertRefusedByTheGuard(
					self.post(version, self.principals["administrator"], self.ai.user, role)
				)
				self.assertEqual(self.roles(self.ai.user), {"AI Receptionist"})

	def test_a_direct_has_role_insert_giving_a_desk_user_an_ai_role_is_refused(self) -> None:
		for version, role in itertools.product(HAS_ROLE_ROUTES, sorted(guard.AI_PRINCIPAL_ROLES)):
			with self.subTest(version=version, role=role):
				self.assertRefusedByTheGuard(
					self.post(version, self.principals["administrator"], self.agent.user, role)
				)
				self.assertEqual(self.roles(self.agent.user), {"Agent"})

	def test_the_has_role_insert_hook_refuses_in_process_as_administrator(self) -> None:
		"""The hook itself, with no HTTP layer: ``Administrator`` passes the native permission check, so only the hook
		can produce the refusal (the same call as ``frappe.new_doc(...).insert()`` in the v1 ``create_doc``)."""
		frappe.set_user("Administrator")
		for user, role in (
			(self.ai.user, "Agent"),
			(self.ai.user, "Agent Manager"),
			(self.agent.user, "AI Receptionist"),
		):
			with self.subTest(user=user, role=role), self.assertRaisesRegex(frappe.PermissionError, REFUSAL):
				frappe.new_doc(
					"Has Role", parent=user, parenttype="User", parentfield="roles", role=role
				).insert()
		self.assertEqual(self.roles(self.ai.user), {"AI Receptionist"})
		self.assertEqual(self.roles(self.agent.user), {"Agent"})

	def test_a_system_manager_cannot_insert_a_has_role_row_natively(self) -> None:
		"""Pins the native block: permlevel-1 ``create`` is not granted to ``System Manager``, so the refusal here is
		Frappe's own (and the guard's message is absent). The hook stays as defence in depth for this route."""
		for version, role in itertools.product(HAS_ROLE_ROUTES, ("Agent", "AI Automation", "Sales User")):
			with self.subTest(version=version, role=role):
				user = self.ai.user if role != "AI Automation" else self.agent.user
				response = self.post(version, self.principals["system_manager"], user, role)
				body = json.dumps(response.body)
				self.assertEqual(response.status, 403, response.body)
				self.assertIn(NATIVE_REFUSAL, body)
				self.assertNotIn(REFUSAL, body)
				self.assertEqual(self.roles(self.ai.user), {"AI Receptionist"})
				self.assertEqual(self.roles(self.agent.user), {"Agent"})

	def test_a_direct_has_role_update_to_a_desk_role_is_refused_and_the_row_is_unchanged(self) -> None:
		for (principal, headers), version in itertools.product(self.principals.items(), HAS_ROLE_ROUTES):
			with self.subTest(principal=principal, version=version):
				ai = self.fresh("hr-ai-put", "AI Receptionist")
				row = self.seed(ai, "Sales User")  # a non-conflicting row, then re-pointed at a desk role
				self.assertRefusedByTheGuard(self.put(version, headers, row, "Agent"))
				self.assertEqual(self.roles(ai), {"AI Receptionist", "Sales User"})
				self.assertEqual(frappe.db.get_value("Has Role", row, "role"), "Sales User")

	def test_a_direct_has_role_update_giving_a_desk_user_an_ai_role_is_refused(self) -> None:
		for (principal, headers), version in itertools.product(self.principals.items(), HAS_ROLE_ROUTES):
			with self.subTest(principal=principal, version=version):
				agent = self.fresh("hr-agent-put", "Agent")
				row = self.seed(agent, "Sales User")
				self.assertRefusedByTheGuard(self.put(version, headers, row, "AI Automation"))
				self.assertEqual(self.roles(agent), {"Agent", "Sales User"})
				self.assertEqual(frappe.db.get_value("Has Role", row, "role"), "Sales User")

	def test_direct_has_role_writes_that_do_not_combine_the_roles_are_accepted(self) -> None:
		"""Positive control: the refusals above come from the guard, not from permissions or the route. ``PUT`` is
		accepted for both principals, ``POST`` for ``Administrator`` (a ``System Manager`` ``POST`` is native-refused)."""
		for (principal, headers), version in itertools.product(self.principals.items(), HAS_ROLE_ROUTES):
			with self.subTest(principal=principal, version=version, route="PUT"):
				ai = self.fresh("hr-ai-ok", "AI Receptionist")
				row = self.seed(ai, "Sales User")
				updated = self.put(version, headers, row, "Stock User")
				self.assertEqual(updated.status, 200, updated.body)
				self.assertEqual(self.roles(ai), {"AI Receptionist", "Stock User"})
		for version in HAS_ROLE_ROUTES:
			with self.subTest(principal="administrator", version=version, route="POST"):
				ai = self.fresh("hr-ai-post", "AI Receptionist")
				created = self.post(version, self.principals["administrator"], ai, "Sales User")
				self.assertEqual(created.status, 200, created.body)
				self.assertEqual(self.roles(ai), {"AI Receptionist", "Sales User"})
				agent = self.fresh("hr-agent-post", "Agent")
				created = self.post(version, self.principals["administrator"], agent, "Stock User")
				self.assertEqual(created.status, 200, created.body)
				self.assertEqual(self.roles(agent), {"Agent", "Stock User"})
