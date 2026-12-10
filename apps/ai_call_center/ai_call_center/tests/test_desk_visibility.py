"""Unified Frappe desktop (D13): who sees the Call Center tile, rail and workspaces.

Runs on a bench (hosted CI shard). It drives the native Frappe entry points a desk session uses: ``get_apps`` (the
apps screen), ``get_workspaces`` (the workspace list) and ``get_app_entry_set`` (the rail). The pure role table is checked
without a bench in ``tests/test_desk_access.py`` at the repository root.

Users are created here and deleted in ``tearDown``; nothing is left behind for the CI residue check.
"""

from __future__ import annotations

import frappe
from frappe.tests.utils import FrappeTestCase

from ai_call_center import desk_access as da

PREFIX = "d13-desk"
APP = "ai_call_center"


class DeskVisibilityCase(FrappeTestCase):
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
				"first_name": "D13",
				"send_welcome_email": 0,
				"roles": [{"role": role} for role in roles],
			}
		).insert(ignore_permissions=True)
		self.users.append(doc.name)
		frappe.db.commit()
		return doc.name

	def as_user(self, user: str) -> None:
		frappe.set_user(user)
		# The desk's per-request memos would otherwise answer for the previous user in this test process.
		if hasattr(frappe.local, "request_cache"):
			frappe.local.request_cache.clear()

	def tile(self) -> list[dict]:
		from frappe.apps import get_apps

		return [app for app in get_apps() if app.get("name") == APP]

	def workspaces(self) -> set[str]:
		from frappe.desk.desktop import get_workspaces

		names = {page.name for page in get_workspaces()["pages"]}
		return names & set(da.WORKSPACE_ROLES)

	def rail(self) -> set[str]:
		from frappe.desk.doctype.dock.dock import get_app_entry_set

		return {entry["link_to"] for entry in get_app_entry_set(APP)}


class TestStaffSeesCallCenter(DeskVisibilityCase):
	def test_staff_gets_the_tile_and_the_call_center_only(self) -> None:
		self.as_user(self.user([da.STAFF_ROLE]))
		self.assertEqual(len(self.tile()), 1)
		self.assertEqual(self.tile()[0]["route"], da.APPS_SCREEN_ROUTE)
		self.assertEqual(self.workspaces(), {da.CALL_CENTER_WORKSPACE})
		self.assertEqual(self.rail(), {da.CALL_CENTER_WORKSPACE})

	def test_manager_also_sees_management_but_not_flow(self) -> None:
		self.as_user(self.user([da.MANAGER_ROLE]))
		self.assertEqual(self.workspaces(), {da.CALL_CENTER_WORKSPACE, da.MANAGEMENT_WORKSPACE})
		self.assertEqual(self.rail(), {da.CALL_CENTER_WORKSPACE, da.MANAGEMENT_WORKSPACE})

	def test_flow_needs_the_pilot_role(self) -> None:
		self.as_user(self.user([da.MANAGER_ROLE, da.FLOW_PILOT_ROLE]))
		self.assertEqual(
			self.workspaces(),
			{da.CALL_CENTER_WORKSPACE, da.MANAGEMENT_WORKSPACE, da.FLOW_WORKSPACE},
		)
		self.assertEqual(
			self.rail(),
			{da.CALL_CENTER_WORKSPACE, da.MANAGEMENT_WORKSPACE, da.FLOW_WORKSPACE},
		)

	def test_a_user_with_no_acc_role_sees_no_tile_and_no_workspace(self) -> None:
		self.as_user(self.user(["Sales User"]))
		self.assertEqual(self.tile(), [])
		self.assertEqual(self.workspaces(), set())
		self.assertEqual(self.rail(), set())
		self.assertFalse(da.has_call_center_access(frappe.session.user))


class TestAIPrincipalsSeeNothing(DeskVisibilityCase):
	def test_ai_principals_with_only_ai_roles_see_nothing(self) -> None:
		for role in sorted(da.AI_PRINCIPAL_ROLES):
			with self.subTest(role=role):
				self.as_user(self.user([role]))
				self.assertEqual(self.tile(), [])
				self.assertEqual(self.workspaces(), set())
				self.assertEqual(self.rail(), set())

	def test_apps_tile_stays_hidden_when_a_staff_role_is_added_to_an_ai_principal_by_mistake(self) -> None:
		# Frappe's Workspace `roles` table is allow-any-of: it cannot express "deny AI roles", so the
		# workspaces themselves open for a staff role held by mistake. The apps-screen tile is the part
		# this change gates (AI roles are checked first), and the seed keeps AI principals off staff
		# roles (root test `test_seeded_ai_principals_hold_no_staff_role`).
		for roles in (
			["AI Receptionist", da.STAFF_ROLE],
			["AI Trusted Runtime", da.MANAGER_ROLE, da.FLOW_PILOT_ROLE],
			["AI Operations Manager", da.MANAGER_ROLE],
		):
			with self.subTest(roles=roles):
				self.as_user(self.user(roles))
				self.assertEqual(self.tile(), [])
				self.assertFalse(da.has_call_center_access(frappe.session.user))


class TestShippedRecords(DeskVisibilityCase):
	def test_workspaces_and_dock_are_installed_with_the_app(self) -> None:
		for name in da.WORKSPACE_ROLES:
			self.assertTrue(frappe.db.exists("Workspace", name), name)
			roles = {row.role for row in frappe.get_doc("Workspace", name).roles}
			self.assertEqual(roles, set(da.WORKSPACE_ROLES[name]), name)
		self.assertTrue(frappe.db.exists("Dock", APP))

	def test_flow_pilot_role_exists(self) -> None:
		self.assertTrue(frappe.db.exists("Role", da.FLOW_PILOT_ROLE))
