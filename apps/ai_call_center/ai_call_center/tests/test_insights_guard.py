"""Insights guards (upstream_guard; owner decisions 3 and 4, 2026-12-10; deploy/README.md section 5.1).

* ``insights.api.view.get_dashboard_image`` and ``get_dashboard_preview`` are refused unless Insights' own
  ``insights.permissions.can_download`` passes for the session user, and then run the native unchanged.
* The four ``insights.api.ai.*`` endpoints are refused for every caller, System Manager and Administrator included.

Insights is not installed on the CI test site (ci.yml installs ``erpnext crm telephony helpdesk ai_call_center``), so these
tests serve stand-in ``insights.api.*`` natives through a patched ``frappe.get_attr`` and put one stand-in module,
``insights.permissions``, in ``sys.modules`` for the duration of a test (``fake_insights``; only that one key is restored afterwards).
They prove the wiring (override map, wrapper names, verbs, re-export names, which user the check is made for, that the
native does not run for a refused caller). They do not prove what the real ``can_download`` answers; that needs a site where
Insights is installed (README 5.1).

Committing tests over Frappe's real WSGI application (tests/support.py); users created here are removed in ``tearDown`` and
the CI residue check asserts nothing is left.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from types import ModuleType
from typing import Any
from unittest.mock import patch

import frappe

from ai_call_center import hooks, upload_guard, upstream_guard
from ai_call_center import insights_security as insights_security_module
from ai_call_center.reexports import REEXPORTS
from ai_call_center.tests.support import error_type, http
from ai_call_center.tests.test_boundary import BoundaryTestCase
from ai_call_center.tests.test_insights_row_read import ROW_WRAPPERS
from ai_call_center.tests.test_setup_wizard_guard import ACCEPT, returned, routes

WRAPPERS = "ai_call_center.upstream_guard."
IMAGE = "insights.api.view.get_dashboard_image"
PREVIEW = "insights.api.view.get_dashboard_preview"
SEARCH_CONTENT = "insights.api.ai.search.search_content"
SEARCH_COLUMNS = "insights.api.ai.search.search_columns"
DESCRIBE_QUERY = "insights.api.ai.lineage.describe_query"
VERIFY_WORKBOOK = "insights.api.ai.verify.verify_workbook"
UPDATE_TABLES = "insights.api.data_sources.update_data_source_tables"

# native -> (wrapper, the natives' own HTTP verbs as frappe.whitelist stores them, a request payload)
DEFAULT_VERBS = ("GET", "POST", "PUT", "DELETE", "QUERY")
DOWNLOAD_GUARDS = {
	IMAGE: (f"{WRAPPERS}insights_dashboard_image", ("POST",), {"dashboard": "INS-DASH-1"}),
	PREVIEW: (f"{WRAPPERS}insights_dashboard_preview", ("GET", "QUERY"), {"dashboard": "INS-DASH-1"}),
}
AI_GUARDS = {
	SEARCH_CONTENT: (f"{WRAPPERS}insights_search_content", DEFAULT_VERBS, {"term": "x"}),
	SEARCH_COLUMNS: (f"{WRAPPERS}insights_search_columns", DEFAULT_VERBS, {"term": "x"}),
	DESCRIBE_QUERY: (f"{WRAPPERS}insights_describe_query", DEFAULT_VERBS, {"query": "INS-QRY-1"}),
	VERIFY_WORKBOOK: (f"{WRAPPERS}insights_verify_workbook", ("POST",), {"workbook": "INS-WB-1"}),
}
# F-1 (PR #71 review B-1): the "Update Tables" call, wrapped so the AI Action Log listing is purged right after it.
TABLE_SYNC_GUARDS = {
	UPDATE_TABLES: (f"{WRAPPERS}insights_update_data_source_tables", ("POST",), {"data_source": "INS-DS-1"}),
}
# Insights' own test modules re-export the natives; Frappe applies an override to the requested name only.
ALIASES = {
	"insights.tests.test_dashboard_image.get_dashboard_image": IMAGE,
	"insights.tests.test_dashboard_preview.get_dashboard_preview": PREVIEW,
	"insights.tests.test_agent_search.search_content": SEARCH_CONTENT,
	"insights.tests.test_agent_search.search_columns": SEARCH_COLUMNS,
	"insights.tests.test_agent_lineage.describe_query": DESCRIBE_QUERY,
	"insights.tests.test_agent_verify.verify_workbook": VERIFY_WORKBOOK,
}


def routes_for(
	target: str, name: str, payload: dict[str, Any]
) -> tuple[tuple[str, str, dict[str, Any]], ...]:
	"""Every transport that reaches ``name``: the preview is a GET endpoint, every other target takes POST."""
	if target == PREVIEW:
		return tuple(
			("GET", f"{prefix}{name}", {"query": payload})
			for prefix in ("/api/method/", "/api/v1/method/", "/api/v2/method/")
		)
	return routes(name, payload)


class FakeInsights:
	"""Stand-ins for the Insights natives and for ``insights.permissions.can_download``. ``calls`` records every native that
	ran. ``frappe.call`` resolves a dotted name with ``frappe.get_attr``, which refuses an app that is not installed on the
	site, so the natives are served by a ``get_attr`` that falls through to Frappe's for every other name."""

	def __init__(self, may_download: str) -> None:
		self.may_download = may_download
		self.calls: list[tuple[str, dict[str, Any]]] = []
		self.checked_for: list[str] = []

	def can_download(self, user: str | None = None) -> bool:
		# Insights' own function defaults to the session user, which is what the guard must ask about.
		self.checked_for.append(user or frappe.session.user)
		return (user or frappe.session.user) == self.may_download

	def natives(self) -> dict[str, Any]:
		def get_dashboard_image(dashboard: str, filters: Any = None, width: int = 1280) -> dict[str, str]:
			self.calls.append(("image", {"dashboard": dashboard}))
			return {"stub": "image"}

		def get_dashboard_preview(dashboard: str) -> dict[str, str]:
			self.calls.append(("preview", {"dashboard": dashboard}))
			return {"stub": "preview"}

		def search_content(term: str, limit: int = 20) -> dict[str, str]:
			self.calls.append(("search_content", {"term": term}))
			return {"stub": "search_content"}

		def search_columns(term: str, data_source: str | None = None, limit: int = 100) -> dict[str, str]:
			self.calls.append(("search_columns", {"term": term}))
			return {"stub": "search_columns"}

		def describe_query(query: str) -> dict[str, str]:
			self.calls.append(("describe_query", {"query": query}))
			return {"stub": "describe_query"}

		def update_data_source_tables(data_source: str) -> dict[str, str]:
			self.calls.append(("update_tables", {"data_source": data_source}))
			if data_source == "INS-DS-FAIL":
				raise frappe.ValidationError("the native failed")
			return {"stub": "update_tables"}

		def verify_workbook(workbook: str, filters: dict | None = None) -> dict[str, str]:
			self.calls.append(("verify_workbook", {"workbook": workbook}))
			return {"stub": "verify_workbook"}

		return {
			IMAGE: get_dashboard_image,
			PREVIEW: get_dashboard_preview,
			SEARCH_CONTENT: search_content,
			SEARCH_COLUMNS: search_columns,
			DESCRIBE_QUERY: describe_query,
			VERIFY_WORKBOOK: verify_workbook,
			UPDATE_TABLES: update_data_source_tables,
		}


@contextmanager
def fake_insights(may_download: str) -> Iterator[FakeInsights]:
	fake = FakeInsights(may_download)
	natives = fake.natives()
	real_get_attr = frappe.get_attr

	def get_attr(method_string: str) -> Any:
		return natives[method_string] if method_string in natives else real_get_attr(method_string)

	permissions = ModuleType("insights.permissions")
	permissions.can_download = fake.can_download  # type: ignore[attr-defined]
	# Insert and restore only this one key. ``patch.dict(sys.modules, ...)`` restores the whole table on exit and
	# drops every module first imported meanwhile (for example ``oauth_settings``, imported by the in-process
	# requests). The next test then imports a second copy of the class while Frappe's controller cache still holds
	# the first one, and caching the doc fails with a PicklingError ("not the same object").
	key = "insights.permissions"
	missing = object()
	previous = sys.modules.get(key, missing)
	sys.modules[key] = permissions
	try:
		with patch.object(frappe, "get_attr", get_attr):
			yield fake
	finally:
		if previous is missing:
			sys.modules.pop(key, None)
		else:
			sys.modules[key] = previous


class InsightsGuardTest(BoundaryTestCase):
	def assert_refused(self, label: Any, response: Any) -> None:
		self.assertEqual(response.status, 403, (label, response.body))
		self.assertEqual(error_type(response.body), "PermissionError", (label, response.body))

	def test_hooks_wire_each_insights_guard_and_each_reexport_name(self) -> None:
		guards = {**DOWNLOAD_GUARDS, **AI_GUARDS, **TABLE_SYNC_GUARDS}
		# The Option C-M row-read wrappers (``test_insights_row_read``) are also ``insights.*`` natives; they are wired and
		# counted there, so this test accounts for every other Insights guard exactly.
		registered = {
			k: v
			for k, v in upstream_guard.GUARDED_UPSTREAM_CALLS.items()
			if k.startswith("insights.") and k not in ROW_WRAPPERS
		}
		self.assertEqual(registered, {native: wrapper for native, (wrapper, _v, _p) in guards.items()})
		for native, (wrapper, verbs, _payload) in guards.items():
			self.assertEqual(hooks.override_whitelisted_methods[native], wrapper, native)
			self.assertEqual(str(frappe.override_whitelisted_method(native)), wrapper, native)
			function = frappe.get_attr(wrapper)
			self.assertIn(function, frappe.whitelisted, wrapper)
			# The wrapper keeps the native's verbs (Insights 3.51.2), so the guard opens no verb the native refuses.
			self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func[function], verbs, wrapper)
			self.assertNotIn(function, frappe.guest_methods, wrapper)
			self.assertEqual((function.__module__, function.__name__), tuple(wrapper.rsplit(".", 1)), wrapper)
			# Every target needs an argument, so the upload route (which calls a method with none) cannot run it.
			self.assertNotIn(native, upload_guard.UPLOAD_FILE_GUARDS, native)
		listed = {
			alias: wrapper
			for wrapper, aliases in REEXPORTS.items()
			for alias in aliases
			if alias.startswith("insights.") and wrapper.rsplit(".", 1)[1] not in ROW_WRAPPERS.values()
		}
		self.assertEqual(listed, {alias: guards[native][0] for alias, native in ALIASES.items()})
		for alias, wrapper in listed.items():
			self.assertEqual(hooks.override_whitelisted_methods[alias], wrapper, alias)
			self.assertEqual(str(frappe.override_whitelisted_method(alias)), wrapper, alias)

	def test_dashboard_image_and_preview_need_can_download_on_every_route(self) -> None:
		ordinary = self.residue.user("insord", [])
		allowed = self.residue.user("insadm", [])
		with fake_insights(allowed.user) as fake:
			for native, (_wrapper, _verbs, payload) in DOWNLOAD_GUARDS.items():
				names = [native, *(alias for alias, target in ALIASES.items() if target == native)]
				for name in names:
					for method, path, kwargs in routes_for(native, name, payload):
						response = http(method, path, headers={**ordinary.auth, **ACCEPT}, **kwargs)
						self.assert_refused((ordinary.user, path), response)
			self.assertEqual(fake.calls, [])  # the native never ran for a user who may not download
			self.assertEqual(set(fake.checked_for), {ordinary.user})  # the check is made for the session user
			for native, (_wrapper, _verbs, payload) in DOWNLOAD_GUARDS.items():
				method, path, kwargs = routes_for(native, native, payload)[0]
				response = http(method, path, headers={**allowed.auth, **ACCEPT}, **kwargs)
				self.assertEqual(response.status, 200, (path, response.body))
				self.assertEqual(
					returned(path, response), {"stub": "image" if native == IMAGE else "preview"}
				)
			self.assertEqual(
				fake.calls, [("image", {"dashboard": "INS-DASH-1"}), ("preview", {"dashboard": "INS-DASH-1"})]
			)
			self.assertIn(allowed.user, fake.checked_for)

	def test_update_tables_runs_the_native_then_purges_the_action_log_listing_on_every_route(self) -> None:
		"""PR #71 review B-1 (a): the native lists the site tables with ``bulk_insert`` (no document event), so the purge
		runs after it, in the same request, and the native's own result is returned unchanged. A native that raises is
		not followed by the purge (Frappe rolls the request back)."""
		caller = self.residue.user("insupd", [])
		_wrapper, _verbs, payload = TABLE_SYNC_GUARDS[UPDATE_TABLES]
		with fake_insights(caller.user) as fake:

			def purge() -> None:
				fake.calls.append(("purge", {}))

			with patch.object(insights_security_module, "purge_action_log_tables", purge):
				for method, path, kwargs in routes(UPDATE_TABLES, payload):
					fake.calls.clear()
					response = http(method, path, headers={**caller.auth, **ACCEPT}, **kwargs)
					self.assertEqual(response.status, 200, (path, response.body))
					self.assertEqual(returned(path, response), {"stub": "update_tables"}, path)
					self.assertEqual(fake.calls, [("update_tables", payload), ("purge", {})], path)
				for method, path, kwargs in routes(UPDATE_TABLES, {"data_source": "INS-DS-FAIL"}):
					fake.calls.clear()
					response = http(method, path, headers={**caller.auth, **ACCEPT}, **kwargs)
					self.assertNotEqual(response.status, 200, (path, response.body))
					self.assertEqual(fake.calls, [("update_tables", {"data_source": "INS-DS-FAIL"})], path)

	def test_insights_ai_endpoints_refuse_every_caller_and_run_no_native(self) -> None:
		ordinary = self.residue.user("insaiord", [])
		manager = self.residue.user("insaisys", ["System Manager"])
		callers = {
			ordinary.user: {**ordinary.auth, **ACCEPT},
			manager.user: {**manager.auth, **ACCEPT},
			"Administrator": {**self.admin_auth(), **ACCEPT},
		}
		# The guard must not depend on who may download: the user who passes `can_download` is refused here too.
		with fake_insights(manager.user) as fake:
			for native, (_wrapper, _verbs, payload) in AI_GUARDS.items():
				names = [native, *(alias for alias, target in ALIASES.items() if target == native)]
				for name in names:
					for user, headers in callers.items():
						for method, path, kwargs in routes_for(native, name, payload):
							response = http(method, path, headers=headers, **kwargs)
							self.assert_refused((user, path), response)
			self.assertEqual(fake.calls, [])
			self.assertEqual(fake.checked_for, [])  # an AI refusal does not consult the download rule
