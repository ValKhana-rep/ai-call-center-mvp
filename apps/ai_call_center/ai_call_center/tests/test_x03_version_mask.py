"""X-03: ``User.api_key`` never reaches ``tabVersion`` in plain text (version_guard.py).

The pure cases run without the database. The User cases save real Users (no HTTP and no commit):
FrappeTestCase rolls the transaction back at class teardown, so nothing is left behind.
"""

import json
import unittest
from types import SimpleNamespace

import frappe
from frappe.tests.utils import FrappeTestCase

from ai_call_center import hooks, version_guard
from ai_call_center.version_guard import (
	REDACTED,
	UNPARSEABLE,
	mask_user_version,
	mask_version_data,
)

PLAIN_OLD = "x03-old-plaintext-key"
PLAIN_NEW = "x03-new-plaintext-key"


class VersionMaskPureTests(unittest.TestCase):
	def test_changed_api_key_values_are_masked(self) -> None:
		data = json.dumps(
			{
				"changed": [
					["api_key", None, PLAIN_NEW],
					["api_key", PLAIN_OLD, PLAIN_NEW],
					["email", "a@example.test", "b@example.test"],
				]
			}
		)
		out = mask_version_data(data)
		assert out is not None
		self.assertNotIn(PLAIN_OLD, out)
		self.assertNotIn(PLAIN_NEW, out)
		parsed = json.loads(out)
		self.assertEqual(parsed["changed"][0], ["api_key", None, REDACTED])
		self.assertEqual(parsed["changed"][1], ["api_key", REDACTED, REDACTED])
		self.assertEqual(parsed["changed"][2], ["email", "a@example.test", "b@example.test"])

	def test_row_changed_and_added_shapes_are_masked(self) -> None:
		data = json.dumps(
			{
				"row_changed": [["roles", 0, "row-1", [["api_key", PLAIN_OLD, PLAIN_NEW]]]],
				"added": [["sessions", {"api_key": PLAIN_NEW, "name": "row-2"}]],
			}
		)
		out = mask_version_data(data)
		assert out is not None
		self.assertNotIn(PLAIN_OLD, out)
		self.assertNotIn(PLAIN_NEW, out)
		parsed = json.loads(out)
		self.assertEqual(parsed["row_changed"][0][3], [["api_key", REDACTED, REDACTED]])
		self.assertEqual(parsed["added"][0][1], {"api_key": REDACTED, "name": "row-2"})

	def test_other_fields_and_empty_values_are_kept(self) -> None:
		clean = json.dumps({"changed": [["enabled", 0, 1], ["api_key", "", ""]]}, separators=(",", ":"))
		self.assertIs(mask_version_data(clean), clean)  # nothing to mask: the object is returned as is
		self.assertIsNone(mask_version_data(None))
		self.assertEqual(mask_version_data(""), "")

	def test_unparseable_data_with_api_key_fails_closed_without_raising(self) -> None:
		broken = "{not json, api_key=" + PLAIN_NEW
		out = mask_version_data(broken)
		self.assertEqual(out, UNPARSEABLE)
		assert out is not None
		self.assertNotIn(PLAIN_NEW, out)
		unrelated = "{not json, enabled=1"  # no api_key text: nothing to protect, left as it is
		self.assertIs(mask_version_data(unrelated), unrelated)

	def test_hook_masks_only_user_versions(self) -> None:
		payload = json.dumps({"changed": [["api_key", None, PLAIN_NEW]]}, separators=(",", ":"))
		other = SimpleNamespace(doctype="Version", ref_doctype="ToDo", data=payload)
		self.assertIsNone(mask_user_version(other, "before_insert"))
		self.assertEqual(other.data, payload)
		user = SimpleNamespace(doctype="Version", ref_doctype="User", data=payload)
		self.assertIsNone(mask_user_version(user, "before_insert"))
		self.assertNotIn(PLAIN_NEW, user.data)
		self.assertIn(REDACTED, user.data)

	def test_hook_is_wired_to_version_before_insert(self) -> None:
		self.assertEqual(
			hooks.doc_events["Version"]["before_insert"],
			"ai_call_center.version_guard.mask_user_version",
		)
		self.assertIs(version_guard.mask_user_version, mask_user_version)


class VersionMaskDatabaseTests(FrappeTestCase):
	def test_user_api_key_rotations_leave_no_plaintext_in_versions(self) -> None:
		email = f"x03-{frappe.generate_hash(length=10)}@example.test"
		user = frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": "X03", "send_welcome_email": 0}
		).insert(ignore_permissions=True)
		key_one = frappe.generate_hash(length=40)
		key_two = frappe.generate_hash(length=40)

		user.api_key = key_one
		user.save(ignore_permissions=True, ignore_version=False)  # tests skip Versions by default
		user.reload()
		user.api_key = key_two
		user.save(ignore_permissions=True, ignore_version=False)  # tests skip Versions by default
		self.assertEqual(frappe.db.get_value("User", user.name, "api_key"), key_two)

		rows = frappe.get_all(
			"Version", filters={"ref_doctype": "User", "docname": user.name}, pluck="data"
		)
		self.assertGreaterEqual(len(rows), 2)
		for data in rows:
			self.assertNotIn(key_one, data)
			self.assertNotIn(key_two, data)
		self.assertTrue(any(REDACTED in data for data in rows))

	def test_unparseable_user_version_data_is_replaced_before_insert(self) -> None:
		# A direct Version insert runs before_insert (only automatic Versions are skipped in tests).
		version = frappe.get_doc(
			{
				"doctype": "Version",
				"ref_doctype": "User",
				"docname": f"x03-{frappe.generate_hash(length=10)}",
				"data": "{not json, api_key=" + PLAIN_NEW,
			}
		).insert(ignore_permissions=True)
		stored = frappe.db.get_value("Version", version.name, "data")
		self.assertEqual(stored, UNPARSEABLE)
		self.assertNotIn(PLAIN_NEW, stored)

	def test_non_user_version_is_stored_unchanged(self) -> None:
		payload = json.dumps({"changed": [["api_key", PLAIN_OLD, PLAIN_NEW]]}, separators=(",", ":"))
		version = frappe.get_doc(
			{
				"doctype": "Version",
				"ref_doctype": "ToDo",
				"docname": f"x03-{frappe.generate_hash(length=10)}",
				"data": payload,
			}
		).insert(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("Version", version.name, "data"), payload)
