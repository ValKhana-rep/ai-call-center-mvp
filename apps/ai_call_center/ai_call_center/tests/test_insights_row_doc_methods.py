"""Insights row reads through document methods (Option C-M, PR #66 review round 1, finding F1).

``Insights Query v3.execute`` (any ``page_size``, may cut before aggregation) and the other row-returning controller methods of
the Insights DocTypes are document methods. Frappe runs those through ``run_doc_method`` (v1 and v2), the v2
``/document/<dt>/<dn>/method/<m>`` route, the v1 resource ``run_method`` and the legacy ``cmd`` form value, none of which
consults ``override_whitelisted_methods``, so the view and authoring wrappers (``test_insights_row_read``) do not cover them.
``boundary.refuse_query_doc_methods`` therefore calls ``upstream_guard.check_insights_doc_methods`` for every document-method
request, keyed on the DocType and the method name:

* ``Insights Query v3`` ``execute``, ``get_count``, ``get_distinct_column_values``, ``get_column_range``, ``profile_column``:
  administrators only (Insights' own ``can_download``).
* ``Insights Dashboard v3`` ``get_distinct_column_values``, ``get_filter_column_range``: administrators, and row readers
  (``AI Operations Manager``) within the same per-user windows as the view wrappers.
* A method name that cannot be resolved on these DocTypes: administrators only.

CI does not install Insights, so a stand-in ``insights.permissions.can_download`` goes into ``sys.modules`` for the duration of a
test (only that key is restored). The gate fires before Frappe loads the document, so a refusal is the app's own 403 whether or
not the DocType exists on the site; a stand-in that records its calls proves the gate ran. The pin test reads Insights' source
when it is installed and checks a pinned snapshot of Insights 3.51.2 when it is not; no test skips.

Synthetic names only.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import signal
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import MagicMock, patch

import frappe

from ai_call_center import boundary, upstream_guard
from ai_call_center.tests.auto02_support import ERROR_LOG_QUEUE, RaceErrorLogs
from ai_call_center.tests.support import error_type, http
from ai_call_center.tests.test_boundary import BoundaryTestCase
from ai_call_center.tests.test_setup_wizard_guard import ACCEPT

DASHBOARD = "Insights Dashboard v3"
QUERY = "Insights Query v3"
DASHBOARD_ROW = ("get_distinct_column_values", "get_filter_column_range")
QUERY_ROW = ("execute", "get_count", "get_distinct_column_values", "get_column_range", "profile_column")
ROW_METHODS = tuple((DASHBOARD, m) for m in DASHBOARD_ROW) + tuple((QUERY, m) for m in QUERY_ROW)
OTHER_ADMIN = "someone.else@example.test"

# Insights 3.51.2 (5e46a016): every whitelisted controller method, by DocType directory, and what it answers. "row": gated
# here (a document method that returns table rows). "download": Insights' own ``can_export`` gate (not wrapped). "other": no
# row data for the caller (definitions, metadata, writes, mail the author's recipients).
PINNED_DOC_METHODS: dict[str, dict[str, str]] = {
	"insights_dashboard_v3": {
		"track_view": "other",
		"get_distinct_column_values": "row",
		"get_filter_column_range": "row",
		"get_roles_without_read": "other",
		"update_access": "other",
	},
	"insights_query_v3": {
		"execute": "row",
		"format": "other",
		"get_count": "row",
		"download_results": "download",
		"get_distinct_column_values": "row",
		"get_column_range": "row",
		"profile_column": "row",
		"get_columns_for_selection": "other",
		"export": "other",
		"duplicate": "other",
		"refresh_stored_tables": "other",
	},
	"insights_workbook": {
		"track_view": "other",
		"export": "other",
		"mark_as_standard": "other",
		"duplicate": "other",
		"import_query": "other",
		"import_chart": "other",
		"get_lineage_graph": "other",
	},
	"insights_chart_v3": {
		"published_reach": "other",
		"show_in_desk": "other",
		"export": "other",
		"duplicate": "other",
	},
	"insights_table_v3": {
		"import_to_warehouse": "other",
		"clear_warehouse_data": "other",
		"get_stats": "other",
	},
	"insights_data_source_v3": {"test_connection": "other"},
	"insights_alert": {"send_alert": "download", "test_alert": "download"},
	"insights_settings": {"update_settings": "other"},
	"insights_table_import_job": {"enqueue": "other", "bulk_enqueue": "other"},
	"insights_table_import_log": {"mark_as_failed": "other"},
	"insights_user_invitation": {"accept_invitation": "other"},
}
DOCTYPE_DIRECTORIES = {"insights_dashboard_v3": DASHBOARD, "insights_query_v3": QUERY}


def doc_method_routes(doctype: str, method: str) -> tuple[tuple[str, str, dict[str, Any]], ...]:
	"""Every route Frappe runs a document method through (``name`` is a synthetic record that need not exist)."""
	name = "INS-DOC-1"
	document = {"doctype": doctype, "name": name}
	return (
		("POST", "/api/method/run_doc_method", {"data": {"dt": doctype, "dn": name, "method": method}}),
		(
			"POST",
			"/api/method/frappe.handler.run_doc_method",
			{"data": {"docs": json.dumps(document), "method": method}},
		),
		("POST", "/api/v2/method/run_doc_method", {"json_body": {"method": method, "document": document}}),
		("POST", f"/api/v2/document/{doctype}/{name}/method/{method}/", {}),
		("GET", f"/api/resource/{doctype}/{name}", {"query": {"run_method": method}}),
		("POST", "/", {"data": {"cmd": "run_doc_method", "dt": doctype, "dn": name, "method": method}}),
		("QUERY", "/api/method/run_doc_method", {"json_body": {"dt": doctype, "dn": name, "method": method}}),
	)


class Permissions:
	"""Stand-in for ``insights.permissions.can_download``: true for one user only. ``consulted`` records every call, so a test
	can tell that the gate ran. ``current`` (when set) is the user a direct, in-process call is made for."""

	def __init__(self, may_download: str) -> None:
		self.may_download = may_download
		self.current: str | None = None
		self.consulted: list[str] = []

	def can_download(self, user: str | None = None) -> bool:
		who = user or self.current or frappe.session.user
		self.consulted.append(who)
		return who == self.may_download


@contextmanager
def fake_permissions(may_download: str) -> Iterator[Permissions]:
	fake = Permissions(may_download)
	permissions = ModuleType("insights.permissions")
	permissions.can_download = fake.can_download  # type: ignore[attr-defined]
	# Only this key is inserted and restored (see test_insights_guard.fake_insights for why not patch.dict).
	key = "insights.permissions"
	missing = object()
	previous = sys.modules.get(key, missing)
	sys.modules[key] = permissions
	try:
		yield fake
	finally:
		if previous is missing:
			sys.modules.pop(key, None)
		else:
			sys.modules[key] = previous


def whitelisted_methods(path: Path) -> set[str]:
	"""The methods of the classes of one Insights controller decorated with ``whitelist`` or ``insights_whitelist``."""
	names: set[str] = set()
	for cls in ast.parse(path.read_text(encoding="utf-8")).body:
		if not isinstance(cls, ast.ClassDef):
			continue
		for node in cls.body:
			if not isinstance(node, ast.FunctionDef):
				continue
			for decorator in node.decorator_list:
				target = decorator.func if isinstance(decorator, ast.Call) else decorator
				ident = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
				if ident in {"whitelist", "insights_whitelist"}:
					names.add(node.name)
	return names


def our_refusal(response: Any) -> bool:
	"""Whether the response carries the gate's own refusal text (Frappe's own errors for a missing DocType do not)."""
	return upstream_guard.INSIGHTS_ROW_REFUSED in json.dumps(response.body)


class InsightsRowDocMethodTest(BoundaryTestCase):
	def setUp(self) -> None:
		super().setUp()
		# A call that passes the gate (an administrator, a row reader on a Dashboard method, a method that is not gated) reaches
		# Frappe, which answers HTTP 500 for an Insights DocType that the site does not have (CI does not install Insights).
		# Frappe queues an Error Log snapshot of every 500 on Redis, and nothing flushes that queue at the end of a shard
		# that has no flushing module, so the residue check counts it. Remove exactly the entries queued by this test's own
		# request threads (by exact identity: never a predicate, never a flush), as ``test_sec02f_profile`` does.
		self.error_logs = RaceErrorLogs()
		self.addCleanup(self.error_logs.drop)  # runs after the capture below has ended
		self.enterContext(self.error_logs.capture())

	def call(self, user: Any, route: tuple[str, str, dict[str, Any]]) -> Any:
		method, path, kwargs = route
		return http(method, path, headers={**user.auth, **ACCEPT}, on_worker=self.error_logs.adopt, **kwargs)

	def queued_error_logs(self) -> set[str]:
		return {bytes(entry).decode() for entry in frappe.cache.lrange(ERROR_LOG_QUEUE, 0, -1)}

	def test_the_error_logs_of_the_requests_that_reach_frappe_are_removed_by_exact_identity(self) -> None:
		admin = self.residue.user("docerrlog", ["System Manager"])
		bystander = json.dumps({"method": "insights row doc methods bystander", "error": "keep"})
		frappe.cache.rpush(ERROR_LOG_QUEUE, bystander)
		self.addCleanup(frappe.cache.lrem, frappe.cache.make_key(ERROR_LOG_QUEUE), 1, bystander)
		with fake_permissions(admin.user):
			for route in doc_method_routes(QUERY, "execute"):
				self.assert_not_refused_by_the_gate(self.call(admin, route), route[:2])
		# Whether or not the site has Insights, whatever these requests queued is dropped, and only that.
		recorded = {record["raw"] for record in self.error_logs.records}
		self.assertFalse(recorded - self.queued_error_logs(), "every recorded snapshot was queued")
		self.error_logs.drop()
		queued = self.queued_error_logs()
		self.assertFalse(recorded & queued, "the requests' own snapshots are gone")
		self.assertIn(bystander, queued, "an unrelated queue entry is untouched")

	def assert_refused(self, response: Any, context: Any) -> None:
		self.assertEqual(response.status, 403, (context, response.body))
		self.assertEqual(error_type(response.body), "PermissionError", (context, response.body))

	def assert_not_refused_by_the_gate(self, response: Any, context: Any) -> None:
		self.assertFalse(our_refusal(response), (context, response.body))
		self.assertNotEqual(response.status, 429, (context, response.body))

	def test_the_row_document_methods_are_pinned_to_the_controllers_and_the_rule_table(self) -> None:
		self.assertEqual(
			upstream_guard.INSIGHTS_ROW_DOC_METHODS,
			{DASHBOARD: (frozenset(DASHBOARD_ROW), True), QUERY: (frozenset(QUERY_ROW), False)},
		)
		# When Insights is installed, its live source must match the snapshot (a pin bump that adds a whitelisted method to a
		# controller fails here). When it is not (the CI site), the snapshot is checked against the rule table below.
		spec = importlib.util.find_spec("insights")
		if spec is not None and spec.origin:
			base = Path(spec.origin).parent / "insights" / "doctype"
			for directory, methods in PINNED_DOC_METHODS.items():
				path = base / directory / f"{directory}.py"
				self.assertEqual(whitelisted_methods(path), set(methods), directory)
		for directory, methods in PINNED_DOC_METHODS.items():
			gated = {name for name, kind in methods.items() if kind == "row"}
			doctype = DOCTYPE_DIRECTORIES.get(directory)
			expected = upstream_guard.INSIGHTS_ROW_DOC_METHODS[doctype][0] if doctype else frozenset()
			self.assertEqual(gated, set(expected), directory)
			self.assertTrue(set(methods.values()) <= {"row", "download", "other"}, directory)

	def test_an_ordinary_user_is_refused_every_row_method_on_every_document_method_route(self) -> None:
		ordinary = self.residue.user("docordinary", [])
		with fake_permissions(OTHER_ADMIN) as fake:
			count = 0
			for doctype, method in ROW_METHODS:
				for route in doc_method_routes(doctype, method):
					count += 1
					self.assert_refused(self.call(ordinary, route), (doctype, method, route[:2]))
					# The gate ran for this request, in this process's stand-in, before Frappe loaded any document.
					self.assertEqual(len(fake.consulted), count, (doctype, method, route[:2]))
			# A method of these DocTypes that returns no rows is not the gate's business: it is not even consulted.
			for doctype, method in (
				(DASHBOARD, "track_view"),
				(QUERY, "duplicate"),
				(QUERY, "download_results"),
			):
				for route in doc_method_routes(doctype, method):
					self.assertFalse(our_refusal(self.call(ordinary, route)), (doctype, method, route[:2]))
			self.assertEqual(len(fake.consulted), count)

	def test_a_row_reader_gets_the_dashboard_methods_within_the_budget_and_never_the_query_methods(
		self,
	) -> None:
		manager = self.residue.user("docmanager", ["AI Operations Manager"])
		with fake_permissions(OTHER_ADMIN) as fake:
			# The Builder's reads are administrator-only: refused before the budget is touched, on every route.
			for method in QUERY_ROW:
				for route in doc_method_routes(QUERY, method):
					self.assert_refused(self.call(manager, route), (method, route[:2]))
			consulted = len(fake.consulted)
			# The dashboard methods pass the gate within the budget. One budget of 20 calls a minute is shared by every wrapped
			# endpoint and every route: 14 distinct (method, route) calls, then 6 more.
			combos = [route for method in DASHBOARD_ROW for route in doc_method_routes(DASHBOARD, method)]
			self.assertEqual(len(combos), 14)
			for route in [*combos, *combos[:6]]:
				self.assert_not_refused_by_the_gate(self.call(manager, route), route[:2])
			self.assertEqual(len(fake.consulted), consulted + 20)
			# The 21st call is over the budget, whatever the route: each route is counted, so the gate read every one.
			for route in combos:
				response = self.call(manager, route)
				self.assertEqual(response.status, 429, (route[:2], response.body))

	def test_an_administrator_reads_every_row_method_with_no_budget(self) -> None:
		admin = self.residue.user("docadmin", ["System Manager"])
		with fake_permissions(admin.user) as fake:
			count = 0
			for doctype, method in ROW_METHODS:
				for route in doc_method_routes(doctype, method):
					count += 1
					self.assert_not_refused_by_the_gate(self.call(admin, route), (doctype, method, route[:2]))
			self.assertEqual(len(fake.consulted), count)
			# No counter applies to an administrator: far past the row reader's 20 calls a minute.
			route = doc_method_routes(QUERY, "execute")[2]
			for _ in range(25):
				self.assert_not_refused_by_the_gate(self.call(admin, route), route[:2])

	def test_a_method_name_that_cannot_be_resolved_is_refused_unless_the_caller_is_an_administrator(
		self,
	) -> None:
		ordinary = self.residue.user("docunknown", [])
		manager = self.residue.user("docunknownmgr", ["AI Operations Manager"])
		admin = self.residue.user("docunknownadm", ["System Manager"])
		document = {"doctype": QUERY, "name": "INS-DOC-1"}
		missing = (
			(
				"POST",
				"/api/method/run_doc_method",
				{"data": {"dt": QUERY, "dn": "INS-DOC-1"}},
			),  # no method at all
			("POST", "/api/method/run_doc_method", {"data": {"dt": QUERY, "dn": "INS-DOC-1", "method": ""}}),
			(
				"POST",
				"/api/v2/method/run_doc_method",
				{"json_body": {"method": ["execute"], "document": document}},
			),
			("POST", "/api/v2/method/run_doc_method", {"json_body": {"method": None, "document": document}}),
			("GET", f"/api/resource/{DASHBOARD}/INS-DOC-1", {"query": {"run_method": ""}}),
			("POST", "/", {"data": {"cmd": "run_doc_method", "dt": DASHBOARD, "dn": "INS-DOC-1"}}),
		)
		with fake_permissions(admin.user):
			for route in missing:
				with self.subTest(route=route[:2], kwargs=route[2]):
					self.assert_refused(self.call(ordinary, route), route[:2])
					self.assert_refused(self.call(manager, route), route[:2])
					self.assert_not_refused_by_the_gate(self.call(admin, route), route[:2])

	def test_the_gate_looks_at_every_candidate_doctype_and_leaves_other_doctypes_alone(self) -> None:
		ordinary = self.residue.user("docdecoy", [])
		with fake_permissions(OTHER_ADMIN) as fake:
			query = {"doctype": QUERY, "name": "INS-DOC-1"}
			# A decoy doctype in ``dt`` cannot shadow the real document in ``docs``, and the name is folded as Frappe's
			# database folds it (case and surrounding space).
			decoys = (
				(
					"POST",
					"/api/method/run_doc_method",
					{"data": {"dt": "ToDo", "docs": json.dumps(query), "method": "execute"}},
				),
				(
					"POST",
					"/api/method/run_doc_method",
					{"data": {"dt": "insights query v3 ", "dn": "x", "method": "execute"}},
				),
				(
					"POST",
					"/api/v2/method/run_doc_method",
					{
						"json_body": {
							"method": "execute",
							"document": {"doctype": "ToDo", "name": "x"},
							"data": query,
						}
					},
				),
			)
			for route in decoys:
				self.assert_refused(self.call(ordinary, route), route[:2])
			consulted = len(fake.consulted)
			self.assertEqual(consulted, len(decoys))
			# Other doctypes (and the same method names on them) are not gated, and Insights is not consulted for them.
			for method in ("execute", "get_count", "get_title"):
				for route in doc_method_routes("ToDo", method):
					self.assertFalse(our_refusal(self.call(ordinary, route)), (method, route[:2]))
			self.assertEqual(len(fake.consulted), consulted)

	def test_check_by_role_method_and_candidate_without_http(self) -> None:
		roles = {"ordinary": [], "manager": ["AI Operations Manager"], "admin": []}
		check = upstream_guard.check_insights_doc_methods
		for who, held in roles.items():
			with (
				fake_permissions("the.admin@example.test") as fake,
				patch.object(frappe, "get_roles", return_value=held),
				patch.object(upstream_guard, "_count_insights_row_minute", MagicMock()) as minute,
				patch.object(upstream_guard, "_count_insights_row_day", MagicMock()) as day,
			):
				fake.current = "the.admin@example.test" if who == "admin" else f"{who}@example.test"
				for doctype, method in ROW_METHODS:
					minute.reset_mock()
					day.reset_mock()
					allowed = who == "admin" or (who == "manager" and doctype == DASHBOARD)
					if allowed:
						check([doctype], [method])
					else:
						with self.assertRaises(frappe.PermissionError, msg=(who, doctype, method)):
							check([doctype], [method])
					counted = 1 if who == "manager" and doctype == DASHBOARD else 0
					self.assertEqual(
						(minute.call_count, day.call_count), (counted, counted), (who, doctype, method)
					)
				# The strictest candidate wins: a decoy Dashboard cannot make a Query method a row reader's.
				if who == "admin":
					check([DASHBOARD, QUERY], ["get_distinct_column_values"])
				else:
					with self.assertRaises(frappe.PermissionError, msg=who):
						check([DASHBOARD, QUERY], ["get_distinct_column_values"])
				# Unresolvable names: an administrator only. A mix with a row method is gated as the row method (below).
				for methods in ([], [""], [" "], [None], [["execute"]], ["track_view", None]):
					if who == "admin":
						check([QUERY], methods)
					else:
						with self.assertRaises(frappe.PermissionError, msg=(who, methods)):
							check([QUERY], methods)
				if who != "admin":
					with self.assertRaises(frappe.PermissionError, msg=who):
						check(["  insights QUERY v3"], ["track_view", "execute"])
				# Not an Insights row method, or not an Insights DocType: nothing is asked of Insights.
				before = len(fake.consulted)
				for doctype, method in (
					(DASHBOARD, "track_view"),
					(QUERY, "download_results"),
					(QUERY, "duplicate"),
				):
					check([doctype], [method])
				check(["ToDo", None, 7], ["execute", None])
				check([], [])
				self.assertEqual(len(fake.consulted), before, who)


class InsightsRowDocMethodCandidateTest(BoundaryTestCase):
	"""``boundary.refuse_insights_row_doc_methods`` collects the candidate DocTypes before it asks ``upstream_guard``."""

	def collect(self, path: str, form: dict[str, Any]) -> list[Any]:
		"""The DocTypes handed to the Insights check. A runaway collection is cut off after 3 s, so a regression fails here
		instead of exhausting the runner (the first version of this function extended a list from a generator over itself)."""
		seen: list[Any] = []

		def record(doctypes: Any, methods: Any) -> None:
			seen.extend(doctypes)

		def timed_out(*_: Any) -> None:
			raise AssertionError("refuse_insights_row_doc_methods did not finish: the candidate list grows without end")

		with patch.object(upstream_guard, "check_insights_doc_methods", record):
			previous = signal.signal(signal.SIGALRM, timed_out)
			signal.setitimer(signal.ITIMER_REAL, 3)
			try:
				boundary.refuse_insights_row_doc_methods(path, form)
			finally:
				signal.setitimer(signal.ITIMER_REAL, 0)
				signal.signal(signal.SIGALRM, previous)
		return seen

	def test_a_request_that_names_a_doctype_finishes_with_each_candidate_once_raw_and_once_decoded(self) -> None:
		self.assertEqual(self.collect("/api/resource/ToDo/x", {}), ["ToDo", "ToDo", "ToDo", "ToDo"])
		self.assertEqual(self.collect("/", {"dt": "ToDo", "dn": "x"}), ["ToDo", "ToDo"])
		self.assertEqual(self.collect("/", {"cmd": "run_doc_method"}), [])

	def test_a_percent_encoded_insights_doctype_in_the_path_is_a_decoded_candidate(self) -> None:
		seen = self.collect("/api/resource/Insights%20Query%20v3/x", {})
		self.assertIn(QUERY, seen)
		self.assertIn("Insights%20Query%20v3", seen)
