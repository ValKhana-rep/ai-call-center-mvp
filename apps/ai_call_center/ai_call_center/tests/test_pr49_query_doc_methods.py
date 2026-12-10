"""PR #49 review (Sol, medium): QUERY document-method routes (Frappe 16.65) get the POST rules at the boundary.

Frappe 16.65 routes ``QUERY`` to the document-method handlers of ``/api/resource/<dt>/<name>/``,
``/api/v2/document/<dt>/<name>/method/<m>/`` and ``/api/v2/method/run_doc_method`` (``api/v1.py:153``, ``api/v2.py:313,
326``) and treats the verb as CSRF-safe (``auth.py:28``). ``boundary.refuse_query_doc_methods`` therefore refuses a
QUERY document method on a protected doctype (as the POST is refused) and requires the session CSRF token from a Desk
cookie session. Other QUERY requests (lists, counts) and token-authenticated callers are not touched.

Round 4 (Neon review of PR #54, same code): ``run_doc_method`` of Frappe's v2 API names its document under the form key
``document`` (``api/v2.py:246``), which the target extraction now reads; and a Desk cookie session is recognized from
the session (a real ``sid``), not from the absence of an ``Authorization`` header, which Frappe ignores when it is not
``<scheme> <token>`` (``auth.py:645-657``).
"""

from __future__ import annotations

import json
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

	def _protected_row(self, principal_user: str) -> str:
		row = boundary.log_action(
			action="pr49.seed",
			result_code="ok",
			outcome="success",
			actor=principal_user,
			correlation_id=self.residue.correlation("seed")["X-Correlation-ID"],
		)
		frappe.db.commit()
		return str(row.name)

	def _assert_refused_and_audited(self, response: object, correlation: dict[str, str], name: str) -> None:
		self.assertEqual(getattr(response, "status", None), 403, getattr(response, "body", None))
		rows = self.residue.audit_by_correlation(correlation["X-Correlation-ID"])
		self.assertEqual(len(rows), 1, rows)
		row = rows[0]
		self.assertEqual(
			(row.action, row.outcome, row.target_doctype, row.target_name),
			("native_request", "denied", "AI Action Log", name),
		)

	def test_run_doc_method_with_the_document_key_on_a_protected_doctype_is_refused_and_audited(self) -> None:
		"""v2 ``run_doc_method(method, document, kwargs)`` takes the document under ``document`` (a dict or a JSON string),
		which the target extraction used to ignore: the QUERY (mapped to ``read`` by Frappe) ran under read permission and
		the refusal was not attributed to the protected record."""
		admin_like = self.residue.user("pr49-docmeth", ["System Manager"])
		name = self._protected_row(admin_like.user)
		for verb in ("QUERY", "POST"):
			for shape in ("dict", "json_string"):
				with self.subTest(verb=verb, shape=shape):
					document: object = {"doctype": "AI Action Log", "name": name}
					if shape == "json_string":
						document = json.dumps(document)
					correlation = self.residue.correlation(f"dm-{verb}-{shape}")
					response = http(
						verb,
						"/api/v2/method/run_doc_method",
						headers={**admin_like.auth, **correlation},
						json_body={"method": "add_comment", "document": document},
					)
					self._assert_refused_and_audited(response, correlation, name)

	def test_a_document_key_that_names_an_unprotected_doctype_is_not_refused_by_the_boundary(self) -> None:
		admin_like = self.residue.user("pr49-docmeth-todo", ["System Manager"])
		correlation = self.residue.correlation("dm-todo")
		response = http(
			"QUERY",
			"/api/v2/method/run_doc_method",
			headers={**admin_like.auth, **correlation},
			json_body={"method": "get_title", "document": {"doctype": "ToDo", "name": "PR49-NO-SUCH-TODO"}},
		)
		# Frappe's own answer (the record does not exist), not the boundary's refusal and no audit row.
		self.assertNotEqual(response.status, 403, response.body)
		self.assertEqual(self.residue.audit_by_correlation(correlation["X-Correlation-ID"]), [])

	def test_native_target_reads_the_document_key(self) -> None:
		path = "/api/v2/method/run_doc_method"
		for document in (
			{"doctype": "AI Action Log", "name": "AAL-1"},
			json.dumps({"doctype": "AI Action Log", "name": "AAL-1"}),
		):
			with (
				self.subTest(document=document),
				mock.patch.object(
					frappe.local, "form_dict", {"method": "add_comment", "document": document}, create=True
				),
			):
				self.assertEqual(
					boundary._native_target(SimpleNamespace(path=path, method="QUERY")),
					("AI Action Log", "AAL-1"),
				)


class QueryCsrfSiteTests(ManagementTestCase):
	"""The cookie-session CSRF branch of ``boundary.refuse_query_doc_methods``."""

	PATH = "/api/v2/document/ToDo/PR49-CSRF/method/get_title/"

	USER = "pr49-cookie@example.test"

	def _call(
		self,
		*,
		token: str | None,
		session_token: str = "good-csrf-token",
		authorization: str | None = None,
		sid: str = "cookie-sid-0123456789",
	) -> None:
		def header(name: str) -> str | None:
			if name == "Authorization":
				return authorization
			return token if name == boundary.CSRF_HEADER_NAME else None

		request = SimpleNamespace(method="QUERY", path=self.PATH, form={})
		session = frappe._dict(user=self.USER, sid=sid, data={"csrf_token": session_token})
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
		# API-key / OAuth authentication call frappe.set_user: the session sid is the user name (not a login sid).
		# No raise: not a cookie session.
		self._call(token=None, authorization="token key:secret", sid=self.USER)

	def test_a_junk_authorization_header_does_not_hide_the_cookie_session(self) -> None:
		"""Frappe ignores an ``Authorization`` value that is not ``<scheme> <token>`` and keeps the Desk cookie session
		(``auth.py:645-657``): the CSRF token is still required."""
		for authorization in ("x", "Bearer", "a b c"):
			with self.subTest(authorization=authorization), self.assertRaises(frappe.PermissionError):
				self._call(token=None, authorization=authorization)
		self._call(token="good-csrf-token", authorization="x")  # the token still passes

	def test_a_cookie_session_without_a_stored_csrf_token_is_refused(self) -> None:
		with self.assertRaises(frappe.PermissionError):
			self._call(token="anything", session_token="")

	def test_http_cookie_session_with_a_junk_authorization_header_and_no_csrf_is_403(self) -> None:
		_principal, desk = self.desk("pr49-junk-auth", ["System Manager"])
		headers = {"Cookie": desk["Cookie"], "Authorization": "x", **ACCEPT}
		response = http("QUERY", self.PATH, headers=headers)
		self.assertEqual(response.status, 403, response.body)

	def test_a_read_only_query_is_not_a_document_method_and_needs_no_csrf_token(self) -> None:
		request = SimpleNamespace(method="QUERY", path="/api/v2/document/ToDo", form={})
		session = frappe._dict(
			user="pr49-cookie@example.test",
			sid="cookie-sid-0123456789",
			data={"csrf_token": "good-csrf-token"},
		)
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
