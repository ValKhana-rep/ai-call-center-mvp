"""Desk launchers and Join call wiring (Gate B technical prep). Synthetic data only.

The pure URL rules are covered by the root suite (tests/test_desk_launchers.py); these tests prove the
Frappe side: the boot hook carries only validated launch URLs, Guests get nothing, and the Desk script
and the boot hook are registered on the app.
"""

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from ai_call_center import desk_boot

NOD_URL = "https://nod.example.test/launch"
STAFF_JOIN = "https://ai.example.test/staff/join"
SCRIPT = "/assets/ai_call_center/js/acc_desk.js"


class TestDeskLaunchers(FrappeTestCase):
	def setUp(self) -> None:
		frappe.set_user("Administrator")
		self.addCleanup(frappe.set_user, "Administrator")

	def test_boot_carries_only_validated_launch_urls(self) -> None:
		conf = {
			"acc_nod_launch_url": NOD_URL,
			# A credential-bearing join URL is refused: the staff join button stays hidden.
			"acc_staff_join_url": "https://ai.example.test/staff/join?handoff_token=abc",
		}
		with patch.dict(frappe.conf, conf):
			bootinfo: dict = {}
			desk_boot.extend_bootinfo(bootinfo)
		self.assertEqual(bootinfo["acc_launchers"], {"nod": NOD_URL, "staff_join": None})

	def test_guests_get_no_launch_targets(self) -> None:
		frappe.set_user("Guest")
		with patch.dict(frappe.conf, {"acc_nod_launch_url": NOD_URL, "acc_staff_join_url": STAFF_JOIN}):
			bootinfo: dict = {}
			desk_boot.extend_bootinfo(bootinfo)
		self.assertNotIn("acc_launchers", bootinfo)

	def test_the_desk_script_and_boot_hook_are_registered_on_the_app(self) -> None:
		self.assertIn(SCRIPT, frappe.get_hooks("app_include_js", app_name="ai_call_center"))
		self.assertIn(
			"ai_call_center.desk_boot.extend_bootinfo",
			frappe.get_hooks("extend_bootinfo", app_name="ai_call_center"),
		)
