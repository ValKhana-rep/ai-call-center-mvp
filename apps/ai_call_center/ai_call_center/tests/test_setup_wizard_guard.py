"""Setup wizard guard (apps/ai_call_center/ai_call_center/setup_guard.py, docs/12 §1.11).

Frappe's setup wizard methods are whitelisted without a role check while setup is incomplete. The guard refuses
every session user except Administrator on every transport (``/api/method``, ``/api/v2/method``, ``POST /`` with a
body ``cmd``) and delegates to the native function for Administrator. The native functions are replaced by spies
(``patch.object`` on the setup wizard module, which the wrapper resolves at call time), so no test runs the real
setup or creates a real user through the wizard.

Committing tests over Frappe's real WSGI application (tests/support.py); users created here are removed in
``tearDown`` and the CI residue check asserts nothing is left.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import frappe
from frappe.desk.page.setup_wizard import setup_wizard

from ai_call_center import hooks, setup_guard
from ai_call_center.tests.support import error_type, http, unique
from ai_call_center.tests.test_boundary import BoundaryTestCase


class Spy:
	"""Stands in for a native setup wizard method: records its keyword arguments, returns a marker."""

	def __init__(self, name: str) -> None:
		self.name = name
		self.calls: list[dict[str, Any]] = []

	def __call__(self, **kwargs: Any) -> dict[str, str]:
		self.calls.append(kwargs)
		return {"stub": self.name}


def payloads(email: str) -> dict[str, dict[str, Any]]:
	"""One representative request per guarded method (form values, as a browser or script sends them)."""
	return {
		"setup_complete": {
			"args": json.dumps(
				{"email": email, "full_name": "Setup Guard", "password": "x" * 12, "language": "en"}
			)
		},
		"initialize_system_settings_and_user": {
			"system_settings_data": json.dumps(
				{"language": "en", "country": "Nowhere", "currency": "USD", "time_zone": "UTC"}
			),
			"user_data": json.dumps({"email": email, "full_name": "Setup Guard", "password": "x" * 12}),
		},
		"load_messages": {"language": "en"},
		"load_user_details": {},
	}


def routes(native: str, payload: dict[str, Any]) -> tuple[tuple[str, str, dict[str, Any]], ...]:
	"""Every transport a request can reach a whitelisted method by."""
	return (
		("POST", f"/api/method/{native}", {"data": payload}),
		("POST", f"/api/v2/method/{native}", {"data": payload}),
		("POST", "/", {"data": {"cmd": native, **payload}}),
	)


class SetupWizardGuardTest(BoundaryTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.email = f"{unique('wiz')}@example.test"
		self.payloads = payloads(self.email)
		self.native = {
			name: f"{setup_wizard.__name__}.{name}"
			for name in self.payloads  # module path, method
		}

	def state(self) -> tuple[int, int, int]:
		"""Users, ``__Auth`` rows and the wizard's own flag: anything a refused call could have changed."""
		frappe.db.rollback()  # fresh snapshot: read what the request connections committed
		users = frappe.db.count("User")
		auth = frappe.db.sql("SELECT COUNT(*) FROM `__Auth`")[0][0]
		setup = frappe.db.get_single_value("System Settings", "setup_complete")
		return users, auth, int(setup or 0)

	def test_hook_names_exactly_the_guarded_setup_wizard_methods(self) -> None:
		for name in self.payloads:
			native = f"frappe.desk.page.setup_wizard.setup_wizard.{name}"
			self.assertEqual(hooks.override_whitelisted_methods[native], f"ai_call_center.setup_guard.{name}")
		self.assertEqual(
			{k for k in hooks.override_whitelisted_methods if "setup_wizard" in k},
			set(setup_guard.GUARDED),
		)
		self.assertEqual(
			set(setup_guard.GUARDED.values()),
			{f"ai_call_center.setup_guard.{name}" for name in self.payloads},
		)
		# Pure read of enabled languages: deliberately not guarded.
		self.assertNotIn(
			"frappe.desk.page.setup_wizard.setup_wizard.load_languages", hooks.override_whitelisted_methods
		)

	def test_non_administrator_is_refused_on_every_transport_and_nothing_changes(self) -> None:
		system = self.residue.user("wizsys", ["System Manager"])
		website = self.residue.user("wizweb", [])
		self.assertEqual(frappe.db.get_value("User", system.user, "user_type"), "System User")
		self.assertEqual(frappe.db.get_value("User", website.user, "user_type"), "Website User")

		for name in self.payloads:
			for principal in (system, website):
				for method, path, kwargs in routes(self.native[name], self.payloads[name]):
					spy = Spy(name)
					before = self.state()
					with patch.object(setup_wizard, name, spy):
						response = http(method, path, headers=principal.auth, **kwargs)
					label = (principal.user, method, path, name)
					self.assertEqual(response.status, 403, (label, response.body))
					self.assertEqual(error_type(response.body), "PermissionError", (label, response.body))
					self.assertEqual(spy.calls, [], label)  # the native function never ran
					self.assertEqual(self.state(), before, label)
					self.assertFalse(frappe.db.exists("User", self.email), label)

	def test_guest_is_refused_before_the_native_function(self) -> None:
		spy = Spy("load_user_details")
		with patch.object(setup_wizard, "load_user_details", spy):
			response = http("POST", "/api/method/" + self.native["load_user_details"], data={})
		self.assertIn(response.status, (401, 403), response.body)
		self.assertEqual(spy.calls, [])

	def test_administrator_reaches_the_native_function_on_every_transport(self) -> None:
		admin = self.admin_auth()
		for name in self.payloads:
			for method, path, kwargs in routes(self.native[name], self.payloads[name]):
				spy = Spy(name)
				with patch.object(setup_wizard, name, spy):
					response = http(method, path, headers=admin, **kwargs)
				label = (method, path, name)
				self.assertEqual(response.status, 200, (label, response.body))
				self.assertEqual(response.message, {"stub": name}, label)
				self.assertEqual(len(spy.calls), 1, label)
				self.assertTrue(set(self.payloads[name]) <= set(spy.calls[0]), label)

	def test_in_process_call_by_a_non_administrator_is_refused(self) -> None:
		"""Server code and tests that call the guard by its own dotted name get the same refusal."""
		principal = self.residue.user("wizproc", ["System Manager"])
		spy = Spy("setup_complete")
		frappe.set_user(principal.user)
		try:
			with patch.object(setup_wizard, "setup_complete", spy):
				with self.assertRaises(frappe.PermissionError):
					frappe.call("ai_call_center.setup_guard.setup_complete", args="{}")
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(spy.calls, [])

		with patch.object(setup_wizard, "setup_complete", spy):
			self.assertEqual(
				frappe.call("ai_call_center.setup_guard.setup_complete", args="{}"),
				{"stub": "setup_complete"},
			)
		self.assertEqual(len(spy.calls), 1)
