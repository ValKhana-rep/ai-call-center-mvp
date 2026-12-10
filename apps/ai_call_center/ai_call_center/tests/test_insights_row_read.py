"""Insights row reads (owner ruling 2026-12-10 ~15:20 EST, Option C-M; ``INSIGHTS-OPTION-C-EVALUATION.md`` §3-§5).

The rule under test (``upstream_guard``, the Insights row section):

* Everyone may read a chart as saved: ``get_chart_data`` page 1, the saved order, no card filter.
* Rows beyond that (a page past the first, the reader's own sort or card filter, the count, drills, filter and card
  value lists) need Insights' own ``can_download`` (an administrator) or a role in ``INSIGHTS_ROW_READ_ROLES``.
* Every caller is held to ``INSIGHTS_MAX_PAGE`` pages. A row reader who is not an administrator is also counted per
  user, a minute and a day window, across every wrapped endpoint.
* The Builder's authoring reads are administrator-only. Downloads and images keep ``can_download`` alone (#57).

CI does not install Insights (``ci.yml``), so these tests put stand-in ``insights.api.*`` natives and
``insights.permissions.can_download`` in ``sys.modules`` for the duration of a test, restoring only the keys they
touched. A stand-in proves the wiring, the gates and the counters; the real natives are proved on the OMEN rehearsal
site where Insights is installed. The pin guard reads Insights' source when it is installed and checks a pinned
snapshot of Insights 3.51.2 when it is not; no test skips.

Synthetic names only.
"""

from __future__ import annotations

import ast
import importlib.util
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import frappe

from ai_call_center import hooks, upload_guard, upstream_guard
from ai_call_center.reexports import REEXPORTS
from ai_call_center.tests.support import error_type, http
from ai_call_center.tests.test_boundary import BoundaryTestCase
from ai_call_center.tests.test_setup_wizard_guard import ACCEPT, returned, routes

WRAP = "ai_call_center.upstream_guard."
VIEW = "insights.api.view."
AUTHORING = "insights.api.authoring."
DEFAULT_VERBS = ("GET", "POST", "PUT", "DELETE", "QUERY")
OTHER_DOWNLOADER = "someone.else@example.test"

# The fourteen row-level natives (Insights 3.51.2) and their wrappers.
ROW_WRAPPERS = {
	f"{VIEW}get_chart_data": "insights_chart_data",
	f"{VIEW}get_chart_count": "insights_chart_count",
	f"{VIEW}get_drill_data": "insights_drill_data",
	f"{VIEW}get_drill_rows_values": "insights_drill_rows_values",
	f"{VIEW}get_drill_rows_range": "insights_drill_rows_range",
	f"{VIEW}get_filter_values": "insights_filter_values",
	f"{VIEW}get_filter_range": "insights_filter_range",
	f"{VIEW}get_card_values": "insights_card_values",
	f"{VIEW}get_card_range": "insights_card_range",
	f"{AUTHORING}get_chart_data": "insights_authoring_chart_data",
	f"{AUTHORING}get_chart_count": "insights_authoring_chart_count",
	f"{AUTHORING}get_drill_data": "insights_authoring_drill_data",
	f"{AUTHORING}get_drill_rows_values": "insights_authoring_drill_rows_values",
	f"{AUTHORING}get_drill_rows_range": "insights_authoring_drill_rows_range",
}
VIEW_ROW = tuple(native for native in ROW_WRAPPERS if native.startswith(VIEW))
AUTHORING_ROW = tuple(native for native in ROW_WRAPPERS if native.startswith(AUTHORING))

# A request body per native. The stand-ins accept any keyword arguments, so only the names matter here.
CHART = {"chart": "INS-CHART-1"}
QUERY = {"query": "INS-QRY-1"}
PAYLOADS: dict[str, dict[str, Any]] = {
	f"{VIEW}get_chart_data": CHART,
	f"{VIEW}get_chart_count": CHART,
	f"{VIEW}get_drill_data": {**CHART, "drill_stack": []},
	f"{VIEW}get_drill_rows_values": {**CHART, "column": "name"},
	f"{VIEW}get_drill_rows_range": {**CHART, "column": "name"},
	f"{VIEW}get_filter_values": {"dashboard": "INS-DASH-1", "filter_name": "status"},
	f"{VIEW}get_filter_range": {"dashboard": "INS-DASH-1", "filter_name": "status"},
	f"{VIEW}get_card_values": {**CHART, "column": "name"},
	f"{VIEW}get_card_range": {**CHART, "column": "name"},
	f"{AUTHORING}get_chart_data": {"chart_type": "table", **QUERY},
	f"{AUTHORING}get_chart_count": {"chart_type": "table", **QUERY},
	f"{AUTHORING}get_drill_data": {**QUERY, "drill_stack": []},
	f"{AUTHORING}get_drill_rows_values": {**QUERY, "column": "name"},
	f"{AUTHORING}get_drill_rows_range": {**QUERY, "column": "name"},
}

# Insights 3.51.2 whitelisted endpoints, by what they answer. "row": wrapped here (Option C-M). "image": wrapped by
# #57 (can_download). "download": Insights' own can_export gate, deliberately not wrapped. "authoring": row-level,
# wrapped here, administrator-only. "other": no row data, not wrapped.
PINNED_VIEW = {
	"get_dashboard": "other",
	"get_dashboards": "other",
	"get_dashboard_preview": "image",
	"get_dashboard_image": "image",
	"get_chart": "other",
	"get_chart_data": "row",
	"get_chart_count": "row",
	"cancel_queries": "other",
	"download_chart_rows": "download",
	"get_drill_data": "row",
	"download_drill_rows": "download",
	"get_drill_rows_values": "row",
	"get_drill_rows_range": "row",
	"get_filter_values": "row",
	"get_filter_range": "row",
	"get_card_values": "row",
	"get_card_range": "row",
}
PINNED_AUTHORING = {
	"get_chart_data": "authoring",
	"get_chart_count": "authoring",
	"download_chart_rows": "download",
	"get_drill_data": "authoring",
	"download_drill_rows": "download",
	"get_drill_rows_values": "authoring",
	"get_drill_rows_range": "authoring",
	"get_drill_dimensions": "other",
}


class RowInsights:
	"""Stand-ins for the row natives and for ``insights.permissions.can_download``. ``calls`` records every native that ran."""

	def __init__(self, may_download: str) -> None:
		self.may_download = may_download
		self.calls: list[str] = []

	def can_download(self, user: str | None = None) -> bool:
		return (user or frappe.session.user) == self.may_download

	def natives(self) -> dict[str, Any]:
		def stub_for(native: str) -> Any:
			def stub(**kwargs: Any) -> dict[str, str]:
				self.calls.append(native)
				return {"stub": native}

			return stub

		return {native: stub_for(native) for native in ROW_WRAPPERS}


@contextmanager
def fake_row_insights(may_download: str) -> Iterator[RowInsights]:
	fake = RowInsights(may_download)
	natives = fake.natives()
	real_get_attr = frappe.get_attr

	def get_attr(method_string: str) -> Any:
		return natives[method_string] if method_string in natives else real_get_attr(method_string)

	permissions = ModuleType("insights.permissions")
	permissions.can_download = fake.can_download  # type: ignore[attr-defined]
	# Only this key is inserted and restored (see test_insights_guard.fake_insights for why not patch.dict).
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


def whitelisted_names(path: Path) -> set[str]:
	"""The module-level functions of one Insights API module decorated with ``whitelist`` or ``insights_whitelist``."""
	names: set[str] = set()
	for node in ast.parse(path.read_text(encoding="utf-8")).body:
		if not isinstance(node, ast.FunctionDef):
			continue
		for decorator in node.decorator_list:
			target = decorator.func if isinstance(decorator, ast.Call) else decorator
			ident = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
			if ident in {"whitelist", "insights_whitelist"}:
				names.add(node.name)
	return names


class InsightsRowReadTest(BoundaryTestCase):
	def assert_on_every_route(self, user: Any, native: str, payload: dict[str, Any], status: int) -> None:
		for method, path, kwargs in routes(native, payload):
			response = http(method, path, headers={**user.auth, **ACCEPT}, **kwargs)
			self.assertEqual(response.status, status, (user.user, path, response.body))
			if status == 403:
				self.assertEqual(error_type(response.body), "PermissionError", (path, response.body))

	def test_row_wrappers_are_wired_on_every_dispatch_path_with_the_owner_constants(self) -> None:
		# Owner ruling: the role list, the page cap and the two per-user windows.
		self.assertEqual(upstream_guard.INSIGHTS_ROW_READ_ROLES, ("AI Operations Manager",))
		self.assertEqual(upstream_guard.INSIGHTS_MAX_PAGE, 10)
		self.assertEqual(upstream_guard.INSIGHTS_ROW_CALLS_PER_MINUTE, 20)
		self.assertEqual(upstream_guard.INSIGHTS_ROW_CALLS_PER_DAY, 300)
		registered = {k: v for k, v in upstream_guard.GUARDED_UPSTREAM_CALLS.items() if k in ROW_WRAPPERS}
		self.assertEqual(registered, {native: WRAP + name for native, name in ROW_WRAPPERS.items()})
		for native, name in ROW_WRAPPERS.items():
			wrapper = WRAP + name
			self.assertEqual(hooks.override_whitelisted_methods[native], wrapper, native)
			self.assertEqual(str(frappe.override_whitelisted_method(native)), wrapper, native)
			function = frappe.get_attr(wrapper)
			self.assertIn(function, frappe.whitelisted, wrapper)
			# The natives take Frappe's default verbs, so the wrappers open no verb the native refuses.
			self.assertEqual(
				frappe.allowed_http_methods_for_whitelisted_func[function], DEFAULT_VERBS, wrapper
			)
			self.assertNotIn(function, frappe.guest_methods, wrapper)
			self.assertNotIn(native, upload_guard.UPLOAD_FILE_GUARDS, native)
		listed = {
			alias: wrapper
			for wrapper, aliases in REEXPORTS.items()
			for alias in aliases
			if wrapper.startswith(WRAP) and wrapper.rsplit(".", 1)[1] in ROW_WRAPPERS.values()
		}
		self.assertTrue(listed)  # the Insights test-module aliases of the row natives are listed
		for alias, wrapper in listed.items():
			self.assertEqual(hooks.override_whitelisted_methods[alias], wrapper, alias)
			self.assertEqual(str(frappe.override_whitelisted_method(alias)), wrapper, alias)

	def test_ordinary_reader_gets_the_chart_as_saved_and_no_more_rows(self) -> None:
		ordinary = self.residue.user("rowordinary", [])
		with fake_row_insights(OTHER_DOWNLOADER) as fake:
			# The chart as saved: page 1, the saved order, no card filter, on every transport.
			for method, path, kwargs in routes(f"{VIEW}get_chart_data", CHART):
				response = http(method, path, headers={**ordinary.auth, **ACCEPT}, **kwargs)
				self.assertEqual(response.status, 200, (path, response.body))
				self.assertEqual(returned(path, response), {"stub": f"{VIEW}get_chart_data"})
			# More than the chart as saved: refused on every transport, and no native runs.
			beyond = (
				(f"{VIEW}get_chart_data", {**CHART, "page": 2}),
				(f"{VIEW}get_chart_data", {**CHART, "order_by": [["name", "asc"]]}),
				(f"{VIEW}get_chart_data", {**CHART, "card_filters": [["name", "=", "x"]]}),
			)
			for native, payload in beyond:
				self.assert_on_every_route(ordinary, native, payload, 403)
			for native in ROW_WRAPPERS:
				if native == f"{VIEW}get_chart_data":
					continue
				self.assert_on_every_route(ordinary, native, PAYLOADS[native], 403)
			self.assertEqual(fake.calls, [f"{VIEW}get_chart_data"] * 4)

	def test_row_reader_pages_to_the_cap_and_never_downloads(self) -> None:
		manager = self.residue.user("rowmanager", ["AI Operations Manager"])
		v2 = "/api/v2/method/"
		with fake_row_insights(OTHER_DOWNLOADER) as fake:
			for page in (2, 10):
				response = http(
					"POST",
					f"{v2}{VIEW}get_chart_data",
					headers={**manager.auth, **ACCEPT},
					data={**CHART, "page": page},
				)
				self.assertEqual(response.status, 200, (page, response.body))
			for page in (0, 11):  # below one, and past the cap
				response = http(
					"POST",
					f"{v2}{VIEW}get_chart_data",
					headers={**manager.auth, **ACCEPT},
					data={**CHART, "page": page},
				)
				self.assert_refused_status(response, page)
			# The other view row reads answer a row reader within the cap (one transport each; test 2 covers all four).
			for native in VIEW_ROW:
				if native != f"{VIEW}get_chart_data":
					self.assert_status_v2(manager, native, 200)
			# The Builder's authoring reads stay administrator-only.
			for native in AUTHORING_ROW:
				self.assert_status_v2(manager, native, 403)
			# Downloads and images stay on can_download: the role does not grant them (#57's guards refuse first).
			response = http(
				"POST",
				f"{v2}{VIEW}get_dashboard_image",
				headers={**manager.auth, **ACCEPT},
				data={"dashboard": "INS-DASH-1"},
			)
			self.assertEqual(response.status, 403, response.body)
			response = http(
				"GET",
				f"{v2}{VIEW}get_dashboard_preview",
				headers={**manager.auth, **ACCEPT},
				query={"dashboard": "INS-DASH-1"},
			)
			self.assertEqual(response.status, 403, response.body)
			self.assertNotIn(f"{VIEW}get_dashboard_image", fake.calls)

	def test_full_reader_is_capped_at_the_same_pages_but_not_rate_limited(self) -> None:
		admin = self.residue.user("rowfull", ["System Manager"])
		with fake_row_insights(admin.user) as fake:
			response = http(
				"POST",
				f"/api/v2/method/{VIEW}get_chart_data",
				headers={**admin.auth, **ACCEPT},
				data={**CHART, "page": 10},
			)
			self.assertEqual(response.status, 200, response.body)
			response = http(
				"POST",
				f"/api/v2/method/{VIEW}get_chart_data",
				headers={**admin.auth, **ACCEPT},
				data={**CHART, "page": 11},
			)
			self.assert_refused_status(response, 11)
			# Authoring reads are open to a full reader, and the counter is never consulted: 25 calls in a minute pass.
			self.assert_on_every_route(
				admin, f"{AUTHORING}get_chart_count", PAYLOADS[f"{AUTHORING}get_chart_count"], 200
			)
			for _ in range(25):
				response = http(
					"POST",
					f"/api/v2/method/{VIEW}get_chart_count",
					headers={**admin.auth, **ACCEPT},
					data=CHART,
				)
				self.assertEqual(response.status, 200, response.body)
			self.assertEqual(fake.calls.count(f"{VIEW}get_chart_count"), 25)

	def test_row_reader_is_rate_limited_per_minute_and_per_day_across_endpoints(self) -> None:
		manager = self.residue.user("rowrate", ["AI Operations Manager"])
		with fake_row_insights(OTHER_DOWNLOADER) as fake:
			# One budget across every wrapped endpoint: ten drills and ten card lists, then the 21st call is refused.
			for _ in range(10):
				self.assert_status_v2(manager, f"{VIEW}get_drill_data", 200)
				self.assert_status_v2(manager, f"{VIEW}get_card_values", 200)
			self.assert_status_v2(manager, f"{VIEW}get_chart_count", 429)
			self.assertEqual(len(fake.calls), 20)
			# The day window is its own counter (the same endpoint name, a 24-hour window). It is patched to 3 so the
			# test stays quick; test 1 pins the production constant at 300.
			day_user = self.residue.user("rowday", ["AI Operations Manager"])
			with patch.object(upstream_guard, "INSIGHTS_ROW_CALLS_PER_DAY", 3):
				for _ in range(3):
					self.assert_status_v2(day_user, f"{VIEW}get_chart_count", 200)
				self.assert_status_v2(day_user, f"{VIEW}get_chart_count", 429)

	def test_pinned_insights_endpoints_are_classified_and_only_row_natives_are_wrapped(self) -> None:
		view_names = set(PINNED_VIEW)
		authoring_names = set(PINNED_AUTHORING)
		# When Insights is installed, its live source must match the snapshot (a pin bump that adds an endpoint fails
		# here). When it is not (the CI site), the snapshot is checked against its own classification below.
		spec = importlib.util.find_spec("insights")
		if spec is not None and spec.origin:
			base = Path(spec.origin).parent / "api"
			self.assertEqual(whitelisted_names(base / "view.py"), view_names)
			self.assertEqual(whitelisted_names(base / "authoring.py"), authoring_names)
		for name, kind in PINNED_VIEW.items():
			native = f"{VIEW}{name}"
			if kind == "row":
				self.assertEqual(
					upstream_guard.GUARDED_UPSTREAM_CALLS.get(native), WRAP + ROW_WRAPPERS[native]
				)
			elif kind == "image":
				self.assertIn(native, upstream_guard.GUARDED_UPSTREAM_CALLS)
			else:
				self.assertNotIn(native, upstream_guard.GUARDED_UPSTREAM_CALLS, kind)
		for name, kind in PINNED_AUTHORING.items():
			native = f"{AUTHORING}{name}"
			if kind == "authoring":
				self.assertEqual(
					upstream_guard.GUARDED_UPSTREAM_CALLS.get(native), WRAP + ROW_WRAPPERS[native]
				)
			else:
				self.assertNotIn(native, upstream_guard.GUARDED_UPSTREAM_CALLS, kind)

	def assert_refused_status(self, response: Any, page: int) -> None:
		self.assertEqual(response.status, 403, (page, response.body))
		self.assertEqual(error_type(response.body), "PermissionError", (page, response.body))

	def assert_status_v2(self, user: Any, native: str, status: int) -> None:
		response = http(
			"POST",
			f"/api/v2/method/{native}",
			headers={**user.auth, **ACCEPT},
			data=PAYLOADS[native],
		)
		self.assertEqual(response.status, status, (native, response.body))
