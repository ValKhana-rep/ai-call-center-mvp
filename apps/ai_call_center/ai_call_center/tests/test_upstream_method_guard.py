"""Upstream method guards (apps/ai_call_center/ai_call_center/upstream_guard.py, docs/12 §1.11).

Telephony's ``telephony.twilio.api.fetch_applications`` (``override_whitelisted_methods``) and CRM's ``FCRM Settings``
controller methods ``restore_defaults`` / ``restore_demo_data`` (``override_doctype_class``: Frappe dispatches them
through ``run_doc_method``, not by dotted name) are refused for every session user except System Manager and
Administrator, and run the native function otherwise. The native functions are replaced by spies, so no test
contacts Twilio or resets CRM settings. The upload route (``frappe.handler.upload_file`` with a ``method`` form value)
is refused for the same callers before any spy could run.

Committing tests over Frappe's real WSGI application (tests/support.py); users created here are removed in
``tearDown`` and the CI residue check asserts nothing is left.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import frappe
from crm.fcrm.doctype.fcrm_settings import fcrm_settings as crm_fcrm_settings
from telephony.twilio import api as telephony_twilio_api

from ai_call_center import boundary, hooks, upstream_guard
from ai_call_center.tests.support import error_type, http
from ai_call_center.tests.test_boundary import BoundaryTestCase
from ai_call_center.tests.test_setup_wizard_guard import ACCEPT, returned, routes, upload_routes

FETCH = "telephony.twilio.api.fetch_applications"
FETCH_WRAPPER = "ai_call_center.upstream_guard.fetch_applications"
FCRM = "FCRM Settings"


class Spy:
	"""Stands in for a native upstream method with arguments: records its arguments, returns a marker."""

	def __init__(self, name: str) -> None:
		self.name = name
		self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

	def __call__(self, *args: Any, **kwargs: Any) -> dict[str, str]:
		self.calls.append((args, kwargs))
		return {"stub": self.name}


def zero_arg_spy() -> tuple[Callable[[], dict[str, str]], list[tuple[tuple[Any, ...], dict[str, Any]]]]:
	"""A stand-in with ``fetch_applications``' real zero-argument signature, so ``frappe.call`` filters the keyword
	arguments it is given (a ``**kwargs`` spy would also receive the ``cmd`` key of the v1 and ``POST /`` routes)."""
	calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

	def fetch_applications() -> dict[str, str]:
		calls.append(((), {}))
		return {"stub": "fetch_applications"}

	return fetch_applications, calls


class UpstreamMethodGuardTest(BoundaryTestCase):
	def test_hooks_and_controller_name_exactly_the_upstream_guards(self) -> None:
		self.assertEqual(hooks.override_whitelisted_methods[FETCH], FETCH_WRAPPER)
		self.assertEqual(upstream_guard.GUARDED_UPSTREAM, {FETCH: FETCH_WRAPPER})
		self.assertEqual(
			hooks.override_doctype_class[FCRM], "ai_call_center.upstream_guard.GuardedFCRMSettings"
		)
		self.assertEqual(
			upstream_guard.DOCTYPE_CONTROLLERS, {FCRM: "ai_call_center.upstream_guard.GuardedFCRMSettings"}
		)
		# Both controller methods are whitelisted on the subclass (Frappe refuses a method that is not), and the
		# document Frappe loads for FCRM Settings is that subclass, so run_doc_method reaches the guard.
		for name in ("restore_defaults", "restore_demo_data"):
			self.assertIn(getattr(upstream_guard.GuardedFCRMSettings, name), frappe.whitelisted, name)
		self.assertIsInstance(frappe.get_doc(FCRM), upstream_guard.GuardedFCRMSettings)
		# The Telephony path is a native dotted name on its own module, so classify must not answer it as an AI
		# endpoint (its override target is in upstream_guard, a NATIVE_WRAPPER_PREFIXES entry).
		self.assertIsNone(boundary.classify(f"/api/method/{FETCH}", {}))

	def test_non_system_manager_is_refused_on_every_transport_and_nothing_runs(self) -> None:
		sales = self.residue.user("upsales", ["Sales Manager"])
		website = self.residue.user("upweb", [])
		for principal in (sales, website):
			for method, path, kwargs in routes(FETCH, {}):
				fetch, calls = zero_arg_spy()
				with patch.object(telephony_twilio_api, "fetch_applications", fetch):
					response = http(method, path, headers={**principal.auth, **ACCEPT}, **kwargs)
				label = (principal.user, method, path)
				self.assertEqual(response.status, 403, (label, response.body))
				self.assertEqual(error_type(response.body), "PermissionError", (label, response.body))
				self.assertEqual(calls, [], label)

	def test_upload_file_route_refuses_fetch_applications_for_non_system_manager(self) -> None:
		"""``frappe.handler.upload_file`` resolves its ``method`` form value with ``get_attr`` (no override map) and
		calls it with no arguments, so the wrapper and the native function both need the boundary's upload refusal:
		a Sales Manager and a website user get 403 on every upload route, and the stub never runs."""
		sales = self.residue.user("upupl", ["Sales Manager"])
		website = self.residue.user("upupw", [])
		for principal in (sales, website):
			for target in (FETCH, FETCH_WRAPPER):
				for method, path, kwargs in upload_routes(target):
					fetch, calls = zero_arg_spy()
					with patch.object(telephony_twilio_api, "fetch_applications", fetch):
						response = http(method, path, headers={**principal.auth, **ACCEPT}, **kwargs)
					label = (principal.user, path, target)
					self.assertEqual(response.status, 403, (label, response.body))
					self.assertEqual(error_type(response.body), "PermissionError", (label, response.body))
					self.assertEqual(calls, [], label)

	def test_fcrm_settings_methods_refuse_non_system_manager_and_run_nothing(self) -> None:
		sales = self.residue.user("upfcrm", ["Sales Manager"])
		after_install, demo = Spy("after_install"), Spy("create_demo_data")
		with patch.object(crm_fcrm_settings, "after_install", after_install):
			with patch.object(crm_fcrm_settings, "create_demo_data", demo):
				frappe.set_user(sales.user)
				try:
					doc = frappe.get_doc(FCRM)
					with self.assertRaises(frappe.PermissionError):
						doc.restore_defaults(force=True)
					with self.assertRaises(frappe.PermissionError):
						doc.restore_demo_data()
				finally:
					frappe.set_user("Administrator")
				# The same refusal over HTTP, through Frappe's run_doc_method dispatch, on both methods.
				for method_name in ("restore_defaults", "restore_demo_data"):
					response = http(
						"POST",
						"/api/method/run_doc_method",
						headers={**sales.auth, **ACCEPT},
						data={"dt": FCRM, "dn": FCRM, "method": method_name},
					)
					label = (sales.user, method_name)
					self.assertEqual(response.status, 403, (label, response.body))
					self.assertEqual(error_type(response.body), "PermissionError", (label, response.body))
		self.assertEqual(after_install.calls, [], "restore_defaults ran for a non-System Manager")
		self.assertEqual(demo.calls, [], "restore_demo_data ran for a non-System Manager")

	def test_system_manager_and_administrator_reach_the_targets_with_forwarded_args(self) -> None:
		system = self.residue.user("upsys", ["System Manager"])
		for label, headers in (("system manager", {**system.auth}), ("administrator", self.admin_auth())):
			# fetch_applications takes no arguments: the wrapper forwards none and returns the target's value.
			for method, path, kwargs in routes(FETCH, {}):
				fetch, calls = zero_arg_spy()
				with patch.object(telephony_twilio_api, "fetch_applications", fetch):
					response = http(method, path, headers={**headers, **ACCEPT}, **kwargs)
				who = (label, method, path)
				self.assertEqual(response.status, 200, (who, response.body))
				self.assertEqual(returned(path, response), {"stub": "fetch_applications"}, who)
				self.assertEqual(calls, [((), {})], who)

			# restore_defaults(force=True) forwards force to CRM's after_install; restore_demo_data takes none.
			after_install, demo = Spy("after_install"), Spy("create_demo_data")
			with patch.object(crm_fcrm_settings, "after_install", after_install):
				with patch.object(crm_fcrm_settings, "create_demo_data", demo):
					response = http(
						"POST",
						"/api/method/run_doc_method",
						headers={**headers, **ACCEPT},
						data={
							"dt": FCRM,
							"dn": FCRM,
							"method": "restore_defaults",
							"args": json.dumps({"force": True}),
						},
					)
					self.assertEqual(response.status, 200, (label, response.body))
					self.assertEqual(after_install.calls, [((True,), {})], label)
					response = http(
						"POST",
						"/api/method/run_doc_method",
						headers={**headers, **ACCEPT},
						data={"dt": FCRM, "dn": FCRM, "method": "restore_demo_data"},
					)
					self.assertEqual(response.status, 200, (label, response.body))
					self.assertEqual(demo.calls, [((), {})], label)
