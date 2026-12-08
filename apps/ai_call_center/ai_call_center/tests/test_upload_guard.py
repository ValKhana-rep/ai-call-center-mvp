"""Upload route guard (apps/ai_call_center/ai_call_center/upload_guard.py, docs/12 §1.11).

``frappe.handler.upload_file`` runs a form ``method`` through ``get_attr`` without the override map, so the guard is
the override of ``upload_file`` itself, on both dispatch names. Every route that reaches the upload handler is tested:
``/api/method``, ``/api/v1/method`` and ``/api/v2/method`` with the short and the dotted name, and ``POST /`` with a
body ``cmd`` (both names). Each guarded target is replaced by a whitelisted, inert stand-in (``frappe.whitelist``, so
Frappe's own whitelist check cannot be the reason for a refusal), which records that it ran. A refusal is asserted by
the guard's own message, not only by the 403.

Committing tests over Frappe's real WSGI application (tests/support.py); users created here are removed in
``tearDown`` and the CI residue check asserts nothing is left. Frappe tests run in CI only.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from types import ModuleType
from typing import Any
from unittest.mock import patch

import frappe
from frappe.desk.page.setup_wizard import setup_wizard
from telephony.twilio import api as telephony_twilio_api

from ai_call_center import boundary, hooks, setup_guard, upload_guard, upstream_guard
from ai_call_center.tests.support import error_type, http
from ai_call_center.tests.test_boundary import BoundaryTestCase
from ai_call_center.tests.test_nod_mcp_allowlist import NodMcpCase, call_method
from ai_call_center.tests.test_setup_wizard_guard import ACCEPT, returned

SETUP_WIZARD = setup_wizard.__name__
SETUP_NAMES = ("setup_complete", "initialize_system_settings_and_user", "load_messages", "load_user_details")
FETCH = "telephony.twilio.api.fetch_applications"
FETCH_WRAPPER = "ai_call_center.upstream_guard.fetch_applications"
UPLOAD_NAMES = ("upload_file", "frappe.handler.upload_file")
ALIAS_MODULE = "ai_call_center.tests.upload_guard_alias_probe"


def standin(native: str, calls: list[str]) -> Callable[[], dict[str, str]]:
	"""An inert, whitelisted zero-argument stand-in for ``native`` (``upload_file`` calls its target with no arguments).

	Its module and qualified name are those of ``native``, so a guard that matches by function identity sees the same
	name the upload route would. It records that it ran and returns a marker."""
	module, _, name = native.rpartition(".")

	def stand_in() -> dict[str, str]:
		calls.append(native)
		return {"stub": native}

	fn = frappe.whitelist(methods=["POST"])(stand_in)
	fn.__module__ = module
	fn.__name__ = fn.__qualname__ = name
	return fn


def upload_routes(method_value: Any) -> tuple[tuple[str, str, dict[str, Any]], ...]:
	"""Every route that reaches ``frappe.handler.upload_file`` with ``method`` set to ``method_value``."""
	data = {"method": method_value}
	routes: list[tuple[str, str, dict[str, Any]]] = []
	for name in UPLOAD_NAMES:
		routes.append(("POST", f"/api/method/{name}", {"data": data}))
		routes.append(("POST", f"/api/v1/method/{name}", {"data": data}))
		routes.append(("POST", f"/api/v2/method/{name}", {"data": data}))
		routes.append(("POST", "/", {"data": {"cmd": name, **data}}))
	return tuple(routes)


def guarded_natives() -> tuple[tuple[str, str], ...]:
	"""(native target, required role) for every guarded upload target the table names as a native dotted path."""
	setup = tuple((f"{SETUP_WIZARD}.{n}", "administrator") for n in SETUP_NAMES)
	return (*setup, (FETCH, "system_manager"))


class UploadGuardTest(BoundaryTestCase):
	def tearDown(self) -> None:
		sys.modules.pop(ALIAS_MODULE, None)
		super().tearDown()

	def assert_refused(self, label: Any, response: Any, calls: list[str]) -> None:
		self.assertEqual(response.status, 403, (label, response.body))
		self.assertEqual(error_type(response.body), "PermissionError", (label, response.body))
		self.assertIn(upload_guard.REFUSED, json.dumps(response.body), label)  # the guard's own refusal
		self.assertEqual(calls, [], label)  # the target never ran

	def test_both_dispatch_names_are_overridden_and_classified_native(self) -> None:
		for key in UPLOAD_NAMES:
			self.assertEqual(hooks.override_whitelisted_methods[key], upload_guard.OVERRIDE_TARGET, key)
			self.assertEqual(frappe.override_whitelisted_method(key), upload_guard.OVERRIDE_TARGET, key)
		self.assertEqual(set(upload_guard.OVERRIDE_KEYS), set(UPLOAD_NAMES))
		self.assertIn(upload_guard.upload_file, frappe.whitelisted)
		native = frappe.handler.upload_file
		self.assertEqual(
			frappe.allowed_http_methods_for_whitelisted_func[upload_guard.upload_file],
			frappe.allowed_http_methods_for_whitelisted_func[native],
		)
		self.assertEqual(upload_guard.upload_file in frappe.guest_methods, native in frappe.guest_methods)
		for key in UPLOAD_NAMES:
			self.assertIsNone(boundary.classify(f"/api/method/{key}", {}), key)
			self.assertIsNone(boundary.classify(f"/api/v1/method/{key}", {}), key)
			mcp = {"method": "tools/call", "params": {"name": "call_method", "arguments": {"method": key}}}
			self.assertIsNone(boundary.classify("/api/v2/mcp", mcp), key)

	def test_guard_table_matches_the_guarded_targets(self) -> None:
		expected = {*setup_guard.GUARDED, *setup_guard.GUARDED.values()}
		expected |= {*upstream_guard.GUARDED_UPSTREAM, *upstream_guard.GUARDED_UPSTREAM.values()}
		self.assertEqual(set(upload_guard.UPLOAD_FILE_GUARDS), expected)
		for name, kind in upload_guard.UPLOAD_FILE_GUARDS.items():
			self.assertEqual(
				kind, "system_manager" if "fetch_applications" in name else "administrator", name
			)

	def test_setup_and_telephony_targets_are_refused_on_every_route_for_unauthorized_callers(self) -> None:
		sales = self.residue.user("upgsales", ["Sales Manager"])
		system = self.residue.user("upgsys", ["System Manager"])
		website = self.residue.user("upgweb", [])
		for native, role in guarded_natives():
			callers = (system, sales, website) if role == "administrator" else (sales, website)
			for principal in callers:
				for method, path, kwargs in upload_routes(native):
					calls: list[str] = []
					stand_in = standin(native, calls)
					module = telephony_twilio_api if native == FETCH else setup_wizard
					attr = native.rpartition(".")[2]
					with patch.object(module, attr, stand_in):
						response = http(method, path, headers={**principal.auth, **ACCEPT}, **kwargs)
					self.assert_refused((principal.user, path, native), response, calls)

	def test_wrapper_names_of_the_guarded_targets_are_refused_for_unauthorized_callers(self) -> None:
		system = self.residue.user("upgwsys", ["System Manager"])
		website = self.residue.user("upgwweb", [])
		for wrapper in (*(f"ai_call_center.setup_guard.{n}" for n in SETUP_NAMES), FETCH_WRAPPER):
			role = "system_manager" if "fetch_applications" in wrapper else "administrator"
			callers = (website, system) if role == "administrator" else (website,)
			for principal in callers:
				for method, path, kwargs in upload_routes(wrapper):
					response = http(method, path, headers={**principal.auth, **ACCEPT}, **kwargs)
					# The wrapper refuses before its target runs; the target is unpatched here, so no stand-in can run.
					self.assert_refused((principal.user, path, wrapper), response, [])

	def test_administrator_and_system_manager_reach_their_targets_on_every_route(self) -> None:
		system = self.residue.user("upgok-sys", ["System Manager"])
		for native, role in guarded_natives():
			callers = [("administrator", self.admin_auth())]
			if role == "system_manager":
				callers.append(("system manager", system.auth))
			for label, headers in callers:
				for method, path, kwargs in upload_routes(native):
					calls: list[str] = []
					stand_in = standin(native, calls)
					module = telephony_twilio_api if native == FETCH else setup_wizard
					attr = native.rpartition(".")[2]
					with patch.object(module, attr, stand_in):
						response = http(method, path, headers={**headers, **ACCEPT}, **kwargs)
					who = (label, path, native)
					self.assertEqual(response.status, 200, (who, response.body))
					self.assertEqual(returned(path, response), {"stub": native}, who)
					self.assertEqual(calls, [native], who)

	def test_alias_resolving_to_a_guarded_function_is_refused(self) -> None:
		"""A raw name outside the table that resolves to a guarded function (a re-export) is refused by the function
		it resolves to; an alias of an unguarded function is not refused."""
		guarded_calls: list[str] = []
		guarded = standin(f"{SETUP_WIZARD}.setup_complete", guarded_calls)
		open_calls: list[str] = []
		unguarded = standin("ai_call_center.tests.upload_guard_probe.open_method", open_calls)
		probe = ModuleType(ALIAS_MODULE)
		probe.guarded_alias = guarded
		probe.open_alias = unguarded
		sys.modules[ALIAS_MODULE] = probe
		website = self.residue.user("upgalias", [])
		system = self.residue.user("upgalias-sys", ["System Manager"])
		for principal in (website, system):
			for method, path, kwargs in upload_routes(f"{ALIAS_MODULE}.guarded_alias"):
				calls: list[str] = []
				response = http(method, path, headers={**principal.auth, **ACCEPT}, **kwargs)
				self.assert_refused((principal.user, path, "alias"), response, calls)
		self.assertEqual(guarded_calls, [])
		# Administrator reaches the guarded alias: the same function, on the authorized path.
		response = http(
			"POST",
			"/api/method/upload_file",
			headers=self.admin_auth(),
			data={"method": f"{ALIAS_MODULE}.guarded_alias"},
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(guarded_calls, [f"{SETUP_WIZARD}.setup_complete"])
		# An alias of an unguarded function runs for an ordinary website user.
		response = http(
			"POST",
			"/api/method/upload_file",
			headers={**website.auth, **ACCEPT},
			data={"method": f"{ALIAS_MODULE}.open_alias"},
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(
			returned("/api/method/upload_file", response),
			{"stub": "ai_call_center.tests.upload_guard_probe.open_method"},
		)
		self.assertEqual(open_calls, ["ai_call_center.tests.upload_guard_probe.open_method"])

	def test_the_upload_route_named_as_its_own_method_is_refused_for_every_caller(self) -> None:
		"""Upload with ``method`` naming the upload route itself would call it again (recursion): refused."""
		selfref = self.residue.user("upgself", []).auth
		for name in ("upload_file", "frappe.handler.upload_file", upload_guard.OVERRIDE_TARGET):
			for principal_headers in (self.admin_auth(), selfref):
				response = http(
					"POST",
					"/api/method/upload_file",
					headers={**principal_headers, **ACCEPT},
					data={"method": name},
				)
				self.assertEqual(response.status, 403, (name, response.body))
				self.assertIn(upload_guard.REFUSED, json.dumps(response.body), name)

	def test_padded_and_non_matching_names_are_normalised_before_the_check(self) -> None:
		website = self.residue.user("upgpad", [])
		calls: list[str] = []
		target = f"  {SETUP_WIZARD}.setup_complete \t"
		with patch.object(setup_wizard, "setup_complete", standin(f"{SETUP_WIZARD}.setup_complete", calls)):
			response = http(
				"POST", "/api/method/upload_file", headers={**website.auth, **ACCEPT}, data={"method": target}
			)
		self.assert_refused((website.user, "padded"), response, calls)

	def test_unguarded_and_absent_methods_are_not_refused_by_the_guard(self) -> None:
		website = self.residue.user("upgfree", [])
		# An unguarded whitelisted method runs through the native handler for a website user (ping answers "pong").
		response = http(
			"POST",
			"/api/method/upload_file",
			headers={**website.auth, **ACCEPT},
			data={"method": "frappe.ping"},
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(returned("/api/method/upload_file", response), "pong")
		# No ``method``: the guard does not apply; the native handler decides (it never names a guarded target).
		response = http("POST", "/api/method/upload_file", headers={**website.auth, **ACCEPT}, data={})
		self.assertNotIn(upload_guard.REFUSED, json.dumps(response.body))

	def test_guest_cannot_reach_a_guarded_target_through_the_upload_route(self) -> None:
		calls: list[str] = []
		with patch.object(
			setup_wizard, "load_user_details", standin(f"{SETUP_WIZARD}.load_user_details", calls)
		):
			response = http(
				"POST", "/api/method/upload_file", data={"method": f"{SETUP_WIZARD}.load_user_details"}
			)
		self.assertIn(response.status, (401, 403), response.body)
		self.assertEqual(calls, [])


class UploadGuardMcpTest(NodMcpCase):
	"""``call_method`` over Frappe's MCP endpoint (``/api/v2/mcp``): ``v2.handle_rpc_call`` applies the same override."""

	def test_mcp_call_method_on_the_upload_route_is_guarded_for_both_names(self) -> None:
		system = self.residue.user("upgmcp-sys", ["System Manager"])
		calls: list[str] = []
		stand_in = standin(f"{SETUP_WIZARD}.setup_complete", calls)
		with patch.object(setup_wizard, "setup_complete", stand_in):
			for name in UPLOAD_NAMES:
				body = call_method(name, {"method": f"{SETUP_WIZARD}.setup_complete"})
				response, _ = self.mcp(self.bearer(system), body)
				self.assertEqual(response.status, 200, response.body)
				self.assertTrue(response.body["result"]["isError"], (name, response.body))
		self.assertEqual(calls, [], "the setup writer ran through the MCP upload route")

	def test_mcp_call_method_authorized_for_fetch_applications_reaches_the_target(self) -> None:
		system = self.residue.user("upgmcp-ok", ["System Manager"])
		calls: list[str] = []
		with patch.object(telephony_twilio_api, "fetch_applications", standin(FETCH, calls)):
			body = call_method("frappe.handler.upload_file", {"method": FETCH})
			response, _ = self.mcp(self.bearer(system), body)
		self.assertEqual(response.status, 200, response.body)
		self.assertFalse(response.body["result"].get("isError"), response.body)
		self.assertEqual(calls, [FETCH])

	def test_mcp_call_method_refuses_a_non_string_method(self) -> None:
		system = self.residue.user("upgmcp-nonstr", ["System Manager"])
		body = call_method("frappe.handler.upload_file", {"method": ["x"]})
		response, _ = self.mcp(self.bearer(system), body)
		self.assertEqual(response.status, 200, response.body)
		self.assertTrue(response.body["result"]["isError"], response.body)
