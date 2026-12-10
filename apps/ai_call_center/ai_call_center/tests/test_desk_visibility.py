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
	def test_ai_principals_see_nothing(self) -> None:
		for role in sorted(da.AI_PRINCIPAL_ROLES):
			with self.subTest(role=role):
				self.as_user(self.user([role]))
				self.assertEqual(self.tile(), [])
				self.assertEqual(self.workspaces(), set())
				self.assertEqual(self.rail(), set())
				self.assertFalse(da.has_call_center_access(frappe.session.user))

	def test_a_save_that_gives_an_ai_principal_a_desk_role_is_refused(self) -> None:
		for roles in (
			["AI Receptionist", da.STAFF_ROLE],
			["AI Trusted Runtime", da.MANAGER_ROLE, da.FLOW_PILOT_ROLE],
			["AI Automation", da.MANAGER_ROLE],
		):
			with self.subTest(roles=roles), self.assertRaises(frappe.PermissionError):
				self.user(roles)

	def test_adding_a_desk_role_later_is_refused_and_changes_nothing(self) -> None:
		name = self.user(["AI Receptionist"])
		doc = frappe.get_doc("User", name)
		doc.append("roles", {"role": da.MANAGER_ROLE})
		with self.assertRaises(frappe.PermissionError):
			doc.save(ignore_permissions=True)
		self.assertEqual({row.role for row in frappe.get_doc("User", name).roles}, {"AI Receptionist"})
		self.assertEqual(frappe.get_doc("User", name).get_blocked_modules(), [])

	def test_an_unrelated_edit_of_an_ai_principal_is_not_refused(self) -> None:
		name = self.user(["AI Receptionist"])
		doc = frappe.get_doc("User", name)
		doc.first_name = "D13b"
		doc.save(ignore_permissions=True)

	def test_ai_role_table_matches_the_boundary(self) -> None:
		self.assertEqual(da.ai_principal_roles(), da.AI_PRINCIPAL_ROLES)


class TestHumanNodRoleHoldersAreNotAIPrincipals(DeskVisibilityCase):
	def test_supervisor_and_manager_roles_keep_the_workspaces_their_staff_role_grants(self) -> None:
		self.as_user(self.user(["AI Team Supervisor", da.STAFF_ROLE]))
		self.assertEqual(len(self.tile()), 1)
		self.assertEqual(self.workspaces(), {da.CALL_CENTER_WORKSPACE})
		self.as_user(self.user(["AI Operations Manager", da.MANAGER_ROLE]))
		self.assertEqual(self.workspaces(), {da.CALL_CENTER_WORKSPACE, da.MANAGEMENT_WORKSPACE})
		self.assertEqual(self.rail(), {da.CALL_CENTER_WORKSPACE, da.MANAGEMENT_WORKSPACE})


class TestShippedRecords(DeskVisibilityCase):
	def test_workspaces_and_dock_are_installed_with_the_app(self) -> None:
		for name in da.WORKSPACE_ROLES:
			self.assertTrue(frappe.db.exists("Workspace", name), name)
			roles = {row.role for row in frappe.get_doc("Workspace", name).roles}
			self.assertEqual(roles, set(da.WORKSPACE_ROLES[name]), name)
		self.assertTrue(frappe.db.exists("Dock", APP))

	def test_flow_pilot_role_exists(self) -> None:
		self.assertTrue(frappe.db.exists("Role", da.FLOW_PILOT_ROLE))
