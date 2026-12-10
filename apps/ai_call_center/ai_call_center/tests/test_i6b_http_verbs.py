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


if __name__ == "__main__":
	unittest.main()
