"""Upstream method guards (apps/ai_call_center/ai_call_center/upstream_guard.py, docs/12 §1.11).

Telephony's ``telephony.twilio.api.fetch_applications`` (``override_whitelisted_methods``) and CRM's ``FCRM Settings``
controller methods ``restore_defaults`` / ``restore_demo_data`` (``override_doctype_class``: Frappe dispatches them
through ``run_doc_method``, not by dotted name) are refused for every session user except System Manager and
Administrator, and run the native function otherwise. The native functions are replaced by spies, so no test
contacts Twilio or resets CRM settings. The upload route (``frappe.handler.upload_file`` with a ``method`` form value)
is refused for the same callers before any spy could run; test_upload_guard.py covers those routes.

Committing tests over Frappe's real WSGI application (tests/support.py); users created here are removed in
``tearDown`` and the CI residue check asserts nothing is left.
"""

from __future__ import annotations

import importlib
import inspect
import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import frappe
from crm.fcrm.doctype.fcrm_settings import fcrm_settings as crm_fcrm_settings
from telephony.twilio import api as telephony_twilio_api

from ai_call_center import boundary, hooks, upload_guard, upstream_guard
from ai_call_center.tests.support import error_type, http
from ai_call_center.tests.test_boundary import BoundaryTestCase
from ai_call_center.tests.test_setup_wizard_guard import ACCEPT, returned, routes

FETCH = "telephony.twilio.api.fetch_applications"
FETCH_WRAPPER = "ai_call_center.upstream_guard.fetch_applications"
FCRM = "FCRM Settings"
ERPNEXT = "ERPNext CRM Settings"
USER_INVITATION_SEND_MAIL = (
	"frappe.core.doctype.user_invitation.user_invitation.UserInvitation.send_invitation_mail"
)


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
			upstream_guard.DOCTYPE_CONTROLLERS,
			{
				FCRM: "ai_call_center.upstream_guard.GuardedFCRMSettings",
				ERPNEXT: "ai_call_center.upstream_guard.GuardedERPNextCRMSettings",
			},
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


@contextmanager
def as_user(user: str) -> Iterator[None]:
	"""Run a block as ``user`` (the test case restores Administrator afterwards, as the other tests here do)."""
	frappe.set_user(user)
	try:
		yield
	finally:
		frappe.set_user("Administrator")


def native_function(dotted: str) -> Callable[..., Any]:
	module, name = dotted.rsplit(".", 1)
	return getattr(importlib.import_module(module), name)


# Stand-in cases (X-11b): the guard's check and the real call arguments, with the roles that must be refused and
# the role that must be allowed. Each check is the one the registered wrapper runs.
STAND_INS = (
	# label, check, keyword arguments, refused roles, allowed roles
	("prefill_quotation_items", upstream_guard.check_prefill_quotation_items, {}, [], ["System Manager"]),
	("get_call_log", upstream_guard.check_get_call_log, {}, [], ["System Manager"]),
	(
		"get_contact_by_phone_number",
		upstream_guard.check_get_contact_by_phone_number,
		{},
		[],
		["System Manager"],
	),
	("create_call_log", upstream_guard.check_create_call_log, {}, [], ["System Manager"]),
	(
		"crm.create_email_account",
		upstream_guard.check_create_email_account,
		{},
		["Agent Manager", "Sales Manager"],
		["System Manager"],
	),
	(
		"helpdesk.create_email_account",
		upstream_guard.check_create_email_account,
		{},
		["Agent Manager"],
		["System Manager"],
	),
)


class UpstreamX11bGuardTest(BoundaryTestCase):
	"""X-11b (docs/12 §1.11): the guards for CRM, ERPNext, Helpdesk and Telephony methods that take required
	arguments, the ERPNext CRM Settings controller, and the User Invitation before_insert guard. Spies stand in for the
	natives where a native's result would need a live integration; the HTTP cases use the real natives, which must not
	run for a refused caller (checked by the absence of the record they would write)."""

	def test_hooks_wire_each_x11b_guard_and_its_controller(self) -> None:
		for native, guard in upstream_guard.GUARDED_UPSTREAM_CALLS.items():
			self.assertEqual(hooks.override_whitelisted_methods[native], guard, native)
			self.assertEqual(str(frappe.override_whitelisted_method(native)), guard, native)
		self.assertEqual(
			hooks.override_doctype_class[ERPNEXT],
			upstream_guard.DOCTYPE_CONTROLLERS[ERPNEXT],
		)
		for name in ("reset_erpnext_form_script", "get_external_companies", "run_product_sync"):
			self.assertIn(getattr(upstream_guard.GuardedERPNextCRMSettings, name), frappe.whitelisted, name)
		self.assertIsInstance(frappe.get_doc(ERPNEXT), upstream_guard.GuardedERPNextCRMSettings)
		self.assertEqual(
			hooks.doc_events["User Invitation"], {"before_insert": upstream_guard.USER_INVITATION_GUARD}
		)
		# Not zero-argument, so none of them is in the upload route's table (upload_guard.UPLOAD_FILE_GUARDS).
		for native in upstream_guard.GUARDED_UPSTREAM_CALLS:
			self.assertNotIn(native, upload_guard.UPLOAD_FILE_GUARDS, native)

	def test_each_guarded_target_requires_an_argument_so_the_upload_route_cannot_run_it(self) -> None:
		for native in upstream_guard.GUARDED_UPSTREAM_CALLS:
			required = [
				p.name
				for p in inspect.signature(native_function(native)).parameters.values()
				if p.default is inspect.Parameter.empty
				and p.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
			]
			self.assertTrue(required, native)

	def test_stand_in_guards_refuse_unauthorised_roles_before_the_target_and_forward_for_allowed(
		self,
	) -> None:
		for label, check, kwargs, refused, allowed in STAND_INS:
			spy = Spy(label)
			wrapper = upstream_guard.guarded_call(spy, check)
			for role in refused:
				user = self.residue.user(f"x11b{uuid.uuid4().hex[:6]}", [role])
				with as_user(user.user):
					with self.assertRaises(frappe.PermissionError, msg=(label, role)):
						wrapper(**kwargs)
			self.assertEqual(spy.calls, [], f"{label}: target ran for a refused role")
			for role in allowed:
				user = self.residue.user(f"x11b{uuid.uuid4().hex[:6]}", [role])
				with as_user(user.user):
					self.assertEqual(wrapper(**kwargs), {"stub": label}, (label, role))
			self.assertEqual(spy.calls, [((), kwargs)] * len(allowed), label)

	def test_http_refusals_run_no_native_and_system_manager_reaches_the_targets(self) -> None:
		nobody = self.residue.user("x11bnone", [])
		agent_manager = self.residue.user("x11bam", ["Agent Manager"])
		sales = self.residue.user("x11bsales", ["Sales User"])
		system = self.residue.user("x11bsys", ["System Manager"])
		call_id = f"X11B-REFUSED-{uuid.uuid4().hex[:8]}"
		email = f"x11b-{uuid.uuid4().hex[:8]}@example.test"
		refused_cases = [
			(
				nobody,
				"telephony.api.get_contact_by_phone_number",
				{"phone_number": "5550100"},
			),
			(
				nobody,
				"telephony.api.get_call_log",
				{"name": call_id},
			),
			(
				nobody,
				"telephony.api.create_call_log",
				{
					"id": call_id,
					"telephony_medium": "Twilio",
					"from_number": "5550100",
					"to_number": "5550199",
					"duration": "0",
					"status": "Completed",
					"call_type": "Incoming",
					"caller": "",
					"receiver": "",
					"links": "[]",
				},
			),
			(
				nobody,
				"crm.fcrm.doctype.erpnext_crm_settings.erpnext_crm_settings.prefill_quotation_items",
				{"crm_deal": "X11B-NO-SUCH-DEAL"},
			),
			(
				agent_manager,
				"crm.api.settings.create_email_account",
				{"data": json.dumps({"email_id": email, "service": "Custom"})},
			),
			(
				agent_manager,
				"helpdesk.api.settings.email.create_email_account",
				{"data": json.dumps({"email_id": email, "service": "Custom"})},
			),
		]
		for principal, native, payload in refused_cases:
			for method, path, kwargs in routes(native, payload):
				response = http(method, path, headers={**principal.auth, **ACCEPT}, **kwargs)
				label = (principal.user, native, path)
				self.assertEqual(response.status, 403, (label, response.body))
				self.assertEqual(error_type(response.body), "PermissionError", (label, response.body))
		self.assertFalse(frappe.db.exists("TP Call Log", call_id), "create_call_log ran for a refused caller")
		self.assertFalse(
			frappe.db.exists("Email Account", email), "create_email_account ran for a refused caller"
		)

		# ERPNext CRM Settings: Sales User may read the settings (the READ gate passes), so the controller check is
		# what refuses it; System Manager runs get_external_companies, which returns [] with no ERPNext site configured.
		for method_name in ("get_external_companies", "reset_erpnext_form_script", "run_product_sync"):
			response = http(
				"POST",
				"/api/method/run_doc_method",
				headers={**sales.auth, **ACCEPT},
				data={"dt": ERPNEXT, "dn": ERPNEXT, "method": method_name},
			)
			label = (sales.user, method_name)
			self.assertEqual(response.status, 403, (label, response.body))
			self.assertEqual(error_type(response.body), "PermissionError", (label, response.body))
		response = http(
			"POST",
			"/api/method/run_doc_method",
			headers={**system.auth, **ACCEPT},
			data={"dt": ERPNEXT, "dn": ERPNEXT, "method": "get_external_companies"},
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.message, [])

	def test_agent_manager_may_invite_agent_but_not_agent_manager_or_system_manager(self) -> None:
		agent_manager = self.residue.user("x11bim", ["Agent Manager"])
		email = f"x11b-inv-{uuid.uuid4().hex[:8]}@example.test"

		def invitation(roles: list[str]) -> dict[str, Any]:
			return {
				"doctype": "User Invitation",
				"email": email,
				"roles": [{"role": role} for role in roles],
				"app_name": "helpdesk",
				"redirect_to_path": "/helpdesk",
			}

		self.addCleanup(frappe.db.delete, "User Invitation", {"email": email})
		with as_user(agent_manager.user), patch(USER_INVITATION_SEND_MAIL):
			# Helpdesk's allowed_roles already refuse System Manager for an Agent Manager inviter (a ValidationError from the
			# controller); the guard refuses the Agent Manager grants, which Helpdesk allows.
			for roles in (["Agent Manager"], ["Agent", "Agent Manager"]):
				with self.assertRaises(frappe.PermissionError, msg=roles):
					frappe.get_doc(invitation(roles)).insert()
			self.assertFalse(frappe.db.exists("User Invitation", {"email": email}), "minted an approver")
			# Helpdesk's other allowed roles stay open to an Agent Manager.
			frappe.get_doc(invitation(["Agent"])).insert()
		self.assertTrue(frappe.db.exists("User Invitation", {"email": email}))
		# System Manager may grant the privileged roles.
		frappe.db.delete("User Invitation", {"email": email})
		system = self.residue.user("x11bis", ["System Manager"])
		with as_user(system.user), patch(USER_INVITATION_SEND_MAIL):
			frappe.get_doc(invitation(["Agent Manager"])).insert()
		self.assertTrue(frappe.db.exists("User Invitation", {"email": email}))
