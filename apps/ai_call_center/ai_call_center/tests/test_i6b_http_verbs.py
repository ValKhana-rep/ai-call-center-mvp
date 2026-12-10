"""I6b: QUERY method routes classify as POST (council D1), without a Frappe site.

Pure: :mod:`ai_call_center.http_verbs` imports nothing from Frappe. Frappe v16.65 routes QUERY to document methods on
the routes listed in ``DOC_METHOD_ROUTES``; the paths below are the ones those rules register (``api/v1.py:153``,
``api/v2.py:313, 326``), plus the read-only shapes that must stay reads.

Run without bench: ``python -I -m unittest ai_call_center.tests.test_i6b_http_verbs`` with ``apps/ai_call_center``
on ``sys.path``.
"""

from __future__ import annotations

import unittest

from ai_call_center import http_verbs

DOC_METHOD_PATHS = (
	"/api/v1/resource/HD Ticket/HD-0001/",
	"/api/resource/HD Ticket/HD-0001",
	"/api/v2/document/HD Ticket/HD-0001/method/get_assignees/",
	"/api/v2/document/HD Ticket/HD-0001/method/get_assignees",
	"/api/method/run_doc_method",
	"/api/v2/method/run_doc_method",
)

READ_PATHS = (
	"/api/resource/HD Ticket",
	"/api/v2/document/HD Ticket",
	"/api/v2/doctype/HD Ticket/count",
	"/api/method/ai_call_center.api.management_read.list_proposals",
)


class QueryDocMethodRouteTests(unittest.TestCase):
	def test_every_doc_method_shape_is_a_doc_method_route(self) -> None:
		for path in DOC_METHOD_PATHS:
			with self.subTest(path=path):
				self.assertTrue(http_verbs.is_doc_method_route(path))

	def test_read_only_shapes_are_not_doc_method_routes(self) -> None:
		for path in READ_PATHS:
			with self.subTest(path=path):
				self.assertFalse(http_verbs.is_doc_method_route(path))

	def test_query_doc_method_is_detected_on_each_shape(self) -> None:
		for path in DOC_METHOD_PATHS:
			with self.subTest(path=path):
				self.assertTrue(http_verbs.is_query_doc_method("QUERY", path))
				self.assertTrue(http_verbs.is_query_doc_method("query", path))

	def test_query_on_a_read_shape_is_not_a_doc_method(self) -> None:
		for path in READ_PATHS:
			with self.subTest(path=path):
				self.assertFalse(http_verbs.is_query_doc_method("QUERY", path))


class ClassifyTests(unittest.TestCase):
	def test_query_doc_method_classifies_as_write_like_post(self) -> None:
		for path in DOC_METHOD_PATHS:
			with self.subTest(path=path):
				self.assertEqual(http_verbs.classify("QUERY", path), "write")
				self.assertEqual(http_verbs.classify("QUERY", path), http_verbs.classify("POST", path))

	def test_query_read_shape_stays_a_read_like_get(self) -> None:
		for path in READ_PATHS:
			with self.subTest(path=path):
				self.assertEqual(http_verbs.classify("QUERY", path), "read")
				self.assertEqual(http_verbs.classify("QUERY", path), http_verbs.classify("GET", path))

	def test_write_verbs_and_unknown_verbs_are_writes(self) -> None:
		for verb in ("POST", "PUT", "PATCH", "DELETE", "PROPFIND", ""):
			with self.subTest(verb=verb):
				self.assertEqual(http_verbs.classify(verb, "/api/resource/HD Ticket"), "write")

	def test_read_verbs_are_reads(self) -> None:
		for verb in ("GET", "HEAD", "OPTIONS"):
			with self.subTest(verb=verb):
				self.assertEqual(http_verbs.classify(verb, "/api/resource/HD Ticket"), "read")

	def test_none_inputs_fail_closed(self) -> None:
		self.assertEqual(http_verbs.classify(None, None), "write")
		self.assertFalse(http_verbs.is_query_doc_method(None, None))


class CsrfRuleTests(unittest.TestCase):
	def test_cookie_session_query_doc_method_needs_the_csrf_token(self) -> None:
		for path in DOC_METHOD_PATHS:
			with self.subTest(path=path):
				self.assertTrue(http_verbs.query_doc_method_needs_csrf("QUERY", path, cookie_session=True))

	def test_token_authenticated_caller_is_not_checked_here(self) -> None:
		self.assertFalse(
			http_verbs.query_doc_method_needs_csrf("QUERY", DOC_METHOD_PATHS[0], cookie_session=False)
		)

	def test_query_read_needs_no_csrf_even_for_a_cookie_session(self) -> None:
		self.assertFalse(http_verbs.query_doc_method_needs_csrf("QUERY", READ_PATHS[0], cookie_session=True))


# Every spelling under which Frappe 16.65 dispatches the document-method runner (``handler.run_doc_method``, the v2 route
# function of the same name, the deprecated alias), for the RPC routes. None of them is matched by one URL pattern.
RUN_DOC_METHOD_RPC_PATHS = (
	"/api/method/run_doc_method",
	"/api/v1/method/run_doc_method",
	"/api/v2/method/run_doc_method",
	"/api/method/run_doc_method/",
	"/api/v2/method/run_doc_method/",
	"/api/method/frappe.handler.run_doc_method",
	"/api/v1/method/frappe.handler.run_doc_method",
	"/api/v2/method/frappe.handler.run_doc_method",
	"/api/method/run_doc_method/extra",
	"/api/v1/method/run_doc_method/extra/segments",
	"/api/method/frappe.handler.run_doc_method/extra",
	"/api/method/runserverobj",
	"/api/method/frappe.handler.runserverobj",
)

# Paths that carry no document method of their own: a ``cmd`` form value is still dispatched on every one of them
# (``frappe/app.py:122``).
ANY_PATHS = (
	"/",
	"/app/todo",
	"/api/resource/ToDo",
	"/api/v2/document/ToDo",
	"/api/v2/doctype/ToDo/count",
	"/api/method/ping",
	"/api/resource/ToDo/x/?",
)


class ResolvedMethodTests(unittest.TestCase):
	"""PR #49 round 5: the method Frappe will execute is resolved, not a URL matched."""

	def test_every_spelling_of_run_doc_method_is_a_document_method_for_every_verb(self) -> None:
		for path in RUN_DOC_METHOD_RPC_PATHS:
			for verb in ("QUERY", "POST", "GET", "HEAD", "PUT", "DELETE"):
				with self.subTest(verb=verb, path=path):
					self.assertTrue(http_verbs.runs_doc_method(verb, path))
			with self.subTest(path=path, rule="shape"):
				self.assertTrue(http_verbs.is_doc_method_route(path))
				self.assertTrue(http_verbs.is_query_doc_method("QUERY", path))
				self.assertTrue(http_verbs.query_doc_method_needs_csrf("QUERY", path, cookie_session=True))
				self.assertEqual(http_verbs.classify("QUERY", path), "write")

	def test_a_cmd_form_value_wins_on_any_path(self) -> None:
		for cmd in ("run_doc_method", "frappe.handler.run_doc_method", "runserverobj"):
			for path in (*ANY_PATHS, *RUN_DOC_METHOD_RPC_PATHS):
				with self.subTest(cmd=cmd, path=path):
					form = {"cmd": cmd}
					self.assertTrue(http_verbs.is_query_doc_method("QUERY", path, form))
					self.assertTrue(http_verbs.runs_doc_method("POST", path, form))
					self.assertTrue(
						http_verbs.query_doc_method_needs_csrf(
							"QUERY", path, cookie_session=True, form_dict=form
						)
					)
					self.assertEqual(http_verbs.classify("QUERY", path, form), "write")

	def test_a_cmd_that_is_another_method_hides_the_url_route(self) -> None:
		# Frappe dispatches ``cmd`` and never reads the URL: a document-method URL with ``cmd=ping`` runs ``ping``.
		form = {"cmd": "frappe.ping"}
		for path in (*DOC_METHOD_PATHS, *RUN_DOC_METHOD_RPC_PATHS):
			with self.subTest(path=path):
				self.assertFalse(http_verbs.runs_doc_method("QUERY", path, form))
				self.assertFalse(http_verbs.is_query_doc_method("QUERY", path, form))

	def test_an_empty_cmd_is_not_dispatched_and_the_url_decides(self) -> None:
		for cmd in ("", None, 0):
			with self.subTest(cmd=cmd):
				self.assertTrue(
					http_verbs.runs_doc_method("QUERY", "/api/method/run_doc_method", {"cmd": cmd})
				)
				self.assertFalse(http_verbs.runs_doc_method("QUERY", "/api/resource/ToDo", {"cmd": cmd}))

	def test_a_cmd_that_is_not_a_string_cannot_be_resolved_and_fails_closed(self) -> None:
		for cmd in (["run_doc_method"], {"a": 1}, 7, True):
			with self.subTest(cmd=cmd):
				self.assertTrue(http_verbs.runs_doc_method("QUERY", "/", {"cmd": cmd}))

	def test_other_methods_and_the_second_v1_segment_are_not_document_methods(self) -> None:
		for path in (
			"/api/method/ping",
			"/api/v1/method/frappe.client.get_list",
			"/api/v2/method/ToDo/get_title",
			"/api/method/ai_call_center.api.management_read.list_proposals",
			# v1 dispatches the FIRST segment only (api/v1.py:36): the rest is ignored.
			"/api/method/frappe.ping/run_doc_method",
			"/api/v1/method/ping/frappe.handler.run_doc_method",
			"/app/run_doc_method",
			"/run_doc_method",
		):
			with self.subTest(path=path):
				self.assertFalse(http_verbs.runs_doc_method("QUERY", path))

	def test_options_is_answered_before_any_dispatch(self) -> None:
		for path in (*RUN_DOC_METHOD_RPC_PATHS, *DOC_METHOD_PATHS):
			with self.subTest(path=path):
				self.assertFalse(http_verbs.runs_doc_method("OPTIONS", path))
		self.assertFalse(http_verbs.runs_doc_method("OPTIONS", "/", {"cmd": "run_doc_method"}))

	def test_v1_resource_routes_run_a_document_method_by_verb(self) -> None:
		path = "/api/resource/HD Ticket/HD-0001"
		for verb in ("POST", "QUERY"):
			with self.subTest(verb=verb):
				self.assertTrue(http_verbs.runs_doc_method(verb, path))
		# GET reads the document unless it carries ``run_method`` (api/v1.py:75); PUT and DELETE are update and delete.
		self.assertFalse(http_verbs.runs_doc_method("GET", path))
		self.assertFalse(http_verbs.runs_doc_method("GET", path, {"fields": "[]"}))
		self.assertTrue(http_verbs.runs_doc_method("GET", path, {"run_method": "add_comment"}))
		self.assertTrue(http_verbs.runs_doc_method("HEAD", path, {"run_method": "add_comment"}))
		for verb in ("PUT", "DELETE"):
			with self.subTest(verb=verb):
				self.assertFalse(http_verbs.runs_doc_method(verb, path, {"run_method": "x"}))
		# The collection routes (list, create) carry no document name.
		for verb in ("GET", "QUERY", "POST"):
			self.assertFalse(http_verbs.runs_doc_method(verb, "/api/resource/HD Ticket"))

	def test_v2_document_method_route_is_a_document_method_for_every_verb_but_options(self) -> None:
		path = "/api/v2/document/HD Ticket/HD-0001/method/get_assignees/"
		for verb in ("GET", "POST", "QUERY", "PUT"):
			with self.subTest(verb=verb):
				self.assertTrue(http_verbs.runs_doc_method(verb, path))

	def test_a_newline_in_the_path_does_not_end_the_match(self) -> None:
		for path in (
			"/api/resource/HD Ticket/HD-1\n/x",
			"/api/v2/document/HD Ticket/HD\n-1/method/add_comment/",
			"/api/v2/method/run_doc_method/\n",
		):
			with self.subTest(path=path):
				self.assertTrue(http_verbs.is_query_doc_method("QUERY", path))

	def test_the_alias_predicate_resolves_a_dotted_name_that_is_the_same_function(self) -> None:
		seen: list[str] = []

		def alias(name: str) -> bool:
			seen.append(name)
			return name == "some_app.reexport.run_doc_method"

		self.assertTrue(
			http_verbs.runs_doc_method("QUERY", "/api/method/some_app.reexport.run_doc_method", alias=alias)
		)
		self.assertTrue(
			http_verbs.runs_doc_method("QUERY", "/", {"cmd": "some_app.reexport.run_doc_method"}, alias=alias)
		)
		self.assertFalse(http_verbs.runs_doc_method("QUERY", "/api/method/frappe.ping", alias=alias))
		# A bare name is resolved too (an `override_whitelisted_methods` key can be one); known spellings need no lookup.
		seen.clear()
		self.assertFalse(http_verbs.runs_doc_method("QUERY", "/api/method/ping", alias=alias))
		self.assertEqual(seen, ["ping"])
		seen.clear()
		self.assertTrue(http_verbs.runs_doc_method("QUERY", "/api/method/run_doc_method", alias=alias))
		self.assertEqual(seen, [])

	def test_rpc_names_follow_frappes_dispatch_order(self) -> None:
		self.assertEqual(http_verbs.rpc_names("/api/method/a.b/c"), ("a.b",))
		self.assertEqual(http_verbs.rpc_names("/api/v1/method/a.b/c"), ("a.b",))
		self.assertEqual(http_verbs.rpc_names("/api/v2/method/ToDo/get_title"), ("ToDo", "get_title"))
		self.assertEqual(http_verbs.rpc_names("/api/method/a.b", {"cmd": "x.y"}), ("x.y",))
		self.assertEqual(http_verbs.rpc_names("/", {"cmd": "x.y"}), ("x.y",))
		self.assertEqual(http_verbs.rpc_names("/api/resource/ToDo"), ())


if __name__ == "__main__":
	unittest.main()
