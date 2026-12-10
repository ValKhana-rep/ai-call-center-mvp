"""PR #49 review (Sol, medium): QUERY document-method routes (Frappe 16.65) get the POST rules at the boundary.

Frappe 16.65 routes ``QUERY`` to the document-method handlers of ``/api/resource/<dt>/<name>/``,
``/api/v2/document/<dt>/<name>/method/<m>/`` and ``/api/v2/method/run_doc_method`` (``api/v1.py:153``, ``api/v2.py:313,
326``) and treats the verb as CSRF-safe (``auth.py:28``). ``boundary.refuse_query_doc_methods`` therefore refuses a
QUERY document method on a protected doctype (as the POST is refused) and requires the session CSRF token from a Desk
cookie session. Other QUERY requests (lists, counts) and token-authenticated callers are not touched.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

import frappe

from ai_call_center import boundary
from ai_call_center.boundary import PROTECTED_DOCTYPES
from ai_call_center.tests.support import http
from ai_call_center.tests.test_nod02c_management import ManagementTestCase

ACCEPT = {"Accept": "application/json"}


class QueryDocMethodSiteTests(ManagementTestCase):
	def test_query_doc_method_on_a_protected_doctype_is_refused_as_post_is(self) -> None:
		self.assertIn("AI Action Log", PROTECTED_DOCTYPES)
		# Token auth: no cookie CSRF involved.
		admin_like = self.residue.user("pr49-sysman", ["System Manager"])
		# A real protected record and a method that exists on every document (Document.add_comment, whitelisted):
		# Frappe resolves the method (404 "Method not found") before it checks permission, so a method the controller
		# lacks never reaches the refusal the POST is compared on. System Manager has read but not write on the log, so
		# the POST is a 403 (check_permission("write")) and the QUERY (mapped to "read" by Frappe) must be a 403 too.
		seed_correlation = self.residue.correlation("seed")["X-Correlation-ID"]
		row = boundary.log_action(
			action="pr49.seed",
			result_code="ok",
			outcome="success",
			actor=admin_like.user,
			correlation_id=seed_correlation,
		)
		frappe.db.commit()
		path = f"/api/v2/document/AI Action Log/{row.name}/method/add_comment/"
		query = http("QUERY", path, headers={**admin_like.auth, **self.residue.correlation("q")})
		post = http("POST", path, headers={**admin_like.auth, **self.residue.correlation("p")}, json_body={})
		self.assertEqual(query.status, 403, query.body)
		self.assertEqual(query.status, post.status, post.body)


class QueryCsrfSiteTests(ManagementTestCase):
	"""The cookie-session CSRF branch of ``boundary.refuse_query_doc_methods``."""

	PATH = "/api/v2/document/ToDo/PR49-CSRF/method/get_title/"

	def _call(
		self, *, token: str | None, session_token: str = "good-csrf-token", authorization: str | None = None
	) -> None:
		def header(name: str) -> str | None:
			if name == "Authorization":
				return authorization
			return token if name == boundary.CSRF_HEADER_NAME else None

		request = SimpleNamespace(method="QUERY", path=self.PATH, form={})
		session = SimpleNamespace(user="pr49-cookie@example.test", data={"csrf_token": session_token})
		with (
			mock.patch.object(frappe, "request", request, create=True),
			mock.patch.object(frappe, "session", session),
			mock.patch.object(frappe, "get_request_header", side_effect=header),
		):
			boundary.refuse_query_doc_methods(None)

	def test_cookie_session_without_the_csrf_token_is_refused(self) -> None:
		with self.assertRaises(frappe.PermissionError):
			self._call(token=None)

	def test_cookie_session_with_a_wrong_csrf_token_is_refused(self) -> None:
		with self.assertRaises(frappe.PermissionError):
			self._call(token="wrong")

	def test_non_ascii_csrf_header_is_refused_not_an_error(self) -> None:
		with self.assertRaises(frappe.PermissionError):
			self._call(token="tökén")

	def test_cookie_session_with_the_session_csrf_token_passes_the_check(self) -> None:
		self._call(token="good-csrf-token")  # no raise

	def test_token_authenticated_callers_are_not_checked_for_a_cookie_csrf_token(self) -> None:
		self._call(token=None, authorization="token key:secret")  # no raise: not a cookie session

	def test_a_read_only_query_is_not_a_document_method_and_needs_no_csrf_token(self) -> None:
		request = SimpleNamespace(method="QUERY", path="/api/v2/document/ToDo", form={})
		session = SimpleNamespace(user="pr49-cookie@example.test", data={"csrf_token": "good-csrf-token"})
		with (
			mock.patch.object(frappe, "request", request, create=True),
			mock.patch.object(frappe, "session", session),
			mock.patch.object(frappe, "get_request_header", return_value=None),
		):
			boundary.refuse_query_doc_methods(None)  # a list or count: no raise

	def test_http_query_doc_method_from_a_desk_cookie_without_csrf_is_403(self) -> None:
		_principal, desk = self.desk("pr49-csrf", ["System Manager"])
		cookie_only = {"Cookie": desk["Cookie"]}
		response = http("QUERY", self.PATH, headers={**cookie_only, **ACCEPT})
		self.assertEqual(response.status, 403, response.body)

	def test_http_query_list_from_a_desk_cookie_without_csrf_is_unchanged(self) -> None:
		_principal, desk = self.desk("pr49-list", ["System Manager"])
		cookie_only = {"Cookie": desk["Cookie"]}
		response = http("QUERY", "/api/resource/ToDo", headers={**cookie_only, **ACCEPT})
		self.assertEqual(response.status, 200, response.body)
