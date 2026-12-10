"""Role rename/merge guard through Frappe's real entry points (``role_guard.py``, docs/12 §1.7).

``frappe.rename_doc`` and ``frappe.client.rename_doc`` run ``Role.before_rename`` for every validated rename or merge, so a
protected ACC role can be neither renamed, merged into, nor merged from. A refusal must leave the ``Role`` and ``Has Role``
rows untouched; an unrelated role still renames and merges. ``force=True`` is passed so the refusal under test is the ACC
guard, not Frappe's own ``allow_rename`` check. The temporary roles are removed in cleanup.
"""

from __future__ import annotations

import frappe
from frappe.client import rename_doc as client_rename_doc
from frappe.tests.utils import FrappeTestCase

from ai_call_center.role_guard import PROTECTED_ROLES
from ai_call_center.tests.support import unique

PROTECTED = sorted(PROTECTED_ROLES)


class TestRoleRenameGuard(FrappeTestCase):
	def setUp(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		self.temp_roles: list[str] = []
		self.addCleanup(self._cleanup)
		for role in PROTECTED:
			self.assertTrue(frappe.db.exists("Role", role), f"protected role {role} is not on this site")

	def _cleanup(self) -> None:
		frappe.db.rollback()
		for role in self.temp_roles:
			frappe.db.delete("Has Role", {"role": role})
			frappe.db.delete("Role", {"name": role})
		frappe.db.commit()

	def _temp_role(self, label: str) -> str:
		name = unique(label)
		frappe.get_doc({"doctype": "Role", "role_name": name, "desk_access": 0}).insert(
			ignore_permissions=True
		)
		self.temp_roles.append(name)
		return name

	def _snapshot(self, roles: list[str]) -> dict[str, object]:
		"""The Role rows and Has Role rows of ``roles`` (and nothing else), for an unchanged-after-refusal check."""
		return {
			"roles": sorted(frappe.get_all("Role", filters={"name": ["in", roles]}, pluck="name")),
			"holders": sorted(
				(row.parent, row.role)
				for row in frappe.get_all(
					"Has Role", filters={"role": ["in", roles]}, fields=["parent", "role"]
				)
			),
		}

	def _assert_refused(self, doctype_roles: list[str], old: str, new: str, merge: bool) -> None:
		before = self._snapshot(doctype_roles)
		with self.assertRaises(frappe.PermissionError):
			frappe.rename_doc("Role", old, new, merge=merge, force=True)
		self.assertEqual(self._snapshot(doctype_roles), before)

	def test_plain_rename_of_a_protected_role_is_refused(self) -> None:
		for role in PROTECTED:
			with self.subTest(role=role):
				self._assert_refused(PROTECTED, role, unique("renamed"), merge=False)
				self.assertTrue(frappe.db.exists("Role", role))

	def test_merge_into_a_protected_role_is_refused(self) -> None:
		source = self._temp_role("merge-src")
		for role in PROTECTED:
			with self.subTest(role=role):
				self._assert_refused([*PROTECTED, source], source, role, merge=True)
				self.assertTrue(frappe.db.exists("Role", source))
		# The client entry point and a case variant of the destination are refused the same way.
		before = self._snapshot([*PROTECTED, source])
		with self.assertRaises(frappe.PermissionError):
			client_rename_doc("Role", source, "agent", merge=True)
		with self.assertRaises(frappe.PermissionError):
			frappe.rename_doc("Role", source, "AGENT MANAGER", merge=True, force=True)
		self.assertEqual(self._snapshot([*PROTECTED, source]), before)

	def test_merge_from_a_protected_role_is_refused(self) -> None:
		target = self._temp_role("merge-dst")
		for role in PROTECTED:
			with self.subTest(role=role):
				self._assert_refused([*PROTECTED, target], role, target, merge=True)
				self.assertTrue(frappe.db.exists("Role", role))

	def test_a_protected_role_is_refused_by_any_spelling_of_its_name(self) -> None:
		before = self._snapshot(PROTECTED)
		for spelling in ("ai receptionist", "AI RECEPTIONIST", "agent"):
			with self.subTest(spelling=spelling), self.assertRaises(frappe.PermissionError):
				frappe.rename_doc("Role", spelling, unique("renamed"), force=True)
		self.assertEqual(self._snapshot(PROTECTED), before)

	def test_an_unrelated_role_still_renames(self) -> None:
		old, new = self._temp_role("rename-old"), unique("rename-new")
		self.temp_roles.append(new)
		frappe.rename_doc("Role", old, new, force=True)
		self.assertFalse(frappe.db.exists("Role", old))
		self.assertTrue(frappe.db.exists("Role", new))

	def test_two_unrelated_roles_still_merge(self) -> None:
		source, target = self._temp_role("merge-a"), self._temp_role("merge-b")
		frappe.rename_doc("Role", source, target, merge=True, force=True)
		self.assertFalse(frappe.db.exists("Role", source))
		self.assertTrue(frappe.db.exists("Role", target))
