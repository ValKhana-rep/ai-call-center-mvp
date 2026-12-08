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

import ast
import json
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import frappe
from frappe.desk.form import assign_to
from frappe.desk.page.setup_wizard import setup_wizard
from telephony.twilio import api as telephony_twilio_api

from ai_call_center import boundary, hooks, setup_guard, upload_guard, upstream_guard
from ai_call_center.tests.support import error_type, http, unique
from ai_call_center.tests.test_boundary import BoundaryTestCase
from ai_call_center.tests.test_nod_mcp_allowlist import NodMcpCase, call_method
from ai_call_center.tests.test_setup_wizard_guard import ACCEPT, returned

SETUP_WIZARD = setup_wizard.__name__
# Desk metadata natives behind desk_guard overrides: the upload handler would run them unguarded (they read the request's
# form, ``frappe.local.form_dict``), so the upload routes refuse them outright, for every caller.
ASSIGN_ADD = "frappe.desk.form.assign_to.add"
ASSIGN_MULTIPLE = "frappe.desk.form.assign_to.add_multiple"
DESK_ALIAS_MODULE = (
	"ai_call_center.tests.upload_guard_desk_alias"  # holds a re-export of the native assign_to.add
)
SETUP_NAMES = ("setup_complete", "initialize_system_settings_and_user", "load_messages", "load_user_details")
FETCH = "telephony.twilio.api.fetch_applications"
FETCH_WRAPPER = "ai_call_center.upstream_guard.fetch_applications"
UPLOAD_NAMES = (
	"upload_file",
	"frappe.handler.upload_file",
	"frappe.api.v2.upload_file",
	"helpdesk.extends.data_import.upload_file",
)
BULK_INSERT = (
	"/api/method/helpdesk.extends.data_import.bulk_insert"  # no role check; calls upload_file() in-process
)
REEXPORT_MODULES = ("frappe.handler", "frappe.api.v2")
V2_STATIC = "/api/v2/method/upload_file"
ALIAS_MODULE = "ai_call_center.tests.upload_guard_alias_probe"
# Under the installed ``frappe`` app, so ``frappe.get_attr`` resolves it (from sys.modules), and outside ``ai_call_center``,
# so boundary.classify does not treat a call of it as an AI endpoint (a plain stand-in for a method field).
PROBE_MODULE = "frappe.upload_guard_text_probe"
BULK_KEY = "helpdesk.extends.data_import.bulk_insert"
BULK_INSERT_V2 = "/api/v2/method/helpdesk.extends.data_import.bulk_insert"


def standin(native: str, calls: list[str], *, stop: bool = False) -> Callable[[], dict[str, str]]:
	"""An inert, whitelisted zero-argument stand-in for ``native`` (``upload_file`` calls its target with no arguments).

	Its module and qualified name are those of ``native``, so a guard that matches by function identity sees the same
	name the upload route would. It records that it ran and returns a marker. With ``stop`` it raises a ValidationError
	(417) instead: for ``bulk_insert``, which would otherwise fail on the returned dict with a 500 whose Error Log
	snapshot stays queued in Redis (CI residue)."""
	module, _, name = native.rpartition(".")

	def stand_in() -> dict[str, str]:
		calls.append(native)
		if stop:
			raise frappe.ValidationError("stand-in reached")
		return {"stub": native}

	fn = frappe.whitelist(methods=["POST"])(stand_in)
	fn.__module__ = module
	fn.__name__ = fn.__qualname__ = name
	return fn


def module_level_reexports(path: Path, modules: tuple[str, ...], name: str) -> list[str]:
	"""Names bound at module level to the native function ``name``: ``from <modules> import name`` (``as`` alias honoured)
	and ``alias = <module>.name``. Function-local imports bind no module attribute, so they are not re-exports (frappe's
	own tests import the handler inside test methods)."""
	tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
	bound: list[str] = []
	for node in tree.body:
		if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module in modules:
			bound += [alias.asname or alias.name for alias in node.names if alias.name == name]
		elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Attribute):
			if node.value.attr == name:
				bound += [t.id for t in node.targets if isinstance(t, ast.Name)]
	return bound


def module_name(path: Path, package: Path) -> str:
	parts = list(path.relative_to(package.parent).with_suffix("").parts)
	if parts[-1] == "__init__":
		parts = parts[:-1]
	return ".".join(parts)


def installed_app_reexports(
	modules: tuple[str, ...] = REEXPORT_MODULES, name: str = "upload_file"
) -> set[str]:
	"""Every dotted name, across the installed apps' Python packages, that is a module-level re-export of the native
	function ``name`` imported from ``modules`` (the static scan: a module need not be loaded for its re-export to be
	found). No module is skipped; the guard's own module is scanned too, and it binds no re-export (both natives are held
	in closures)."""
	found: set[str] = set()
	for app in frappe.get_installed_apps():
		package = Path(frappe.get_app_path(app))
		for path in package.rglob("*.py"):
			if name not in path.read_text(encoding="utf-8", errors="replace"):
				continue
			module = module_name(path, package)
			found.update(f"{module}.{alias}" for alias in module_level_reexports(path, modules, name))
	return found


UPLOAD_SPELLINGS = frozenset(
	{"frappe.handler.upload_file", "frappe.api.v2.upload_file", "handler.upload_file", "v2.upload_file"}
)


class UploadCallSites(ast.NodeVisitor):
	"""Calls of the native upload handler: a name bound to it (an import of ``frappe.handler`` or ``frappe.api.v2``, at
	any scope), or an attribute spelling of it. For each call whose innermost enclosing function is whitelisted, its
	dotted name (module plus qualified name) and line. A call in a function that is not whitelisted is not a route."""

	def __init__(self, module: str, bound: set[str]) -> None:
		self.module = module
		self.bound = bound
		self.scopes: list[ast.AST] = []
		self.callers: list[tuple[str, int]] = []

	def _scope(self, node: ast.AST) -> None:
		self.scopes.append(node)
		self.generic_visit(node)
		self.scopes.pop()

	visit_ClassDef = _scope
	visit_FunctionDef = _scope
	visit_AsyncFunctionDef = _scope

	def visit_Call(self, node: ast.Call) -> None:
		named = isinstance(node.func, ast.Name) and node.func.id in self.bound
		if named or ast.unparse(node.func) in UPLOAD_SPELLINGS:
			functions = [
				i
				for i, scope in enumerate(self.scopes)
				if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef))
			]
			if functions:
				index = functions[-1]
				decorators = self.scopes[index].decorator_list  # type: ignore[attr-defined]
				if any("whitelist" in ast.unparse(d) for d in decorators):
					qualname = ".".join(scope.name for scope in self.scopes[: index + 1])  # type: ignore[attr-defined]
					self.callers.append((f"{self.module}.{qualname}", node.lineno))
		self.generic_visit(node)


def upload_bindings(tree: ast.AST, module: str) -> set[str]:
	bound = {"upload_file"} if module in REEXPORT_MODULES else set()
	for node in ast.walk(tree):
		if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module in REEXPORT_MODULES:
			bound.update(alias.asname or alias.name for alias in node.names if alias.name == "upload_file")
	return bound


def installed_app_upload_callers() -> dict[str, list[str]]:
	"""Whitelisted functions of the installed apps that call the native upload handler in-process: dotted name -> sites."""
	callers: dict[str, list[str]] = {}
	for app in frappe.get_installed_apps():
		package = Path(frappe.get_app_path(app))
		for path in package.rglob("*.py"):
			text = path.read_text(encoding="utf-8", errors="replace")
			if "upload_file" not in text:
				continue
			tree = ast.parse(text, filename=str(path))
			module = module_name(path, package)
			visitor = UploadCallSites(module, upload_bindings(tree, module))
			visitor.visit(tree)
			for dotted, line in visitor.callers:
				callers.setdefault(dotted, []).append(f"{path}:{line}")
	return callers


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
		sys.modules.pop(PROBE_MODULE, None)
		sys.modules.pop(DESK_ALIAS_MODULE, None)
		super().tearDown()

	def desk_target(self) -> str:
		"""A committed public Note to name as the target of a Desk write, removed by ``Residue.cleanup`` (title prefix).
		Not an audited DocType, so a refused request writes no ``AI Action Log`` row that would outlive the test."""
		note = frappe.get_doc({"doctype": "Note", "title": unique("upload_desk"), "public": 1}).insert(
			ignore_permissions=True
		)
		frappe.db.commit()  # the request threads read it on their own connections
		return str(note.name)

	def desk_form(self, note: str, user: str) -> dict[str, str]:
		"""The form ``assign_to.add`` reads from ``frappe.local.form_dict`` (no arguments are passed by the upload handler)."""
		return {
			"doctype": "Note",
			"name": note,
			"assign_to": json.dumps([user]),
			"description": "upload route",
		}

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
		self.assertEqual(frappe.override_whitelisted_method(BULK_KEY), upload_guard.BULK_INSERT_TARGET)
		self.assertEqual(hooks.override_whitelisted_methods[BULK_KEY], upload_guard.BULK_INSERT_TARGET)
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

	def test_v2_static_route_refuses_guarded_methods_with_and_without_trailing_slash(self) -> None:
		"""``/api/v2/method/upload_file`` is a static route of ``frappe.api.v2`` (no override map): the auth hook refuses
		it for every caller that does not meet the target's guard, with or without a trailing slash, and runs nothing."""
		sales = self.residue.user("upgv2s", ["Sales Manager"])
		website = self.residue.user("upgv2w", [])
		for path in (V2_STATIC, V2_STATIC + "/"):
			for native, _role in guarded_natives():
				for principal in (
					sales,
					website,
				):  # neither is Administrator; Sales Manager is no System Manager
					calls: list[str] = []
					module = telephony_twilio_api if native == FETCH else setup_wizard
					attr = native.rpartition(".")[2]
					with patch.object(module, attr, standin(native, calls)):
						response = http(
							"POST", path, headers={**principal.auth, **ACCEPT}, data={"method": native}
						)
					self.assert_refused((principal.user, path, native), response, calls)

	def test_v2_static_route_reaches_authorized_targets_and_unguarded_methods(self) -> None:
		"""Controls for the static route: Administrator (and System Manager for Telephony's list) reach the target, and
		an unguarded whitelisted method runs for a website user, with and without a trailing slash."""
		system = self.residue.user("upgv2-sys", ["System Manager"])
		website = self.residue.user("upgv2-web", [])
		for path in (V2_STATIC, V2_STATIC + "/"):
			for native, role in guarded_natives():
				callers = [("administrator", self.admin_auth())]
				if role == "system_manager":
					callers.append(("system manager", system.auth))
				for label, headers in callers:
					calls: list[str] = []
					module = telephony_twilio_api if native == FETCH else setup_wizard
					attr = native.rpartition(".")[2]
					with patch.object(module, attr, standin(native, calls)):
						response = http("POST", path, headers={**headers, **ACCEPT}, data={"method": native})
					self.assertEqual(response.status, 200, (label, path, native, response.body))
					self.assertEqual(calls, [native], (label, path, native))
			response = http("POST", path, headers={**website.auth, **ACCEPT}, data={"method": "frappe.ping"})
			self.assertEqual(response.status, 200, (path, response.body))
			self.assertEqual(returned(path, response), "pong", path)

	def test_guest_with_uploads_disallowed_is_handed_to_the_native_handler_without_resolving(self) -> None:
		"""A Guest whose ``method`` is not a table name, on a site with guest uploads off: the guard does not resolve it
		(no ``get_attr``) and the native handler refuses the Guest."""
		original = frappe.get_system_settings

		def settings(key: str, *args: Any, **kwargs: Any) -> Any:
			if key == upload_guard.GUEST_UPLOADS_SETTING:
				return 0
			return original(key, *args, **kwargs)

		with patch.object(frappe, "get_system_settings", side_effect=settings):
			with patch.object(frappe, "get_attr", wraps=frappe.get_attr) as get_attr:
				for path in ("/api/method/upload_file", V2_STATIC):
					response = http("POST", path, data={"method": "frappe.ping"})
					self.assertIn(response.status, (401, 403), (path, response.body))
					self.assertNotIn(upload_guard.REFUSED, json.dumps(response.body), path)
		resolved = [c.args[0] for c in get_attr.call_args_list if c.args]
		self.assertNotIn("frappe.ping", resolved)

	def test_wrappers_are_registered_under_their_owner_module(self) -> None:
		"""``guard_method`` sets the wrapper's ``__module__`` to the owner, so Frappe registers the dotted name the
		override map and the upload guard use (not ``ai_call_center.setup_guard.<name>`` for Telephony's list)."""
		for name in (
			"setup_complete",
			"initialize_system_settings_and_user",
			"load_messages",
			"load_user_details",
		):
			fn = getattr(setup_guard, name)
			self.assertEqual(fn.__module__, "ai_call_center.setup_guard", name)
			self.assertIn(fn, frappe.whitelisted, name)
		fetch = upstream_guard.fetch_applications
		self.assertEqual(fetch.__module__, "ai_call_center.upstream_guard")
		self.assertEqual(
			f"{fetch.__module__}.{fetch.__qualname__}", "ai_call_center.upstream_guard.fetch_applications"
		)
		self.assertIn(fetch, frappe.whitelisted)
		self.assertEqual(
			boundary.classify("/api/method/ai_call_center.upstream_guard.fetch_applications", {}), None
		)

	def test_every_module_attribute_naming_the_native_upload_handler_is_overridden(self) -> None:
		"""Every module attribute, in any loaded module, that is the native upload handler or the native Helpdesk
		``bulk_insert`` is an override key, and no ai_call_center module holds either: a dotted name that resolves to a
		native is a route to it, because ``frappe.get_attr`` (the upload handler's lookup) does not consult the override
		map. A new alias fails here until it is added to OVERRIDE_KEYS (or BULK_INSERT_KEY). The guard's own module is
		scanned too. This scans loaded modules only; the static scan below covers the installed apps' re-exports."""
		from helpdesk.extends import data_import

		natives = {
			"upload_file": (
				frappe.handler.upload_file,
				(*upload_guard.OVERRIDE_KEYS,),
				upload_guard.OVERRIDE_TARGET,
			),
			"bulk_insert": (
				data_import.bulk_insert,
				(upload_guard.BULK_INSERT_KEY,),
				upload_guard.BULK_INSERT_TARGET,
			),
		}
		found: dict[str, set[str]] = {label: set() for label in natives}
		for module_name_, module in list(sys.modules.items()):
			namespace = getattr(module, "__dict__", None)
			if not isinstance(namespace, dict):
				continue
			for attr, value in list(namespace.items()):
				for label, (native, _keys, _target) in natives.items():
					if value is native:
						found[label].add(f"{module_name_}.{attr}")
		self.assertIn("frappe.handler.upload_file", found["upload_file"])
		self.assertIn("frappe.api.v2.upload_file", found["upload_file"])
		self.assertIn(upload_guard.BULK_INSERT_KEY, found["bulk_insert"])  # the native's own module
		for label, (_native, keys, target) in natives.items():
			self.assertEqual(
				sorted(d for d in found[label] if d.startswith("ai_call_center.")),
				[],
				f"an ai_call_center module holds the native {label}",
			)
			for dotted in sorted(found[label]):
				self.assertIn(dotted, keys, dotted)
				self.assertEqual(frappe.override_whitelisted_method(dotted), target, dotted)

	def test_static_scan_pins_every_module_level_reexport_of_the_native_handler(self) -> None:
		"""Every module-level re-export of ``frappe.handler.upload_file`` in an installed app is an override key, so a
		re-export that the override map does not name fails here (Helpdesk's ``data_import`` is one, and it is not loaded
		by the test suite, which is why the ``sys.modules`` scan above cannot see it)."""
		found = installed_app_reexports()
		self.assertIn("frappe.api.v2.upload_file", found)
		self.assertIn("helpdesk.extends.data_import.upload_file", found)
		for dotted in sorted(found):
			self.assertIn(dotted, upload_guard.OVERRIDE_KEYS, dotted)
			self.assertEqual(frappe.override_whitelisted_method(dotted), upload_guard.OVERRIDE_TARGET, dotted)

	def test_static_scan_pins_every_module_level_reexport_of_the_native_bulk_insert(self) -> None:
		"""The same static scan for Helpdesk's native ``bulk_insert``: a module-level re-export of it in an installed app
		must be the override key (BULK_INSERT_KEY), so the upload guard's wrapper covers that name too. The native is
		defined in ``helpdesk.extends.data_import`` itself (not a re-export), so the scan finds only other modules' imports."""
		found = installed_app_reexports(("helpdesk.extends.data_import",), "bulk_insert")
		overrides = frappe.get_hooks("override_whitelisted_methods", app_name="ai_call_center")
		self.assertIn(upload_guard.BULK_INSERT_KEY, overrides)
		for dotted in sorted(found):
			self.assertIn(dotted, overrides, dotted)
			self.assertEqual(
				frappe.override_whitelisted_method(dotted), upload_guard.BULK_INSERT_TARGET, dotted
			)

	def test_bulk_insert_refuses_a_guarded_method_for_callers_without_the_guard(self) -> None:
		"""``bulk_insert`` has no role check and calls ``upload_file()`` in-process with the request's form. The
		route-independent check refuses a guarded ``method`` before ``bulk_insert`` runs, so the target never runs."""
		sales = self.residue.user("upgbulk", ["Sales Manager"])
		system = self.residue.user("upgbulk-sys", ["System Manager"])
		for native, role in guarded_natives():
			callers = (sales,) if role == "system_manager" else (system, sales)
			for principal in callers:
				calls: list[str] = []
				module = telephony_twilio_api if native == FETCH else setup_wizard
				attr = native.rpartition(".")[2]
				with patch.object(module, attr, standin(native, calls)):
					response = http(
						"POST",
						BULK_INSERT,
						headers={**principal.auth, **ACCEPT},
						data={"target_doctype": "ToDo", "method": native},
					)
				self.assert_refused((principal.user, native), response, calls)

	def test_bulk_insert_passes_the_check_for_an_authorised_caller(self) -> None:
		"""The same route for an authorised caller: the guard lets the request through, so the native handler resolves the
		target (no file is sent, so the upload handler goes straight to the ``method`` branch). The stand-in stops the request
		there (417); the assertions are that the guard did not refuse and the target ran."""
		system = self.residue.user("upgbulk-ok", ["System Manager"])
		for native, role in guarded_natives():
			callers = [("administrator", self.admin_auth())]
			if role == "system_manager":
				callers.append(("system manager", system.auth))
			for label, headers in callers:
				calls: list[str] = []
				module = telephony_twilio_api if native == FETCH else setup_wizard
				attr = native.rpartition(".")[2]
				with patch.object(module, attr, standin(native, calls, stop=True)):
					response = http(
						"POST",
						BULK_INSERT,
						headers={**headers, **ACCEPT},
						data={"target_doctype": "ToDo", "method": native},
					)
				who = (label, native)
				self.assertEqual(response.status, 417, (who, response.body))
				self.assertNotIn(upload_guard.REFUSED, json.dumps(response.body), who)
				self.assertEqual(calls, [native], who)

	def test_bulk_insert_is_overridden_and_keeps_the_native_whitelist(self) -> None:
		"""Helpdesk's ``bulk_insert`` override is a whitelisted wrapper with the native function's guest access and HTTP
		methods, so the override changes only who is refused, never who may call it."""
		from helpdesk.extends import data_import

		native = data_import.bulk_insert
		wrapper = frappe.get_attr(upload_guard.BULK_INSERT_TARGET)
		self.assertIn(wrapper, frappe.whitelisted)
		self.assertIsNot(wrapper, native)
		self.assertEqual(
			frappe.allowed_http_methods_for_whitelisted_func.get(wrapper),
			frappe.allowed_http_methods_for_whitelisted_func.get(native),
		)
		self.assertEqual(wrapper in frappe.guest_methods, native in frappe.guest_methods)

	def test_bulk_insert_refuses_a_guarded_method_on_the_rest_routes(self) -> None:
		"""The bulk_insert override refuses a guarded ``method`` on both REST spellings, before the native function runs."""
		sales = self.residue.user("upgbulk-rest", ["Sales Manager"])
		for path in (BULK_INSERT, BULK_INSERT_V2):
			for native, _role in guarded_natives():
				calls: list[str] = []
				module = telephony_twilio_api if native == FETCH else setup_wizard
				attr = native.rpartition(".")[2]
				with patch.object(module, attr, standin(native, calls)):
					response = http(
						"POST",
						path,
						headers={**sales.auth, **ACCEPT},
						data={"target_doctype": "ToDo", "method": native},
					)
				self.assert_refused((path, native), response, calls)

	def test_no_dotted_name_under_the_guard_module_resolves_to_the_native_handler(self) -> None:
		"""The native handler is captured in a closure, not bound to a module attribute: the dotted name that used to hold
		it (``_NATIVE_UPLOAD_FILE``) names nothing. Naming it as the upload ``method`` is refused for every logged-in
		caller (the name does not resolve, so it fails closed), and naming it as the route is not a successful call."""
		self.assertFalse(hasattr(upload_guard, "_NATIVE_UPLOAD_FILE"))
		name = f"{upload_guard.UPLOAD_GUARD_PREFIX}_NATIVE_UPLOAD_FILE"
		system = self.residue.user("upgnat-sys", ["System Manager"])
		website = self.residue.user("upgnat-web", [])
		for label, headers in (
			("administrator", self.admin_auth()),
			("system manager", system.auth),
			("website", website.auth),
		):
			response = http(
				"POST", "/api/method/upload_file", headers={**headers, **ACCEPT}, data={"method": name}
			)
			self.assert_refused((label, "method", name), response, [])
			response = http("POST", f"/api/method/{name}", headers={**headers, **ACCEPT})
			self.assertNotEqual(response.status, 200, (label, response.body))

	def test_a_text_method_field_of_an_ordinary_method_is_not_refused(self) -> None:
		"""The route-independent check is gone: an ordinary whitelisted method with a text ``method`` field (as
		``make_access_log`` stores the HTTP method) that names a guarded target runs. Only the upload routes refuse it."""
		calls: list[str | None] = []

		def record_method(method: str | None = None) -> dict[str, str | None]:
			calls.append(method)
			return {"method": method}

		probe = ModuleType(PROBE_MODULE)
		probe.record_method = frappe.whitelist(methods=["POST"])(record_method)  # type: ignore[attr-defined]
		sys.modules[PROBE_MODULE] = probe
		website = self.residue.user("upgtext", [])
		guarded = f"{SETUP_WIZARD}.setup_complete"
		path = f"/api/method/{PROBE_MODULE}.record_method"
		response = http("POST", path, headers={**website.auth, **ACCEPT}, data={"method": guarded})
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(returned(path, response), {"method": guarded})
		self.assertEqual(calls, [guarded])

	def test_in_process_callers_of_the_upload_handler_are_overridden(self) -> None:
		"""A whitelisted function of an installed app that calls the native upload handler in-process has no override on
		that path, so it must be in the override map (its own dispatch is then guarded). Today: Helpdesk's bulk_insert
		only. A new caller fails here until it is wrapped (or the scan is updated on purpose)."""
		callers = installed_app_upload_callers()
		overrides = frappe.get_hooks("override_whitelisted_methods", app_name="ai_call_center")
		self.assertIn(BULK_KEY, callers, "the scan must find Helpdesk's in-process call of upload_file")
		for dotted, sites in sorted(callers.items()):
			self.assertIn(dotted, overrides, (dotted, sites))

	def test_run_doc_method_restore_defaults_is_not_refused_by_the_method_check(self) -> None:
		"""``run_doc_method`` also carries a ``method`` form value, a doc-method name. The route-independent check does not
		match it, so a Sales Manager is refused by the CRM controller's own guard (``GuardedFCRMSettings``), not by the
		upload guard's refusal, and nothing runs."""
		sales = self.residue.user("upgrdm", ["Sales Manager"])
		response = http(
			"POST",
			"/api/method/run_doc_method",
			headers={**sales.auth, **ACCEPT},
			data={"dt": "FCRM Settings", "dn": "FCRM Settings", "method": "restore_defaults"},
		)
		self.assertEqual(response.status, 403, response.body)
		self.assertNotIn(upload_guard.REFUSED, json.dumps(response.body))
		self.assertIn("available only to System Manager", json.dumps(response.body))

	def test_desk_natives_behind_an_override_are_refused_on_the_upload_routes(self) -> None:
		"""``assign_to.add`` and ``add_multiple`` read the request's form and are overridden by desk_guard. The upload handler
		would run them with that form and no override, so the upload routes refuse them outright, for a System Manager and
		for Administrator: the native never runs and no ToDo is created on the target."""
		system = self.residue.user("upgdesk-sys", ["System Manager"])
		note = self.desk_target()
		for label, headers in (("system manager", system.auth), ("administrator", self.admin_auth())):
			for native in (ASSIGN_ADD, ASSIGN_MULTIPLE):
				for path in ("/api/method/upload_file", "/api/v2/method/upload_file"):
					calls: list[str] = []
					with patch.object(assign_to, native.rpartition(".")[2], standin(native, calls)):
						response = http(
							"POST",
							path,
							headers={**headers, **ACCEPT},
							data={"method": native, **self.desk_form(note, system.user)},
						)
					self.assert_refused((label, path, native), response, calls)
			frappe.db.rollback()  # fresh snapshot: a ToDo would be committed by a request connection
			todos = frappe.db.count("ToDo", {"reference_type": "Note", "reference_name": note})
			self.assertEqual(todos, 0, label)

	def test_an_alias_of_a_desk_native_is_refused_by_the_native_it_resolves_to(self) -> None:
		"""A name outside the override map that resolves to the native ``assign_to.add`` is refused by that function's
		identity. The native is not patched here: a refusal that let it run would create the ToDo, which is what is checked."""
		system = self.residue.user("upgdesk-alias", ["System Manager"])
		probe = ModuleType(DESK_ALIAS_MODULE)
		probe.assign_add = assign_to.add  # type: ignore[attr-defined]
		sys.modules[DESK_ALIAS_MODULE] = probe
		note = self.desk_target()
		for path in ("/api/method/upload_file", "/api/v2/method/upload_file"):
			response = http(
				"POST",
				path,
				headers={**system.auth, **ACCEPT},
				data={"method": f"{DESK_ALIAS_MODULE}.assign_add", **self.desk_form(note, system.user)},
			)
			self.assert_refused((path, "alias"), response, [])
		frappe.db.rollback()
		todos = frappe.db.count("ToDo", {"reference_type": "Note", "reference_name": note})
		self.assertEqual(todos, 0)

	def test_v2_static_route_with_a_truthy_cmd_is_not_refused_by_the_hook(self) -> None:
		"""Frappe dispatches a request with a truthy legacy ``cmd`` to ``execute_cmd`` before API routing, and the override
		applies there. So the static-route hook does not refuse an ordinary command because its text ``method`` names a
		guarded target, while the same ``cmd`` naming the upload handler is refused by its override wrapper."""
		website = self.residue.user("upgcmd", [])
		guarded = f"{SETUP_WIZARD}.setup_complete"
		calls: list[str | None] = []

		def record_method(method: str | None = None) -> dict[str, str | None]:
			calls.append(method)
			return {"method": method}

		probe = ModuleType(PROBE_MODULE)
		probe.record_method = frappe.whitelist(methods=["POST"])(record_method)  # type: ignore[attr-defined]
		sys.modules[PROBE_MODULE] = probe
		response = http(
			"POST",
			V2_STATIC,
			headers={**website.auth, **ACCEPT},
			data={"cmd": f"{PROBE_MODULE}.record_method", "method": guarded},
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertNotIn(upload_guard.REFUSED, json.dumps(response.body))
		self.assertEqual(calls, [guarded])
		stand_calls: list[str] = []
		with patch.object(setup_wizard, "setup_complete", standin(guarded, stand_calls)):
			response = http(
				"POST",
				V2_STATIC,
				headers={**website.auth, **ACCEPT},
				data={"cmd": "upload_file", "method": guarded},
			)
		self.assert_refused(("cmd upload_file", V2_STATIC), response, stand_calls)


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
				self.assertIn(
					upload_guard.REFUSED, json.dumps(response.body), name
				)  # the guard's own refusal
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
		self.assertIn(upload_guard.REFUSED, json.dumps(response.body))

	def test_mcp_call_method_on_bulk_insert_refuses_a_guarded_method_for_an_unauthorised_caller(self) -> None:
		sales = self.residue.user("upgmcpbulk", ["Sales Manager"])
		calls: list[str] = []
		with patch.object(telephony_twilio_api, "fetch_applications", standin(FETCH, calls)):
			body = call_method(BULK_KEY, {"target_doctype": "ToDo", "method": FETCH})
			response, _ = self.mcp(self.bearer(sales), body)
		self.assertEqual(response.status, 200, response.body)
		self.assertTrue(response.body["result"]["isError"], response.body)
		self.assertIn(upload_guard.REFUSED, json.dumps(response.body))
		self.assertEqual(calls, [], "the Telephony list ran through bulk_insert over MCP")

	def test_mcp_call_method_on_bulk_insert_passes_the_guard_for_an_authorised_caller(self) -> None:
		system = self.residue.user("upgmcpbulk-ok", ["System Manager"])
		calls: list[str] = []
		with patch.object(telephony_twilio_api, "fetch_applications", standin(FETCH, calls, stop=True)):
			body = call_method(BULK_KEY, {"target_doctype": "ToDo", "method": FETCH})
			response, _ = self.mcp(self.bearer(system), body)
		self.assertEqual(response.status, 200, response.body)
		self.assertNotIn(upload_guard.REFUSED, json.dumps(response.body))
		self.assertEqual(calls, [FETCH])

	def test_mcp_call_method_cannot_reach_a_native_handler_under_the_guard_module(self) -> None:
		system = self.residue.user("upgmcp-nat", ["System Manager"])
		name = f"{upload_guard.UPLOAD_GUARD_PREFIX}_NATIVE_UPLOAD_FILE"
		for target, args in (("frappe.handler.upload_file", {"method": name}), (name, {})):
			response, _ = self.mcp(self.bearer(system), call_method(target, args))
			failed = (
				response.status != 200
				or bool(response.body.get("result", {}).get("isError"))
				or "error" in response.body
			)
			self.assertTrue(failed, (target, response.body))

	def test_mcp_call_method_on_the_upload_route_refuses_a_desk_native(self) -> None:
		"""The same desk natives over MCP ``call_method``: the upload handler's ``method`` is refused for a System Manager,
		the native never runs and the refusal is the guard's own."""
		system = self.residue.user("upgmcp-desk", ["System Manager"])
		for native in (ASSIGN_ADD, ASSIGN_MULTIPLE):
			calls: list[str] = []
			form = {
				"doctype": "AI Action Log",
				"name": "not-a-real-row",
				"assign_to": '["x"]',
				"description": "mcp",
			}
			with patch.object(assign_to, native.rpartition(".")[2], standin(native, calls)):
				body = call_method("frappe.handler.upload_file", {"method": native, **form})
				response, _ = self.mcp(self.bearer(system), body)
			self.assertEqual(response.status, 200, response.body)
			self.assertTrue(response.body["result"]["isError"], (native, response.body))
			self.assertIn(upload_guard.REFUSED, json.dumps(response.body), native)
			self.assertEqual(calls, [], native)
