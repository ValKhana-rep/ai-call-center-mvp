"""Upstream method guards (apps/ai_call_center/ai_call_center/upstream_guard.py, docs/12 §1.11).

X-11b addendum (assessment A22, A12, A14): the CRM phone lookups (Sales User, Sales Manager or System Manager, then
per-record filtering) and the Frappe sidebar and dock unmark methods (Workspace Manager or System Manager, before the
native developer-mode check). Their natives are captured by the wrappers at import, so the tests stub what the natives
call (CRM ``get_contact``, the developer-mode check) rather than the natives themselves.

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
import pkgutil
import sys
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import wraps
from types import ModuleType
from typing import Any
from unittest.mock import patch

import frappe
from crm.fcrm.doctype.crm_call_log import crm_call_log as crm_call_log_doctype
from crm.fcrm.doctype.fcrm_settings import fcrm_settings as crm_fcrm_settings
from crm.integrations import api as crm_integrations_api
from frappe.core.doctype.user.user import generate_keys
from frappe.desk.doctype.dock import dock as frappe_dock
from frappe.desk.doctype.sidebar import sidebar as frappe_sidebar
from helpdesk import utils as helpdesk_utils
from telephony import api as telephony_api
from telephony.twilio import api as telephony_twilio_api

from ai_call_center import boundary, hooks, upload_guard, upstream_compat, upstream_guard
from ai_call_center.tests.kb_tkt2_support import TicketResidue
from ai_call_center.tests.support import Principal, error_type, http, unique
from ai_call_center.tests.test_boundary import BoundaryTestCase
from ai_call_center.tests.test_setup_wizard_guard import ACCEPT, returned, routes

# CRM 16.8 (crm.integrations.api.get_contact(readable_only=...)) filters phone matches by the caller's read permission.
CRM_NATIVE_IS_PERMISSION_AWARE = (
	"readable_only" in inspect.signature(crm_integrations_api.get_contact).parameters
)

FETCH = "telephony.twilio.api.fetch_applications"
FETCH_WRAPPER = "ai_call_center.upstream_guard.fetch_applications"
FCRM = "FCRM Settings"
ERPNEXT = "ERPNext CRM Settings"
USER_INVITATION_SEND_MAIL = (
	"frappe.core.doctype.user_invitation.user_invitation.UserInvitation.send_invitation_mail"
)


def _delete_permanently(doctype: str, name: str, **kwargs: Any) -> None:
	"""``frappe.delete_doc`` (permanent) plus removal of the "Deleted" feed Comment it leaves behind.

	Frappe's ``insert_feed`` (frappe/model/delete_doc.py) writes a Comment with ``comment_type="Deleted"``,
	``reference_doctype=<doctype>``, ``subject="<doctype> <name>"`` and no reference_name, even for a
	permanent delete. Only that exact row is removed."""
	flags: dict[str, Any] = {"ignore_permissions": True, "force": True, "delete_permanently": True, **kwargs}
	frappe.delete_doc(doctype, name, **flags)
	frappe.db.delete(
		"Comment",
		{"comment_type": "Deleted", "reference_doctype": doctype, "subject": f"{frappe._(doctype)} {name}"},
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


@contextmanager
def identity_filter_over(
	module: ModuleType,
	helper: str,
	build: Callable[[Callable[..., Any]], Callable[..., Any]],
	native: Callable[..., Any],
) -> Iterator[Callable[..., Any]]:
	"""Install ACC's identity filter (``build``, as ``install_identity_filters`` does) over the stand-in ``native`` for
	one block: ``module.helper`` is the filtered stand-in, ``.__wrapped__`` the stand-in itself."""
	installed = wraps(native)(build(native))
	with patch.object(module, helper, installed):
		yield installed


def reissue_keys(principal: Principal) -> None:
	"""SEC-02d revokes a user's API key once a User Permission for that user is committed: commit first so that runs,
	then issue new keys for the HTTP requests."""
	frappe.db.commit()
	principal.api_secret = generate_keys(principal.user)["api_secret"]
	principal.api_key = frappe.db.get_value("User", principal.user, "api_key")
	frappe.db.commit()


def native_function(dotted: str) -> Callable[..., Any]:
	module, name = dotted.rsplit(".", 1)
	return getattr(importlib.import_module(module), name)


def native_is_installed(dotted: str) -> bool:
	"""False only when the module of ``dotted`` does not exist on the installed pin (Helpdesk 16.2+ removed
	``helpdesk.api.settings.email``). Any other import failure still raises, so a broken dependency is not hidden."""
	return upstream_compat.optional_module(dotted.rsplit(".", 1)[0]) is not None


def installed_guarded(guarded: dict[str, str]) -> dict[str, str]:
	"""``guarded`` without the natives whose module was removed upstream (those are covered by their own test)."""
	return {native: guard for native, guard in guarded.items() if native_is_installed(native)}


# Stand-in cases (X-11b): the guard's check and the real call arguments, with the roles that must be refused and
# the role that must be allowed. Each check is the one the registered wrapper runs.
STAND_INS = (
	# label, check, keyword arguments, refused roles, allowed roles
	(
		"prefill_quotation_items",
		upstream_guard.check_prefill_quotation_items,
		{"crm_deal": "X11B-STANDIN-DEAL"},
		["Agent", "Agent Manager"],
		["System Manager"],
	),
	(
		"get_call_log",
		upstream_guard.check_get_call_log,
		{"name": "X11B-STANDIN-CALL"},
		["Agent", "Agent Manager"],
		["System Manager"],
	),
	(
		"get_contact_by_phone_number",
		upstream_guard.check_crm_contact_lookup,
		{"phone_number": "5550100"},
		["Agent", "Agent Manager"],
		["Sales User", "Sales Manager", "System Manager"],
	),
	(
		"create_call_log",
		upstream_guard.check_create_call_log,
		{},
		["Agent", "Agent Manager"],
		["System Manager"],
	),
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
			hooks.doc_events["User Invitation"],
			{
				"before_insert": upstream_guard.USER_INVITATION_GUARD,
				"validate": upstream_guard.USER_INVITATION_GUARD,
			},
		)
		# Not zero-argument, so none of them is in the upload route's table (upload_guard.UPLOAD_FILE_GUARDS).
		for native in upstream_guard.GUARDED_UPSTREAM_CALLS:
			self.assertNotIn(native, upload_guard.UPLOAD_FILE_GUARDS, native)

	def test_helpdesk_email_endpoint_is_guarded_where_present_and_refused_where_removed(self) -> None:
		"""I6: Helpdesk 16.1 keeps the real guard on ``create_email_account``. Helpdesk 16.2+ has no such module, so the
		retained override must route the old dotted name to a function that refuses every caller, and the HTTP route
		(v1 and v2) must refuse even a System Manager without creating anything."""
		native = f"{upstream_guard.HELPDESK_EMAIL_API}.create_email_account"
		wrapper = upstream_guard.GUARDED_UPSTREAM_CALLS[native]
		self.assertEqual(str(frappe.override_whitelisted_method(native)), wrapper)
		fallback = getattr(upstream_guard, wrapper.rsplit(".", 1)[1])
		if native_is_installed(native):
			self.assertIsNot(fallback, upstream_guard._removed_upstream)
			return
		self.assertIs(fallback, upstream_guard._removed_upstream)
		self.assertNotIn(fallback, frappe.whitelisted)
		with self.assertRaises(frappe.PermissionError):
			fallback(data="{}")
		system = self.residue.user("x11b-removed", ["System Manager"])
		email = f"{unique('x11b-removed')}@example.test"
		for method, path, kwargs in routes(
			native, {"data": json.dumps({"email_id": email, "service": "Custom"})}
		):
			response = http(method, path, headers={**system.auth, **ACCEPT}, **kwargs)
			self.assertEqual(response.status, 403, (path, response.body))
			self.assertEqual(error_type(response.body), "PermissionError", (path, response.body))
		self.assertFalse(frappe.db.exists("Email Account", email))

	def test_each_guarded_target_requires_an_argument_so_the_upload_route_cannot_run_it(self) -> None:
		for native in installed_guarded(upstream_guard.GUARDED_UPSTREAM_CALLS):
			required = [
				p.name
				for p in inspect.signature(native_function(native)).parameters.values()
				if p.default is inspect.Parameter.empty
				and p.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
			]
			self.assertTrue(required, native)

	def _make_deal(self) -> str:
		status = frappe.get_all("CRM Deal Status", filters={"type": ["!=", "Lost"]}, limit=1, pluck="name")
		doc = frappe.get_doc({"doctype": "CRM Deal", **({"status": status[0]} if status else {})}).insert(
			ignore_permissions=True
		)
		# LIFO: this commit runs right after the delete below; later steps (residue.user, reissue_keys) commit the
		# fixture, so without it Residue.cleanup's rollback would undo the delete and the row would survive.
		self.addCleanup(frappe.db.commit)
		self.addCleanup(
			_delete_permanently,
			"CRM Deal",
			doc.name,
			ignore_permissions=True,
			force=True,
			delete_permanently=True,
		)
		return doc.name

	def _make_call_log(self) -> str:
		doc = frappe.get_doc(
			{
				"doctype": "TP Call Log",
				"id": f"X11B-{uuid.uuid4().hex[:8]}",
				"from": "5550100",
				"to": "5550199",
				"status": "Completed",
				"type": "Incoming",
			}
		).insert(ignore_permissions=True)
		# LIFO: this commit runs right after the delete below; later steps (residue.user, reissue_keys) commit the
		# fixture, so without it Residue.cleanup's rollback would undo the delete and the row would survive.
		self.addCleanup(frappe.db.commit)
		self.addCleanup(
			_delete_permanently,
			"TP Call Log",
			doc.name,
			ignore_permissions=True,
			force=True,
			delete_permanently=True,
		)
		return doc.name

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
			allowed_kwargs = dict(kwargs)
			if label == "prefill_quotation_items":
				allowed_kwargs = {"crm_deal": self._make_deal()}
			elif label == "get_call_log":
				allowed_kwargs = {"name": self._make_call_log()}
			for role in allowed:
				user = self.residue.user(f"x11b{uuid.uuid4().hex[:6]}", [role])
				with as_user(user.user):
					self.assertEqual(wrapper(**allowed_kwargs), {"stub": label}, (label, role))
			self.assertEqual(spy.calls, [((), allowed_kwargs)] * len(allowed), label)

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
		sales_manager = self.residue.user("x11bsm", ["Sales Manager"])
		for allowed_user in (sales_manager, system):
			response = http(
				"POST",
				"/api/method/run_doc_method",
				headers={**allowed_user.auth, **ACCEPT},
				data={"dt": ERPNEXT, "dn": ERPNEXT, "method": "get_external_companies"},
			)
			self.assertEqual(response.status, 200, (allowed_user.user, response.body))
			self.assertEqual(response.message, [], allowed_user.user)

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

		self.addCleanup(lambda: (frappe.db.delete("User Invitation", {"email": email}), frappe.db.commit()))
		with as_user(agent_manager.user), patch(USER_INVITATION_SEND_MAIL):
			# Helpdesk's allowed_roles already refuse System Manager for an Agent Manager inviter (a ValidationError from the
			# controller); the guard refuses the Agent Manager grants, which Helpdesk allows.
			for roles in (["Agent Manager"], ["Agent", "Agent Manager"]):
				with self.assertRaises(frappe.PermissionError, msg=roles):
					frappe.get_doc(invitation(roles)).insert()
			self.assertFalse(frappe.db.exists("User Invitation", {"email": email}), "minted an approver")
			# Helpdesk's other allowed roles stay open to an Agent Manager.
			inserted = frappe.get_doc(invitation(["Agent"])).insert()
		self.assertTrue(frappe.db.exists("User Invitation", {"email": email}))
		frappe.db.commit()
		# B4: editing the pending invitation as Agent Manager to add privileged roles is also refused (validate).
		with as_user(agent_manager.user), patch(USER_INVITATION_SEND_MAIL):
			doc = frappe.get_doc("User Invitation", inserted.name)
			doc.append("roles", {"role": "Agent Manager"})
			with self.assertRaises(frappe.PermissionError):
				doc.save()
			doc = frappe.get_doc("User Invitation", inserted.name)
			doc.roles = []
			doc.append("roles", {"role": "System Manager"})
			with self.assertRaises(frappe.PermissionError):
				doc.save()
		# Release the FOR UPDATE row lock acquired by the failed local saves before the HTTP request runs.
		frappe.db.rollback()
		# And via frappe.client.save over HTTP as Agent Manager:
		payload = frappe.get_doc("User Invitation", inserted.name).as_dict()
		payload["roles"].append({"role": "Agent Manager"})
		response = http(
			"POST",
			"/api/method/frappe.client.save",
			headers={**agent_manager.auth, **ACCEPT},
			data={"doc": json.dumps(payload, default=str)},
		)
		self.assertEqual(response.status, 403, response.body)
		self.assertEqual(error_type(response.body), "PermissionError", response.body)
		self.assertIn("privileged User Invitation", json.dumps(response.body))
		stored_roles = [r.role for r in frappe.get_doc("User Invitation", inserted.name).roles]
		self.assertEqual(stored_roles, ["Agent"])
		# System Manager may grant the privileged roles.
		frappe.db.delete("User Invitation", {"email": email})
		system = self.residue.user("x11bis", ["System Manager"])
		with as_user(system.user), patch(USER_INVITATION_SEND_MAIL):
			frappe.get_doc(invitation(["Agent Manager"])).insert()
		self.assertTrue(frappe.db.exists("User Invitation", {"email": email}))

	def test_guest_can_accept_system_manager_privileged_invitation(self) -> None:
		"""A System-Manager-issued Agent Manager invitation must be accepted as Guest without the validate hook
		blocking unchanged privileged roles."""
		from frappe.core.api.user_invitation import _accept_invitation

		system = self.residue.user("x11bacc", ["System Manager"])
		email = f"x11b-acc-{uuid.uuid4().hex[:8]}@example.test"

		def _cleanup() -> None:
			for agent in frappe.get_all("HD Agent", filters={"user": email}, pluck="name"):
				_delete_permanently(
					"HD Agent", agent, ignore_permissions=True, force=True, delete_permanently=True
				)
			frappe.db.delete("User Invitation", {"email": email})
			if frappe.db.exists("User", email):
				_delete_permanently(
					"User", email, ignore_permissions=True, force=True, delete_permanently=True
				)
			frappe.db.commit()

		self.addCleanup(_cleanup)
		# Acceptance creates the invitee: Residue then removes the SEC-02d revocation rows that name them.
		self.residue.users.append(email)
		with as_user(system.user), patch("frappe.sendmail"):
			inv = frappe.get_doc(
				{
					"doctype": "User Invitation",
					"email": email,
					"roles": [{"role": "Agent Manager"}],
					"app_name": "helpdesk",
					"redirect_to_path": "/helpdesk",
				}
			).insert()
			key = inv.send_invitation_mail()
		with as_user("Guest"):
			_accept_invitation(key, in_test=True)
		self.assertEqual(frappe.db.get_value("User Invitation", inv.name, "status"), "Accepted")
		self.assertIn("Agent Manager", frappe.get_roles(email))

	def test_agent_manager_can_cancel_system_manager_privileged_invitation(self) -> None:
		"""An Agent Manager cancelling a System-Manager-issued privileged invitation leaves roles unchanged and is
		allowed."""
		system = self.residue.user("x11bcans", ["System Manager"])
		agent_manager = self.residue.user("x11bcanam", ["Agent Manager"])
		email = f"x11b-can-{uuid.uuid4().hex[:8]}@example.test"
		self.addCleanup(lambda: (frappe.db.delete("User Invitation", {"email": email}), frappe.db.commit()))
		with as_user(system.user), patch(USER_INVITATION_SEND_MAIL):
			inv = frappe.get_doc(
				{
					"doctype": "User Invitation",
					"email": email,
					"roles": [{"role": "Agent Manager"}],
					"app_name": "helpdesk",
					"redirect_to_path": "/helpdesk",
				}
			).insert()
		with as_user(agent_manager.user), patch("frappe.sendmail"):
			doc = frappe.get_doc("User Invitation", inv.name)
			self.assertTrue(doc.cancel_invite())
		frappe.db.commit()
		self.assertEqual(frappe.db.get_value("User Invitation", inv.name, "status"), "Cancelled")

	def test_agent_manager_cannot_tamper_with_key_or_reopen_privileged_invitation(self) -> None:
		"""F-5: on an existing privileged invitation, Agent Manager cannot overwrite key or reopen Cancelled -> Pending
		via REST or frappe.client.save."""
		system = self.residue.user("x11btams", ["System Manager"])
		agent_manager = self.residue.user("x11btamam", ["Agent Manager"])
		email = f"x11b-tam-{uuid.uuid4().hex[:8]}@example.test"
		self.addCleanup(lambda: (frappe.db.delete("User Invitation", {"email": email}), frappe.db.commit()))
		with as_user(system.user), patch("frappe.sendmail"):
			inv = frappe.get_doc(
				{
					"doctype": "User Invitation",
					"email": email,
					"roles": [{"role": "Agent Manager"}],
					"app_name": "helpdesk",
					"redirect_to_path": "/helpdesk",
				}
			).insert()
			inv.send_invitation_mail()
		frappe.db.commit()
		original_key = frappe.db.get_value("User Invitation", inv.name, "key")
		fake_key_hash = frappe.utils.sha256_hash("attacker-known-key")

		# REST PUT and frappe.client.save setting key on a Pending privileged invitation -> 403.
		frappe.db.rollback()
		r_put_key = http(
			"PUT",
			f"/api/resource/User Invitation/{inv.name}",
			headers={**agent_manager.auth, **ACCEPT},
			json_body={"key": fake_key_hash},
		)
		self.assertEqual(r_put_key.status, 403, r_put_key.body)
		self.assertEqual(error_type(r_put_key.body), "PermissionError", r_put_key.body)
		self.assertIn("privileged User Invitation", json.dumps(r_put_key.body))

		payload = frappe.get_doc("User Invitation", inv.name).as_dict()
		payload["key"] = fake_key_hash
		frappe.db.rollback()
		r_save_key = http(
			"POST",
			"/api/method/frappe.client.save",
			headers={**agent_manager.auth, **ACCEPT},
			data={"doc": json.dumps(payload, default=str)},
		)
		self.assertEqual(r_save_key.status, 403, r_save_key.body)
		self.assertEqual(error_type(r_save_key.body), "PermissionError", r_save_key.body)
		self.assertIn("privileged User Invitation", json.dumps(r_save_key.body))
		self.assertEqual(frappe.db.get_value("User Invitation", inv.name, "key"), original_key)

		# Agent Manager cancel_invite still succeeds; reopening Cancelled -> Pending is refused.
		with as_user(agent_manager.user), patch("frappe.sendmail"):
			doc = frappe.get_doc("User Invitation", inv.name)
			self.assertTrue(doc.cancel_invite())
		frappe.db.commit()
		self.assertEqual(frappe.db.get_value("User Invitation", inv.name, "status"), "Cancelled")

		frappe.db.rollback()
		r_put_reopen = http(
			"PUT",
			f"/api/resource/User Invitation/{inv.name}",
			headers={**agent_manager.auth, **ACCEPT},
			json_body={"status": "Pending"},
		)
		self.assertEqual(r_put_reopen.status, 403, r_put_reopen.body)
		self.assertEqual(error_type(r_put_reopen.body), "PermissionError", r_put_reopen.body)
		self.assertIn("privileged User Invitation", json.dumps(r_put_reopen.body))

		reopen_payload = frappe.get_doc("User Invitation", inv.name).as_dict()
		reopen_payload["status"] = "Pending"
		frappe.db.rollback()
		r_save_reopen = http(
			"POST",
			"/api/method/frappe.client.save",
			headers={**agent_manager.auth, **ACCEPT},
			data={"doc": json.dumps(reopen_payload, default=str)},
		)
		self.assertEqual(r_save_reopen.status, 403, r_save_reopen.body)
		self.assertEqual(error_type(r_save_reopen.body), "PermissionError", r_save_reopen.body)
		self.assertIn("privileged User Invitation", json.dumps(r_save_reopen.body))
		self.assertEqual(frappe.db.get_value("User Invitation", inv.name, "status"), "Cancelled")

	def _make_privileged_invitation(self, email: str) -> str:
		"""A committed, System-Manager-issued, Pending Agent Manager invitation."""
		system = self.residue.user("x11bpis", ["System Manager"])
		self.addCleanup(lambda: (frappe.db.delete("User Invitation", {"email": email}), frappe.db.commit()))
		with as_user(system.user), patch(USER_INVITATION_SEND_MAIL):
			inv = frappe.get_doc(
				{
					"doctype": "User Invitation",
					"email": email,
					"roles": [{"role": "Agent Manager"}],
					"app_name": "helpdesk",
					"redirect_to_path": "/helpdesk",
				}
			).insert()
		frappe.db.commit()
		return inv.name

	def test_agent_manager_cannot_spoof_the_accept_transition(self) -> None:
		"""F-5: writing exactly the fields ``accept`` writes through REST or frappe.client.save is refused."""
		agent_manager = self.residue.user("x11bspam", ["Agent Manager"])
		# The invitee already has a User, so the ``user`` link is valid and only the guard can refuse.
		email = self.residue.user("x11bspinv", []).user
		name = self._make_privileged_invitation(email)
		spoof = {"status": "Accepted", "accepted_at": frappe.utils.now(), "user": email, "key": ""}

		r_put = http(
			"PUT",
			f"/api/resource/User Invitation/{name}",
			headers={**agent_manager.auth, **ACCEPT},
			json_body=spoof,
		)
		payload = {**frappe.get_doc("User Invitation", name).as_dict(), **spoof}
		frappe.db.rollback()
		r_save = http(
			"POST",
			"/api/method/frappe.client.save",
			headers={**agent_manager.auth, **ACCEPT},
			data={"doc": json.dumps({**payload, "flags": {"ignore_permissions": 1}}, default=str)},
		)
		for response in (r_put, r_save):
			self.assertEqual(response.status, 403, response.body)
			self.assertEqual(error_type(response.body), "PermissionError", response.body)
			self.assertIn("privileged User Invitation", json.dumps(response.body))
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("User Invitation", name, "status"), "Pending")

	def test_agent_manager_may_expire_a_privileged_invitation_but_change_nothing_else(self) -> None:
		"""F-5: ``expire`` (status-only Pending -> Expired) grants nothing and stays open; any extra change is refused."""
		agent_manager = self.residue.user("x11bexam", ["Agent Manager"])
		email = f"x11b-exp-{uuid.uuid4().hex[:8]}@example.test"
		name = self._make_privileged_invitation(email)
		response = http(
			"PUT",
			f"/api/resource/User Invitation/{name}",
			headers={**agent_manager.auth, **ACCEPT},
			json_body={"status": "Expired", "key": frappe.utils.sha256_hash("attacker-known-key")},
		)
		self.assertEqual(response.status, 403, response.body)
		self.assertIn("privileged User Invitation", json.dumps(response.body))
		frappe.db.rollback()
		with as_user(agent_manager.user), patch("frappe.sendmail"):
			frappe.get_doc("User Invitation", name).expire()
		frappe.db.commit()
		self.assertEqual(frappe.db.get_value("User Invitation", name, "status"), "Expired")

	def test_telephony_phone_lookup_refuses_non_sales_and_filters_per_record(self) -> None:
		"""B3 (F-2): Telephony get_contact_by_phone_number refuses no-role, Agent and Agent Manager before the native
		runs, and filters returned records per record for Sales User (returning the native not-found shape on both
		hidden match and genuine miss)."""
		refused = (
			self.residue.user("x11btpnone", []),
			self.residue.user("x11btpa", ["Agent"]),
			self.residue.user("x11btpam", ["Agent Manager"]),
		)
		for principal in refused:
			for method, path, kwargs in routes(
				"telephony.api.get_contact_by_phone_number", {"phone_number": "5550100"}
			):
				response = http(method, path, headers={**principal.auth, **ACCEPT}, **kwargs)
				self.assertEqual(response.status, 403, (principal.user, path, response.body))
				self.assertEqual(
					error_type(response.body), "PermissionError", (principal.user, path, response.body)
				)
		spy = Spy("telephony_phone")
		wrapped = upstream_guard.guarded_call(
			spy,
			upstream_guard.check_crm_contact_lookup,
			after=upstream_guard.filter_telephony_contact,
		)
		for principal in refused:
			with as_user(principal.user):
				with self.assertRaises(frappe.PermissionError):
					wrapped(phone_number="5550100")
		self.assertEqual(spy.calls, [], "telephony get_contact_by_phone_number ran for a refused caller")

		sales = self.residue.user("x11btpsl", ["Sales User"])
		ok_phone = "5550100111"
		hidden_phone = "5550100222"
		miss_phone = "5550100999"
		c_ok = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": f"X11B-{uuid.uuid4().hex[:8]}",
				"phone_nos": [{"phone": ok_phone, "is_primary_phone": 1}],
			}
		).insert(ignore_permissions=True)
		c_hidden = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": f"X11B-{uuid.uuid4().hex[:8]}",
				"phone_nos": [{"phone": hidden_phone, "is_primary_phone": 1}],
			}
		).insert(ignore_permissions=True)
		perm = frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": sales.user,
				"allow": "Contact",
				"for_value": c_ok.name,
			}
		).insert(ignore_permissions=True)

		def _cleanup_contacts() -> None:
			_delete_permanently(
				"User Permission", perm.name, ignore_permissions=True, force=True, delete_permanently=True
			)
			_delete_permanently(
				"Contact", c_ok.name, ignore_permissions=True, force=True, delete_permanently=True
			)
			_delete_permanently(
				"Contact", c_hidden.name, ignore_permissions=True, force=True, delete_permanently=True
			)
			frappe.db.commit()

		self.addCleanup(_cleanup_contacts)
		reissue_keys(sales)

		# Pin that the native lookup finds both fixtures (so the hidden-match refusal is not vacuous).
		with as_user("Administrator"):
			self.assertEqual(telephony_api.get_contact_by_phone_number(ok_phone).get("name"), c_ok.name)
			self.assertEqual(
				telephony_api.get_contact_by_phone_number(hidden_phone).get("name"), c_hidden.name
			)

		for method, path, kwargs in routes(
			"telephony.api.get_contact_by_phone_number", {"phone_number": ok_phone}
		):
			r_ok = http(method, path, headers={**sales.auth, **ACCEPT}, **kwargs)
			self.assertEqual(r_ok.status, 200, (path, r_ok.body))
			self.assertEqual(returned(path, r_ok)["name"], c_ok.name, path)

		for method, path, kwargs in routes(
			"telephony.api.get_contact_by_phone_number", {"phone_number": hidden_phone}
		):
			r_hidden = http(method, path, headers={**sales.auth, **ACCEPT}, **kwargs)
			self.assertEqual(r_hidden.status, 200, (path, r_hidden.body))
			self.assertEqual(returned(path, r_hidden), {"mobile_no": hidden_phone}, path)

		for method, path, kwargs in routes(
			"telephony.api.get_contact_by_phone_number", {"phone_number": miss_phone}
		):
			r_miss = http(method, path, headers={**sales.auth, **ACCEPT}, **kwargs)
			self.assertEqual(r_miss.status, 200, (path, r_miss.body))
			self.assertEqual(returned(path, r_miss), {"mobile_no": miss_phone}, path)

	def test_missing_and_unreadable_records_are_indistinguishable_for_g4_and_f1(self) -> None:
		"""S4 (G-4, F-1): a missing record and an unreadable existing record produce the exact same HTTP status,
		exception type and normalized body for callers without permission; a caller with CRM Deal read keeps the
		native ``[]`` return for a stale/missing deal while an unreadable deal is refused."""
		nobody = self.residue.user("x11bs4n", [])
		sales = self.residue.user("x11bs4s", ["Sales User"])
		tp_agent = self.residue.user("x11bs4tp", ["TP Agent"])
		deal_a = self._make_deal()
		deal_b = self._make_deal()
		call_a = self._make_call_log()
		call_b = self._make_call_log()
		perm_deal = frappe.get_doc(
			{"doctype": "User Permission", "user": sales.user, "allow": "CRM Deal", "for_value": deal_a}
		).insert(ignore_permissions=True)
		perm_call = frappe.get_doc(
			{"doctype": "User Permission", "user": tp_agent.user, "allow": "TP Call Log", "for_value": call_a}
		).insert(ignore_permissions=True)

		def _cleanup_perms() -> None:
			_delete_permanently(
				"User Permission",
				perm_deal.name,
				ignore_permissions=True,
				force=True,
				delete_permanently=True,
			)
			_delete_permanently(
				"User Permission",
				perm_call.name,
				ignore_permissions=True,
				force=True,
				delete_permanently=True,
			)
			frappe.db.commit()

		self.addCleanup(_cleanup_perms)
		reissue_keys(sales)
		reissue_keys(tp_agent)

		def _normalized_body(body: Any) -> Any:
			if not isinstance(body, dict):
				return body
			normalized = dict(body)
			raw_messages = normalized.get("_server_messages")
			if isinstance(raw_messages, str):
				parsed = []
				for item in json.loads(raw_messages):
					msg = json.loads(item)
					if isinstance(msg, dict):
						msg.pop("__frappe_exc_id", None)
					parsed.append(msg)
				normalized["_server_messages"] = parsed
			return normalized

		prefill_method = "crm.fcrm.doctype.erpnext_crm_settings.erpnext_crm_settings.prefill_quotation_items"
		call_log_method = "telephony.api.get_call_log"

		# G-4: caller without CRM Deal read gets identical 403 PermissionError for missing vs unreadable deal.
		r_missing = http(
			"POST",
			f"/api/method/{prefill_method}",
			headers={**nobody.auth, **ACCEPT},
			data={"crm_deal": "X11B-NO-SUCH-DEAL"},
		)
		r_unreadable = http(
			"POST",
			f"/api/method/{prefill_method}",
			headers={**nobody.auth, **ACCEPT},
			data={"crm_deal": deal_b},
		)
		self.assertEqual(r_missing.status, 403, r_missing.body)
		self.assertEqual(error_type(r_missing.body), "PermissionError", r_missing.body)
		self.assertEqual(r_missing.status, r_unreadable.status)
		self.assertEqual(_normalized_body(r_missing.body), _normalized_body(r_unreadable.body))

		# G-4: caller WITH CRM Deal read keeps native [] for a missing deal, and is refused for an unreadable deal.
		r_sales_missing = http(
			"POST",
			f"/api/method/{prefill_method}",
			headers={**sales.auth, **ACCEPT},
			data={"crm_deal": "X11B-NO-SUCH-DEAL"},
		)
		self.assertEqual(r_sales_missing.status, 200, r_sales_missing.body)
		self.assertEqual(r_sales_missing.message, [], r_sales_missing.body)
		r_sales_unreadable = http(
			"POST",
			f"/api/method/{prefill_method}",
			headers={**sales.auth, **ACCEPT},
			data={"crm_deal": deal_b},
		)
		self.assertEqual(r_sales_unreadable.status, 403, r_sales_unreadable.body)
		self.assertEqual(error_type(r_sales_unreadable.body), "PermissionError", r_sales_unreadable.body)

		# F-1: both caller without TP Call Log read (nobody) and scoped TP Agent (has TP Call Log read) get identical
		# 403 PermissionError responses for missing vs unreadable TP Call Log.
		for principal in (nobody, tp_agent):
			c_missing = http(
				"POST",
				f"/api/method/{call_log_method}",
				headers={**principal.auth, **ACCEPT},
				data={"name": "X11B-NO-SUCH-CALL"},
			)
			c_unreadable = http(
				"POST",
				f"/api/method/{call_log_method}",
				headers={**principal.auth, **ACCEPT},
				data={"name": call_b},
			)
			self.assertEqual(c_missing.status, 403, (principal.user, c_missing.body))
			self.assertEqual(error_type(c_missing.body), "PermissionError", (principal.user, c_missing.body))
			self.assertEqual(c_missing.status, c_unreadable.status)
			self.assertEqual(_normalized_body(c_missing.body), _normalized_body(c_unreadable.body))


CRM_PHONE = "crm.integrations.api.get_contact_by_phone_number"
CRM_PHONE_ALIASES = ("crm.fcrm.doctype.crm_call_log.crm_call_log.get_contact_by_phone_number",)
CRM_LEAD_OR_DEAL = "crm.integrations.api.get_contact_lead_or_deal_from_number"
CRM_LEAD_OR_DEAL_ALIASES: tuple[str, ...] = ()
# CRM 16.8 stopped re-exporting the whitelisted lookups from these modules (they import the server-side find_*
# variants instead). Before 16.8 each name was a second route to the same native, so each was overridden.
CRM_REMOVED_PHONE_ALIASES = (
	"crm.integrations.twilio.api.get_contact_by_phone_number",
	"crm.integrations.exotel.handler.get_contact_by_phone_number",
	"crm.api.whatsapp.get_contact_lead_or_deal_from_number",
)
CRM_SERVER_SIDE_LOOKUPS = (
	"crm.integrations.api.find_contact_by_phone_number",
	"crm.integrations.api.find_contact_lead_or_deal_from_number",
)
CRM_CALL_LOG_V2_ROUTE = "/api/v2/method/CRM%20Call%20Log/get_contact_by_phone_number"
RESET_SIDEBAR = "frappe.desk.doctype.sidebar.sidebar.reset_app_sidebar"
SIDEBAR_UNMARK = "frappe.desk.doctype.sidebar.sidebar.unmark_as_standard"
DOCK_UNMARK = "frappe.desk.doctype.dock.dock.unmark_as_standard"
PHONE = "+1 555 010 0199"


class UpstreamX11bLookupGuardTest(BoundaryTestCase):
	"""X-11b addendum (docs/12 §1.11; assessment A22, A12, A14). The CRM phone lookups refuse every role outside Sales
	User, Sales Manager and System Manager, and return a record only when the caller can read that record. The sidebar
	and dock unmark methods refuse everyone but Workspace Manager and System Manager before the developer-mode check."""

	def test_loaded_modules_have_no_unoverridden_alias_of_any_guarded_native(self) -> None:
		"""B2: walk installed apps' packages (skipping tests and patches) and scan modules for attributes that are the
		SAME object as any guarded native, asserting each such dotted path is overridden in
		hooks.override_whitelisted_methods."""
		all_guarded = installed_guarded(
			{**upstream_guard.GUARDED_UPSTREAM, **upstream_guard.GUARDED_UPSTREAM_CALLS}
		)
		native_to_wrapper: dict[int, tuple[Callable[..., Any], str]] = {}
		for dotted, wrapper in all_guarded.items():
			fn = native_function(dotted)
			native_to_wrapper[id(fn)] = (fn, wrapper)
		installed_apps = set(frappe.get_installed_apps())
		walk_apps = installed_apps & {"crm", "telephony", "helpdesk", "frappe", "erpnext", "insights"}

		def _skip_module(mod_name: str) -> bool:
			parts = mod_name.split(".")
			if (
				"patches" in parts
				or mod_name == "helpdesk.test_utils"
				or mod_name.startswith("helpdesk.test_utils.")
			):
				return True
			# "test" too: erpnext.accounts.test.accounts_mixin imports erpnext.tests.utils, which seeds and commits test
			# records (users, Employees and their User Permissions) as an import side effect.
			if any(part in ("test", "tests") or part.startswith("test_") for part in parts):
				return True
			return ".tests." in mod_name or ".test_" in mod_name

		for app in sorted(walk_apps):
			try:
				pkg = importlib.import_module(app)
			except Exception:
				continue
			pkg_path = getattr(pkg, "__path__", None)
			if not pkg_path:
				continue
			for _importer, mod_name, _ispkg in pkgutil.walk_packages(
				pkg_path, prefix=f"{app}.", onerror=lambda _name: None
			):
				if _skip_module(mod_name):
					continue
				try:
					importlib.import_module(mod_name)
				except Exception:
					continue
		for mod_name, mod in list(sys.modules.items()):
			if not isinstance(mod, ModuleType):
				continue
			parts = mod_name.split(".")
			if parts[0] not in installed_apps or _skip_module(mod_name):
				continue
			for attr, val in list(vars(mod).items()):
				entry = native_to_wrapper.get(id(val))
				if entry is not None and val is entry[0]:
					dotted = f"{mod_name}.{attr}"
					self.assertIn(dotted, hooks.override_whitelisted_methods, dotted)
					self.assertEqual(str(frappe.override_whitelisted_method(dotted)), entry[1], dotted)

	def test_crm_16_8_phone_lookup_names_are_gone_and_find_variants_are_not_whitelisted(self) -> None:
		"""CRM 16.8 moved the Twilio, Exotel and WhatsApp modules to the server-side ``find_*`` lookups, which return
		records whatever the session user can read and so must never be reachable over HTTP. The old names must not
		resolve at all (there is no route to guard, so no override is kept), and a ``find_*`` variant must be neither
		whitelisted nor overridden. If a later pin brings an alias back, the B2 test above fails for the missing
		override; if it whitelists a ``find_*`` variant, this test fails."""
		for dotted in CRM_REMOVED_PHONE_ALIASES:
			module, name = dotted.rsplit(".", 1)
			self.assertFalse(hasattr(importlib.import_module(module), name), dotted)
			self.assertNotIn(dotted, hooks.override_whitelisted_methods, dotted)
			self.assertNotIn(dotted, upstream_guard.GUARDED_UPSTREAM_CALLS, dotted)
		for dotted in CRM_SERVER_SIDE_LOOKUPS:
			self.assertNotIn(native_function(dotted), frappe.whitelisted, dotted)
			self.assertNotIn(dotted, hooks.override_whitelisted_methods, dotted)
		# The whitelisted lookups and the CRM Call Log alias stay guarded.
		for dotted in (CRM_PHONE, *CRM_PHONE_ALIASES, CRM_LEAD_OR_DEAL):
			self.assertIn(dotted, upstream_guard.GUARDED_UPSTREAM_CALLS, dotted)
			self.assertEqual(
				str(frappe.override_whitelisted_method(dotted)),
				upstream_guard.GUARDED_UPSTREAM_CALLS[dotted],
				dotted,
			)

	def test_crm_phone_lookups_refuse_roles_outside_sales_and_run_no_native(self) -> None:
		principals = (
			self.residue.user("x11bnone", []),
			self.residue.user("x11bha", ["Agent"]),
			self.residue.user("x11bam", ["Agent Manager"]),
			self.residue.user("x11bnod", ["AI Team Supervisor"]),
		)
		lookups: list[str] = []

		def stub_get_contact(phone_number: str, *args: Any, **kwargs: Any) -> dict[str, str]:
			lookups.append(phone_number)
			return {"name": "X11B-STUB-CONTACT", "mobile_no": phone_number}

		targets = (
			*[(n, {"phone_number": PHONE}) for n in (CRM_PHONE, *CRM_PHONE_ALIASES)],
			*[(n, {"number": PHONE}) for n in (CRM_LEAD_OR_DEAL, *CRM_LEAD_OR_DEAL_ALIASES)],
		)
		with patch.object(crm_integrations_api, "get_contact", stub_get_contact):
			for principal in principals:
				for native, payload in targets:
					for method, path, kwargs in routes(native, payload):
						response = http(method, path, headers={**principal.auth, **ACCEPT}, **kwargs)
						label = (principal.user, native, path)
						self.assertEqual(response.status, 403, (label, response.body))
						self.assertEqual(error_type(response.body), "PermissionError", (label, response.body))
				# B2: /api/v2/method/<DocType>/<method> form on CRM Call Log.
				response = http(
					"POST",
					CRM_CALL_LOG_V2_ROUTE,
					headers={**principal.auth, **ACCEPT},
					data={"phone_number": PHONE},
				)
				self.assertEqual(response.status, 403, (principal.user, CRM_CALL_LOG_V2_ROUTE, response.body))
				self.assertEqual(
					error_type(response.body),
					"PermissionError",
					(principal.user, CRM_CALL_LOG_V2_ROUTE, response.body),
				)
		self.assertEqual(lookups, [], "the CRM lookup ran for a refused caller")

	def test_sales_user_lookup_returns_a_record_only_when_it_can_read_it(self) -> None:
		self.addCleanup(frappe.db.commit)  # runs after the deletes below (reissue_keys commits the fixtures)
		sales = self.residue.user("x11bsl", ["Sales User"])
		contact = frappe.get_doc({"doctype": "Contact", "first_name": f"X11B-{uuid.uuid4().hex[:8]}"}).insert(
			ignore_permissions=True
		)
		self.addCleanup(
			_delete_permanently,
			"Contact",
			contact.name,
			ignore_permissions=True,
			force=True,
			delete_permanently=True,
		)
		lead_status = frappe.get_all(
			"CRM Lead Status", filters={"type": ["!=", "Lost"]}, limit=1, pluck="name"
		)
		lead = frappe.get_doc(
			{
				"doctype": "CRM Lead",
				"first_name": f"X11B-{uuid.uuid4().hex[:8]}",
				"lead_owner": sales.user,  # CRM: a Sales User reads only leads and deals they own or are assigned
				**({"status": lead_status[0]} if lead_status else {}),
			}
		).insert(ignore_permissions=True)
		self.addCleanup(
			_delete_permanently,
			"CRM Lead",
			lead.name,
			ignore_permissions=True,
			force=True,
			delete_permanently=True,
		)
		deal_status = frappe.get_all(
			"CRM Deal Status", filters={"type": ["!=", "Lost"]}, limit=1, pluck="name"
		)
		deal = frappe.get_doc(
			{
				"doctype": "CRM Deal",
				"deal_owner": sales.user,
				**({"status": deal_status[0]} if deal_status else {}),
			}
		).insert(ignore_permissions=True)
		self.addCleanup(
			_delete_permanently,
			"CRM Deal",
			deal.name,
			ignore_permissions=True,
			force=True,
			delete_permanently=True,
		)
		hidden_deal = frappe.get_doc(
			{"doctype": "CRM Deal", **({"status": deal_status[0]} if deal_status else {})}
		).insert(ignore_permissions=True)
		self.addCleanup(
			_delete_permanently,
			"CRM Deal",
			hidden_deal.name,
			ignore_permissions=True,
			force=True,
			delete_permanently=True,
		)
		# What the native returns when nothing matches: the reference a refusal must be indistinguishable from.
		with patch.object(crm_integrations_api, "get_contact", lambda phone, *a, **k: {"mobile_no": phone}):
			expected_not_found = crm_integrations_api.get_contact_by_phone_number(PHONE)
			expected_pair_not_found = crm_integrations_api.get_contact_lead_or_deal_from_number(PHONE)

		# Pin the expected branch: Sales User can read Contact, CRM Lead and deal, and cannot read hidden_deal.
		with as_user(sales.user):
			self.assertTrue(frappe.has_permission("Contact", ptype="read", doc=contact.name))
			self.assertTrue(frappe.has_permission("CRM Lead", ptype="read", doc=lead.name))
			self.assertTrue(frappe.has_permission("CRM Deal", ptype="read", doc=deal.name))
			self.assertFalse(frappe.has_permission("CRM Deal", ptype="read", doc=hidden_deal.name))

		# 1. Readable Contact with unreadable Deal: Deal is stripped from the contact dict; pair is (contact, "Contact").
		record_bad_deal = {
			"name": contact.name,
			"full_name": "X11B",
			"mobile_no": PHONE,
			"matched_phone": PHONE,
			"deal": hidden_deal.name,
		}
		with patch.object(crm_integrations_api, "get_contact", lambda *a, **k: dict(record_bad_deal)):
			with as_user(sales.user):
				found = upstream_guard.crm_get_contact_by_phone_number(phone_number=PHONE)
				pair = upstream_guard.crm_get_contact_lead_or_deal_from_number(number=PHONE)
		self.assertEqual(found["name"], contact.name)
		self.assertNotIn("deal", found, "a deal the caller cannot read was returned")
		self.assertEqual(pair, (contact.name, "Contact"))

		# 2. Readable CRM Lead: returned by both lookups.
		record_lead = {"name": lead.name, "lead": lead.name, "full_name": "X11B Lead", "mobile_no": PHONE}
		with patch.object(crm_integrations_api, "get_contact", lambda *a, **k: dict(record_lead)):
			with as_user(sales.user):
				found_lead = upstream_guard.crm_get_contact_by_phone_number(phone_number=PHONE)
				pair_lead = upstream_guard.crm_get_contact_lead_or_deal_from_number(number=PHONE)
		self.assertEqual(found_lead["lead"], lead.name)
		self.assertEqual(pair_lead, (lead.name, "CRM Lead"))

		# 3. Readable Contact with readable CRM Deal: both returned from the same match.
		record_good_deal = {
			"name": contact.name,
			"full_name": "X11B",
			"mobile_no": PHONE,
			"deal": deal.name,
		}
		with patch.object(crm_integrations_api, "get_contact", lambda *a, **k: dict(record_good_deal)):
			with as_user(sales.user):
				found_deal = upstream_guard.crm_get_contact_by_phone_number(phone_number=PHONE)
				pair_deal = upstream_guard.crm_get_contact_lead_or_deal_from_number(number=PHONE)
		self.assertEqual(found_deal["name"], contact.name)
		self.assertEqual(found_deal["deal"], deal.name)
		self.assertEqual(pair_deal, (deal.name, "CRM Deal"))

		# 4. S3: Unreadable Contact with readable Deal: never return the Deal alone; return not-found.
		other_contact = frappe.get_doc(
			{"doctype": "Contact", "first_name": f"X11B-{uuid.uuid4().hex[:8]}"}
		).insert(ignore_permissions=True)
		self.addCleanup(
			_delete_permanently,
			"Contact",
			other_contact.name,
			ignore_permissions=True,
			force=True,
			delete_permanently=True,
		)
		perm = frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": sales.user,
				"allow": "Contact",
				"for_value": other_contact.name,
			}
		).insert(ignore_permissions=True)
		self.addCleanup(
			_delete_permanently,
			"User Permission",
			perm.name,
			ignore_permissions=True,
			force=True,
			delete_permanently=True,
		)
		with patch.object(crm_integrations_api, "get_contact", lambda *a, **k: dict(record_good_deal)):
			with as_user(sales.user):
				refused_contact = upstream_guard.crm_get_contact_by_phone_number(phone_number=PHONE)
				refused_pair = upstream_guard.crm_get_contact_lead_or_deal_from_number(number=PHONE)
		self.assertEqual(
			refused_contact, expected_not_found, "unreadable contact leaked deal or differed from not-found"
		)
		self.assertEqual(
			refused_pair, (None, None), "unreadable contact leaked deal or differed from not-found"
		)
		self.assertEqual(refused_pair, expected_pair_not_found)

		# Reception keeps the lookup over HTTP: a Sales User reaches the native and gets its own shape back.
		reissue_keys(sales)
		with patch.object(crm_integrations_api, "get_contact", lambda phone, *a, **k: {"mobile_no": phone}):
			for method, path, kwargs in routes(CRM_PHONE, {"phone_number": PHONE}):
				response = http(method, path, headers={**sales.auth, **ACCEPT}, **kwargs)
				self.assertEqual(response.status, 200, (path, response.body))
				self.assertEqual(returned(path, response), expected_not_found, path)

	def test_crm_call_log_names_a_phone_match_only_when_the_caller_can_read_it(self) -> None:
		"""A22: CRM's get_call_log names the other party of an unreferenced call from a phone match; a Contact the
		caller cannot read is shown as an unmatched number."""
		self.addCleanup(frappe.db.commit)  # runs after the deletes below (reissue_keys commits the fixtures)
		sales = self.residue.user("x11bcl", ["Sales User"])

		def make(doctype: str, values: dict[str, Any]) -> Any:
			doc = frappe.get_doc({"doctype": doctype, **values}).insert(ignore_permissions=True)
			self.addCleanup(
				_delete_permanently,
				doctype,
				doc.name,
				ignore_permissions=True,
				force=True,
				delete_permanently=True,
			)
			return doc

		def contact(phone: str) -> Any:
			tag = uuid.uuid4().hex[:8]
			return make(
				"Contact",
				{
					"first_name": f"X11B-{tag}",
					"image": f"https://example.test/{tag}.png",
					"phone_nos": [{"phone": phone, "is_primary_mobile_no": 1}],
				},
			)

		def call_log(call_type: str, other_party: str) -> str:
			ours = "+12025550100"
			incoming = call_type == "Incoming"
			return make(
				"CRM Call Log",
				{
					"id": f"X11B-{uuid.uuid4().hex[:8]}",
					"type": call_type,
					"status": "Completed",
					"from": other_party if incoming else ours,
					"to": ours if incoming else other_party,
				},
			).name

		shown_phone, hidden_phone = "+12025550143", "+12025550178"
		shown, hidden = contact(shown_phone), contact(hidden_phone)
		cases = (
			(call_log("Incoming", hidden_phone), "_caller", hidden, False),
			(call_log("Outgoing", hidden_phone), "_receiver", hidden, False),
			(call_log("Incoming", shown_phone), "_caller", shown, True),
			(call_log("Outgoing", shown_phone), "_receiver", shown, True),
		)
		make("User Permission", {"user": sales.user, "allow": "Contact", "for_value": shown.name})
		reissue_keys(sales)

		native = "crm.fcrm.doctype.crm_call_log.crm_call_log.get_call_log"
		for name, party, match, readable in cases:
			named = {"label": match.full_name, "image": match.image}
			expected = named if readable else {"label": "Unknown", "image": None}
			v2_doctype_route = (
				"POST",
				"/api/v2/method/CRM%20Call%20Log/get_call_log",
				{"data": {"name": name}},
			)

			def names_the_match(call: Any, phone_number: Any, match: Any = match) -> dict[str, Any]:
				return {"name": match.name, "full_name": match.full_name, "image": match.image}

			# CRM 16.8's own helper is permission-aware and no longer names a hidden match, so the real native alone
			# cannot show that ACC's filter refuses it. The filter goes over a native that names the match whoever asks
			# (what 16.56 did): the refusal below is then the ACC filter's, and the test is not vacuous.
			with identity_filter_over(
				crm_call_log_doctype,
				"get_call_contact",
				upstream_guard._filtered_call_contact,
				names_the_match,
			) as installed:
				with as_user(sales.user):
					unfiltered = installed.__wrapped__({}, match.phone_nos[0].phone)
				self.assertEqual(unfiltered.get("full_name"), match.full_name, name)
				for method, path, kwargs in (*routes(native, {"name": name}), v2_doctype_route):
					response = http(method, path, headers={**sales.auth, **ACCEPT}, **kwargs)
					self.assertEqual(response.status, 200, (path, response.body))
					self.assertEqual(returned(path, response)[party], expected, (name, path))
					if not readable:
						self.assertNotIn(match.full_name, json.dumps(response.body), (name, path))

	def _make(self, doctype: str, values: dict[str, Any]) -> Any:
		doc = frappe.get_doc({"doctype": doctype, **values}).insert(ignore_permissions=True)
		self.addCleanup(
			_delete_permanently,
			doctype,
			doc.name,
			ignore_permissions=True,
			force=True,
			delete_permanently=True,
		)
		return doc

	def _crm_call_log(self, call_type: str, other_party: str, **values: Any) -> str:
		ours = "+12025550100"
		incoming = call_type == "Incoming"
		return self._make(
			"CRM Call Log",
			{
				"id": f"X11B-{uuid.uuid4().hex[:8]}",
				"type": call_type,
				"status": "Completed",
				"from": other_party if incoming else ours,
				"to": ours if incoming else other_party,
				**values,
			},
		).name

	def _post(self, principal: Principal, method: str, body: dict[str, Any]) -> Any:
		response = http("POST", f"/api/method/{method}", headers={**principal.auth, **ACCEPT}, json_body=body)
		self.assertEqual(response.status, 200, (method, response.body))
		return response

	def test_crm_call_log_list_and_activities_name_only_readable_phone_matches(self) -> None:
		"""A22: the CRM list and a Lead's activity feed share CRM's formatter; another rep's Lead and a hidden Contact
		show as an unmatched number, a readable record is named."""
		# The wrappers keep the native signature and are installed once.
		for module, helper, _build in upstream_guard.IDENTITY_FILTERS:
			installed = getattr(module, helper)
			upstream_guard.install_identity_filters()
			self.assertIs(getattr(module, helper), installed, helper)
			self.assertEqual(inspect.signature(installed), inspect.signature(installed.__wrapped__), helper)
			self.assertFalse(hasattr(installed.__wrapped__, "__wrapped__"), f"{helper} is wrapped twice")
		self.assertIn("ai_call_center.upstream_guard.install_identity_filters", hooks.before_request)

		self.addCleanup(frappe.db.commit)  # runs after the deletes below (reissue_keys commits the fixtures)
		sales = self.residue.user("x11bls", ["Sales User"])
		other_rep = self.residue.user("x11blo", ["Sales User"])
		statuses = frappe.get_all("CRM Lead Status", filters={"type": ["!=", "Lost"]}, limit=1, pluck="name")

		def lead(owner: str, phone: str) -> Any:
			tag = uuid.uuid4().hex[:8]
			return self._make(
				"CRM Lead",
				{
					"first_name": f"X11B-{tag}",
					"image": f"https://example.test/{tag}.png",
					"mobile_no": phone,
					"lead_owner": owner,
					**({"status": statuses[0]} if statuses else {}),
				},
			)

		def contact(phone: str) -> Any:
			tag = uuid.uuid4().hex[:8]
			return self._make(
				"Contact",
				{
					"first_name": f"X11B-{tag}",
					"image": f"https://example.test/{tag}.png",
					"phone_nos": [{"phone": phone, "is_primary_mobile_no": 1}],
				},
			)

		own_phone, other_phone = "+12025550121", "+12025550122"
		shown_phone, hidden_phone = "+12025550133", "+12025550134"
		own, others = lead(sales.user, own_phone), lead(other_rep.user, other_phone)
		shown, hidden = contact(shown_phone), contact(hidden_phone)
		# Unreferenced calls, linked to the caller's own Lead so that Lead's activity feed lists them.
		links = [{"link_doctype": "CRM Lead", "link_name": own.name}]
		unknown = {"label": "Unknown", "image": None}

		def named(label: str, doc: Any) -> dict[str, Any]:
			return {"label": label, "image": doc.image}

		expected = {
			self._crm_call_log("Incoming", other_phone, links=links): ("_caller", unknown),
			self._crm_call_log("Outgoing", hidden_phone, links=links): ("_receiver", unknown),
			self._crm_call_log("Incoming", shown_phone, links=links): (
				"_caller",
				named(shown.full_name, shown),
			),
			self._crm_call_log("Outgoing", own_phone, links=links): ("_receiver", named(own.lead_name, own)),
		}
		self._make("User Permission", {"user": sales.user, "allow": "Contact", "for_value": shown.name})
		reissue_keys(sales)

		with as_user(sales.user):
			self.assertFalse(frappe.has_permission("CRM Lead", ptype="read", doc=others.name))
			self.assertFalse(frappe.has_permission("Contact", ptype="read", doc=hidden.name))

		real_native = crm_call_log_doctype.get_call_contact.__wrapped__

		def names_the_hidden_records(call: Any, phone_number: Any) -> Any:
			# CRM 16.8's helper is permission-aware itself and names neither hidden record, so the real native alone
			# cannot show that ACC's filter refuses them. This native names both whoever asks (what 16.56 did).
			if str(phone_number).endswith(other_phone[-10:]):
				return {"lead": others.name, "full_name": others.lead_name, "image": others.image}
			if str(phone_number).endswith(hidden_phone[-10:]):
				return {"name": hidden.name, "full_name": hidden.full_name, "image": hidden.image}
			return real_native(call, phone_number)

		with identity_filter_over(
			crm_call_log_doctype,
			"get_call_contact",
			upstream_guard._filtered_call_contact,
			names_the_hidden_records,
		) as installed:
			with as_user(sales.user):
				self.assertEqual(installed.__wrapped__({}, other_phone).get("full_name"), others.lead_name)
				self.assertEqual(installed.__wrapped__({}, hidden_phone).get("full_name"), hidden.full_name)
			listing = self._post(
				sales,
				"crm.api.doc.get_data",
				{
					"doctype": "CRM Call Log",
					"filters": {"name": ["in", list(expected)]},
					"order_by": "creation desc",
				},
			)
			feed = self._post(sales, "crm.api.activities.get_activities", {"name": own.name})
		for label, response, calls in (
			("get_data", listing, listing.message["data"]),
			("get_activities", feed, feed.message[1]),
		):
			by_name = {call["name"]: call for call in calls}
			self.assertEqual(set(by_name), set(expected), label)
			for name, (party, identity) in expected.items():
				self.assertEqual(by_name[name][party], identity, (label, name))
			for secret in (others.lead_name, others.image, hidden.full_name, hidden.image):
				self.assertNotIn(secret, json.dumps(response.body), label)

	def test_crm_deal_call_names_the_primary_contact_only_when_the_caller_can_read_it(self) -> None:
		self.addCleanup(frappe.db.commit)  # runs after the deletes below (reissue_keys commits the fixtures)
		sales = self.residue.user("x11bdl", ["Sales User"])
		statuses = frappe.get_all("CRM Deal Status", filters={"type": ["!=", "Lost"]}, limit=1, pluck="name")

		def contact() -> Any:
			tag = uuid.uuid4().hex[:8]
			return self._make(
				"Contact", {"first_name": f"X11B-{tag}", "image": f"https://example.test/{tag}.png"}
			)

		def deal(primary: str) -> Any:
			return self._make(
				"CRM Deal",
				{
					"deal_owner": sales.user,
					"organization_name": f"X11B-Org-{uuid.uuid4().hex[:8]}",
					"contacts": [{"contact": primary, "is_primary": 1}],
					**({"status": statuses[0]} if statuses else {}),
				},
			)

		shown, hidden = contact(), contact()
		shown_deal, hidden_deal = deal(shown.name), deal(hidden.name)
		logs = {
			record.name: self._crm_call_log(
				"Incoming", "+12025550155", reference_doctype="CRM Deal", reference_docname=record.name
			)
			for record in (shown_deal, hidden_deal)
		}
		# Applies to Contact itself only: a Contact permission on every DocType would also hide the Deal.
		self._make(
			"User Permission",
			{
				"user": sales.user,
				"allow": "Contact",
				"for_value": shown.name,
				"apply_to_all_doctypes": 0,
				"applicable_for": "Contact",
			},
		)
		reissue_keys(sales)

		with as_user(sales.user):
			self.assertTrue(frappe.has_permission("CRM Deal", ptype="read", doc=hidden_deal.name))
			self.assertFalse(frappe.has_permission("Contact", ptype="read", doc=hidden.name))
			native = crm_call_log_doctype.get_reference_contact.__wrapped__("CRM Deal", hidden_deal.name)
			self.assertEqual(native["full_name"], hidden.full_name)

		own_fields = frappe.db.get_value(
			"CRM Deal", hidden_deal.name, ["lead_name", "organization", "organization_name"], as_dict=True
		)
		fallback = own_fields.lead_name or own_fields.organization or own_fields.organization_name
		cases = (
			(shown_deal, {"label": shown.full_name, "image": shown.image}),
			(hidden_deal, {"label": fallback, "image": None}),
		)
		for record, identity in cases:
			log = logs[record.name]
			listing = self._post(
				sales,
				"crm.api.doc.get_data",
				{"doctype": "CRM Call Log", "filters": {"name": log}, "order_by": "creation desc"},
			)
			single = self._post(
				sales, "crm.fcrm.doctype.crm_call_log.crm_call_log.get_call_log", {"name": log}
			)
			feed = self._post(sales, "crm.api.activities.get_activities", {"name": record.name})
			for label, call in (
				("get_data", listing.message["data"][0]),
				("get_call_log", single.message),
				("get_activities", next(call for call in feed.message[1] if call["name"] == log)),
			):
				self.assertEqual(call["_caller"], identity, (label, record.name))

	def test_telephony_call_log_links_and_names_a_contact_only_for_a_permitted_caller(self) -> None:
		"""F-1, F-3: create_call_log links a Contact only for a Sales User that can read it (TP Agent alone: no link);
		get_call_log names a Contact only to a caller that can read it, and returns the stored link rows unchanged."""
		self.addCleanup(frappe.db.commit)  # runs after the deletes below (reissue_keys commits the fixtures)
		agent = self.residue.user("x11btlt", ["TP Agent"])
		sales = self.residue.user("x11btls", ["Sales User", "TP Agent"])

		def contact(phone: str) -> Any:
			tag = uuid.uuid4().hex[:8]
			return self._make(
				"Contact",
				{
					"first_name": f"X11B-{tag}",
					"image": f"https://example.test/{tag}.png",
					"phone_nos": [{"phone": phone, "is_primary_phone": 1}],
				},
			)

		shown_phone, hidden_phone = "5550177301", "5550177402"
		shown, hidden = contact(shown_phone), contact(hidden_phone)
		self._make("User Permission", {"user": sales.user, "allow": "Contact", "for_value": shown.name})
		reissue_keys(sales)

		def contact_links(call_log: str) -> list[str]:
			frappe.db.commit()  # a new snapshot, so the request's rows are visible
			filters = {"parenttype": "TP Call Log", "parent": call_log, "link_doctype": "Contact"}
			return frappe.get_all("Dynamic Link", filters=filters, pluck="link_name")

		def create(principal: Principal, phone: str) -> tuple[str, Any]:
			call_id = f"X11B-{uuid.uuid4().hex[:8]}"
			self.addCleanup(
				_delete_permanently,
				"TP Call Log",
				call_id,
				ignore_permissions=True,
				force=True,
				delete_permanently=True,
			)
			response = self._post(
				principal,
				"telephony.api.create_call_log",
				{
					"id": call_id,
					"telephony_medium": "Manual",
					"from_number": phone,
					"to_number": "5550100",
					"duration": 0,
					"status": "Completed",
					"call_type": "Incoming",
					"caller": None,
					"receiver": principal.user,
					"links": [],
				},
			)
			return call_id, response

		def linked(message: dict[str, Any]) -> list[str]:
			return [
				row["link_name"] for row in message.get("links") or [] if row["link_doctype"] == "Contact"
			]

		# A log linked by the system (Administrator, as an integration would): the read side must filter it too.
		system_log = f"X11B-{uuid.uuid4().hex[:8]}"
		self.addCleanup(
			_delete_permanently,
			"TP Call Log",
			system_log,
			ignore_permissions=True,
			force=True,
			delete_permanently=True,
		)
		telephony_api.create_call_log(
			system_log, "Manual", shown_phone, "5550100", 0, "Completed", "Incoming", None, None, []
		)
		self.assertEqual(contact_links(system_log), [shown.name], "Administrator keeps the native link")

		cases = (
			(agent, shown, shown_phone, False),
			(sales, hidden, hidden_phone, False),
			(sales, shown, shown_phone, True),
		)
		for principal, match, phone, permitted in cases:
			label = (principal.user, phone)
			call_id, created = create(principal, phone)
			expected_links = [match.name] if permitted else []
			self.assertEqual(linked(created.message), expected_links, label)
			self.assertEqual(contact_links(call_id), expected_links, label)
			read = self._post(principal, "telephony.api.get_call_log", {"name": call_id})
			identity = (
				{"label": match.full_name, "image": match.image}
				if permitted
				else {"label": "Unknown", "image": None}
			)
			self.assertEqual(read.message["_caller"], identity, label)
			self.assertEqual(linked(read.message), expected_links, label)
			if not permitted:
				for response in (created, read):
					self.assertNotIn(match.full_name, json.dumps(response.body), label)

		read = self._post(agent, "telephony.api.get_call_log", {"name": system_log})
		self.assertEqual(read.message["_caller"], {"label": "Unknown", "image": None})
		# The stored link row is returned as it is (Helpdesk's editor saves `links` back); the name and image are not.
		self.assertEqual(linked(read.message), [shown.name])
		self.assertNotIn(shown.image, json.dumps(read.body))

	def test_telephony_get_call_log_names_with_contact_read_and_keeps_stored_links(self) -> None:
		"""Helpdesk's rule for naming (read on the Contact, no Sales role), and no stored link row dropped: an Agent that
		reads one Contact sees that name and not the other, and Helpdesk's editor round trip (`get_call_log`, then
		`frappe.client.set_value` with the returned `links`) leaves both stored Contact rows in place."""
		self.addCleanup(frappe.db.commit)  # runs after the deletes below (reissue_keys commits the fixtures)
		agent = self.residue.user("x11btlh", ["Agent", "TP Agent"])

		def contact(phone: str) -> Any:
			tag = uuid.uuid4().hex[:8]
			return self._make(
				"Contact",
				{
					"first_name": f"X11B-{tag}",
					"image": f"https://example.test/{tag}.png",
					"phone_nos": [{"phone": phone, "is_primary_phone": 1}],
				},
			)

		shown_phone, hidden_phone = "5550177511", "5550177612"
		shown, hidden = contact(shown_phone), contact(hidden_phone)
		self._make("User Permission", {"user": agent.user, "allow": "Contact", "for_value": shown.name})
		reissue_keys(agent)
		with as_user(agent.user):
			self.assertTrue(frappe.has_permission("Contact", ptype="read", doc=shown.name))
			self.assertFalse(frappe.has_permission("Contact", ptype="read", doc=hidden.name))

		def call_log(phone: str, *contacts: Any) -> str:
			return self._make(
				"TP Call Log",
				{
					"id": f"X11B-{uuid.uuid4().hex[:8]}",
					"type": "Incoming",
					"status": "Completed",
					"from": phone,
					"to": "5550100",
					"links": [{"link_doctype": "Contact", "link_name": c.name} for c in contacts],
				},
			).name

		def contact_links(name: str) -> set[str]:
			frappe.db.commit()  # a new snapshot, so the request's rows are visible
			filters = {"parenttype": "TP Call Log", "parent": name, "link_doctype": "Contact"}
			return set(frappe.get_all("Dynamic Link", filters=filters, pluck="link_name"))

		shown_log = call_log(shown_phone, shown, hidden)
		hidden_log = call_log(hidden_phone, hidden, shown)
		frappe.db.commit()

		named = self._post(agent, "telephony.api.get_call_log", {"name": shown_log})
		self.assertEqual(named.message["_caller"], {"label": shown.full_name, "image": shown.image})
		unnamed = self._post(agent, "telephony.api.get_call_log", {"name": hidden_log})
		self.assertEqual(unnamed.message["_caller"], {"label": "Unknown", "image": None})
		self.assertNotIn(hidden.image, json.dumps(unnamed.body))
		for read, log in ((named, shown_log), (unnamed, hidden_log)):
			stored = {row["link_name"] for row in read.message["links"] if row["link_doctype"] == "Contact"}
			self.assertEqual(stored, {shown.name, hidden.name}, log)

		# Helpdesk's call-log editor: load through get_call_log, save `links` back through set_value.
		for read, log in ((named, shown_log), (unnamed, hidden_log)):
			saved = self._post(
				agent,
				"frappe.client.set_value",
				{
					"doctype": "TP Call Log",
					"name": log,
					"fieldname": {"status": "Completed", "links": read.message["links"]},
				},
			)
			self.assertEqual(saved.status, 200, saved.body)
			self.assertEqual(contact_links(log), {shown.name, hidden.name}, log)

	def test_helpdesk_call_logs_name_and_link_only_readable_contacts(self) -> None:
		"""Helpdesk's call-log list and a ticket's calls: an Agent sees a Contact they can read, and neither the name nor
		the link row of one they cannot."""
		self.addCleanup(frappe.db.commit)
		tickets = TicketResidue(self.residue)
		self.addCleanup(tickets.cleanup)
		self.addCleanup(frappe.db.commit)  # commits the deletes below before TicketResidue rolls back
		agent = self.residue.user("x11bhd", ["Agent", "TP Agent"])

		def contact(phone: str) -> Any:
			tag = uuid.uuid4().hex[:8]
			return self._make(
				"Contact",
				{
					"first_name": f"X11B-{tag}",
					"image": f"https://example.test/{tag}.png",
					"phone_nos": [{"phone": phone, "is_primary_phone": 1}],
				},
			)

		shown_phone, hidden_phone = "5550188501", "5550188602"
		shown, hidden = contact(shown_phone), contact(hidden_phone)
		ticket = tickets.ticket(contact=shown.name)

		def call_log(call_type: str, phone: str, match: Any) -> str:
			call_id = f"X11B-{uuid.uuid4().hex[:8]}"
			incoming = call_type == "Incoming"
			return self._make(
				"TP Call Log",
				{
					"id": call_id,
					"type": call_type,
					"status": "Completed",
					"from": phone if incoming else "5550100",
					"to": "5550100" if incoming else phone,
					"links": [
						{"link_doctype": "HD Ticket", "link_name": ticket},
						{"link_doctype": "Contact", "link_name": match.name},
					],
				},
			).name

		# call log -> (the party that is the other end, the matched Contact, whether the Agent may read it)
		cases = {
			call_log("Incoming", shown_phone, shown): ("_caller", shown, True),
			call_log("Incoming", hidden_phone, hidden): ("_caller", hidden, False),
			call_log("Outgoing", hidden_phone, hidden): ("_receiver", hidden, False),
		}
		self._make("User Permission", {"user": agent.user, "allow": "Contact", "for_value": shown.name})
		reissue_keys(agent)

		with as_user(agent.user):
			self.assertTrue(frappe.has_permission("Contact", ptype="read", doc=shown.name))
			self.assertFalse(frappe.has_permission("Contact", ptype="read", doc=hidden.name))
			self.assertTrue(frappe.has_permission("HD Ticket", ptype="read", doc=ticket))
			native = helpdesk_utils.get_contact_by_phone_number.__wrapped__(hidden_phone)
			self.assertEqual(native.get("name"), hidden.name, "the unwrapped lookup finds the hidden Contact")

		listing = self._post(
			agent,
			"helpdesk.api.doc.get_list_data",
			{
				"doctype": "TP Call Log",
				"filters": {"name": ["in", list(cases)]},
				"rows": ["name", "type", "from", "to", "duration", "caller", "receiver"],
			},
		)
		feed = self._post(agent, "helpdesk.api.timeline.get_ticket_calls", {"ticket": ticket})
		for label, response, calls in (
			("get_list_data", listing, listing.message["data"]),
			("get_ticket_calls", feed, feed.message),
		):
			by_name = {call["name"]: call for call in calls}
			self.assertEqual(set(by_name), set(cases), label)
			for name, (party, match, readable) in cases.items():
				identity = (
					{"label": match.full_name, "image": match.image}
					if readable
					else {"label": "Unknown", "image": None}
				)
				self.assertEqual(by_name[name][party], identity, (label, name))
			for secret in (hidden.full_name, hidden.image):
				self.assertNotIn(secret, json.dumps(response.body), label)
		# The ticket's calls carry link rows: only the unreadable Contact's row is dropped.
		for call in feed.message:
			_party, match, readable = cases[call["name"]]
			expected = {("HD Ticket", ticket)} | ({("Contact", match.name)} if readable else set())
			found = {(row["link_doctype"], str(row["link_name"])) for row in call["links"]}
			self.assertEqual(found, expected, call["name"])

	def test_sidebar_and_dock_unmark_refuse_non_workspace_managers_before_the_native(self) -> None:
		refused = (
			self.residue.user("x11bsa", ["Sales User"]),
			self.residue.user("x11bsh", ["Agent"]),
			self.residue.user("x11bsn", ["AI Team Supervisor"]),
		)
		allowed = (
			self.residue.user("x11bwm", ["Workspace Manager"]),
			self.residue.user("x11bsy", ["System Manager"]),
		)
		gate_calls: list[str] = []

		def reached_developer_mode_check(module: str) -> None:
			"""Stands in for the native developer-mode check; raising stops the native before it writes anything."""
			gate_calls.append(module)
			raise frappe.ValidationError("reached the native developer-mode check")

		cases = (
			(RESET_SIDEBAR, {"module": "X11B"}),
			(SIDEBAR_UNMARK, {"sidebar": "X11B-SIDEBAR"}),
			(DOCK_UNMARK, {"app": "frappe"}),
		)
		with patch.object(
			frappe_sidebar, "check_developer_mode", lambda: reached_developer_mode_check("sidebar")
		):
			with patch.object(
				frappe_dock, "check_developer_mode", lambda: reached_developer_mode_check("dock")
			):
				for principal in refused:
					for native, payload in cases:
						for method, path, kwargs in routes(native, payload):
							response = http(method, path, headers={**principal.auth, **ACCEPT}, **kwargs)
							label = (principal.user, native, path)
							self.assertEqual(response.status, 403, (label, response.body))
							self.assertEqual(
								error_type(response.body), "PermissionError", (label, response.body)
							)
				self.assertEqual(gate_calls, [], "a native ran for a refused caller")
				for principal in allowed:
					for native, payload in cases:
						for method, path, kwargs in routes(native, payload):
							response = http(method, path, headers={**principal.auth, **ACCEPT}, **kwargs)
							label = (principal.user, native, path)
							# The role check passed, so the native ran up to its developer-mode check and stopped there.
							self.assertEqual(
								error_type(response.body), "ValidationError", (label, response.body)
							)
				expected_calls = len(allowed) * sum(len(routes(n, p)) for n, p in cases)
				self.assertEqual(len(gate_calls), expected_calls, gate_calls)
