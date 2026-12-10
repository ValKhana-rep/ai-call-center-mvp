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

	def _assert_refused_and_audited(
		self, response: object, correlation: dict[str, str], name: str, *, doctype: str = "AI Action Log"
	) -> None:
		self.assertEqual(getattr(response, "status", None), 403, getattr(response, "body", None))
		rows = self.residue.audit_by_correlation(correlation["X-Correlation-ID"])
		self.assertEqual(len(rows), 1, rows)
		row = rows[0]
		self.assertEqual(
			(row.action, row.outcome, row.target_doctype, row.target_name),
			("native_request", "denied", doctype, name),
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

	# --- round 5 (Neon R2): the method Frappe will execute is resolved; every candidate target is considered ---------

	def _run(
		self,
		verb: str,
		path: str,
		*,
		label: str,
		json_body: object = None,
		query: dict[str, str] | None = None,
	) -> tuple[object, dict[str, str]]:
		correlation = self.residue.correlation(label)
		headers = {**self._caller.auth, **ACCEPT, **correlation}
		return http(verb, path, headers=headers, json_body=json_body, query=query), correlation

	def _setup_caller(self, label: str) -> str:
		"""A token-authenticated System Manager (read, not write, on the protected log) and one protected row."""
		self._caller = self.residue.user(label, ["System Manager"])
		return self._protected_row(self._caller.user)

	def test_query_run_doc_method_with_docs_as_a_dict_or_a_json_string_is_refused_and_audited(self) -> None:
		"""Neon R2 #1: v1 ``run_doc_method(method, docs, ...)`` takes ONE document in ``docs`` (``handler.py:296-318``: a
		dict or a JSON string, ``frappe.parse_json``), which the target extraction read only as a list. QUERY ran it under
		``read`` permission."""
		name = self._setup_caller("pr49-r5-docs")
		for verb in ("QUERY", "POST"):
			for shape in ("dict", "json_string", "list", "json_string_list"):
				with self.subTest(verb=verb, shape=shape):
					document: object = {"doctype": "AI Action Log", "name": name}
					docs: object = {
						"dict": document,
						"json_string": json.dumps(document),
						"list": [document],
						"json_string_list": json.dumps([document]),
					}[shape]
					response, correlation = self._run(
						verb,
						"/api/method/run_doc_method",
						label=f"docs-{verb}-{shape}",
						json_body={"method": "add_comment", "docs": docs},
					)
					self._assert_refused_and_audited(response, correlation, name)

	def test_every_spelling_of_run_doc_method_is_refused_on_a_protected_doctype_and_audited(self) -> None:
		"""Neon R2 #2: the route did not decide the method. v1 ``/method/<path:m>`` runs ``m`` up to the first ``/``
		(``api/v1.py:36``), the handler accepts the shorthand and the dotted name, and a ``cmd`` form value is dispatched
		on any path before ``/api/`` routing (``app.py:122``). None of these matched the old route pattern."""
		name = self._setup_caller("pr49-r5-spelling")
		body = {"method": "add_comment", "docs": {"doctype": "AI Action Log", "name": name}}
		target = {"method": "add_comment", "dt": "AI Action Log", "dn": name}
		cases: list[tuple[str, str, dict[str, object]]] = [
			("QUERY", "/api/v1/method/run_doc_method", {"json_body": body}),
			("QUERY", "/api/method/frappe.handler.run_doc_method", {"json_body": body}),
			("QUERY", "/api/v1/method/frappe.handler.run_doc_method", {"json_body": body}),
			("QUERY", "/api/method/run_doc_method/extra", {"json_body": body}),
			("QUERY", "/api/v1/method/frappe.handler.run_doc_method/extra/more", {"json_body": body}),
			("QUERY", "/", {"query": {"cmd": "run_doc_method", **target}}),
			("QUERY", "/", {"query": {"cmd": "frappe.handler.run_doc_method", **target}}),
			("QUERY", "/api/resource/ToDo", {"query": {"cmd": "run_doc_method", **target}}),
			("QUERY", "/api/v2/document/ToDo", {"query": {"cmd": "run_doc_method", **target}}),
			("POST", "/", {"json_body": {"cmd": "run_doc_method", **target}}),
		]
		for index, (verb, path, kwargs) in enumerate(cases):
			with self.subTest(verb=verb, path=path, via=sorted(kwargs)):
				response, correlation = self._run(
					verb,
					path,
					label=f"spelling-{index}",
					json_body=kwargs.get("json_body"),
					query=kwargs.get("query"),  # type: ignore[arg-type]
				)
				self._assert_refused_and_audited(response, correlation, name)

	def test_a_decoy_doctype_key_does_not_shadow_the_protected_document(self) -> None:
		"""Neon R2 #3: ``_native_target`` returned the first AUDITED target, so ``doctype=Contact`` (audited, not protected)
		shadowed ``document={AI Action Log}``, which Frappe's v2 ``run_doc_method`` actually runs. Every candidate is
		now considered and the audit row names the protected one."""
		name = self._setup_caller("pr49-r5-decoy")
		protected = {"doctype": "AI Action Log", "name": name}
		decoy = {"doctype": "Contact", "name": "PR49-DECOY"}
		cases: list[tuple[str, str, dict[str, object]]] = [
			(
				"QUERY",
				"/api/v2/method/run_doc_method",
				{"doctype": "Contact", "method": "add_comment", "document": protected},
			),
			(
				"POST",
				"/api/v2/method/run_doc_method",
				{"doctype": "Contact", "method": "add_comment", "document": json.dumps(protected)},
			),
			(
				"QUERY",
				"/api/v2/method/run_doc_method",
				{"doctype": "ToDo", "method": "x", "document": protected},
			),
			(
				"QUERY",
				"/api/method/run_doc_method",
				{"method": "add_comment", "dt": "Contact", "docs": protected},
			),
			(
				"QUERY",
				"/api/method/run_doc_method",
				{"method": "add_comment", "dt": "Contact", "dn": "PR49-DECOY", "docs": json.dumps(protected)},
			),
			("QUERY", "/api/method/run_doc_method", {"method": "add_comment", "docs": [decoy, protected]}),
			(
				"QUERY",
				"/api/method/run_doc_method",
				{"method": "add_comment", "docs": [decoy] * 300 + [protected]},
			),
			(
				"QUERY",
				"/api/method/run_doc_method",
				{"method": "add_comment", "doc": decoy, "docs": protected},
			),
			# The path names an unprotected doctype and the form the protected one: both are candidates.
			(
				"QUERY",
				"/api/resource/Contact/PR49-DECOY",
				{"run_method": "add_comment", "dt": "AI Action Log", "dn": name},
			),
			# A DocType name's case and trailing space must not hide it (MariaDB compares them loosely).
			(
				"QUERY",
				"/api/method/run_doc_method",
				{"method": "add_comment", "dt": "ai action log", "dn": name},
			),
			(
				"QUERY",
				"/api/method/run_doc_method",
				{"method": "add_comment", "dt": "AI Action Log ", "dn": name},
			),
		]
		for index, (verb, path, body) in enumerate(cases):
			with self.subTest(verb=verb, path=path, body=sorted(body)):
				response, correlation = self._run(verb, path, label=f"decoy-{index}", json_body=body)
				self._assert_refused_and_audited(response, correlation, name)

	def test_a_document_method_on_a_protected_doctype_is_refused_for_every_verb(self) -> None:
		"""Opus R2 info note, closed by the same resolver: GET and POST reach these routes with ``read`` permission only
		(v1 ``run_doc_method`` checks ``read`` for every verb, ``handler.py:313-318``; v2 GET maps to ``read``)."""
		name = self._setup_caller("pr49-r5-verbs")
		document = {"doctype": "AI Action Log", "name": name}
		cases: list[tuple[str, str, dict[str, object]]] = [
			(
				"GET",
				"/api/method/run_doc_method",
				{"query": {"method": "add_comment", "dt": "AI Action Log", "dn": name}},
			),
			(
				"POST",
				"/api/method/run_doc_method",
				{"json_body": {"method": "add_comment", "dt": "AI Action Log", "dn": name}},
			),
			("GET", f"/api/v2/document/AI Action Log/{name}/method/add_comment/", {}),
			("GET", f"/api/resource/AI Action Log/{name}", {"query": {"run_method": "add_comment"}}),
			(
				"GET",
				"/api/v2/method/run_doc_method",
				{"query": {"method": "add_comment", "document": json.dumps(document)}},
			),
		]
		for index, (verb, path, kwargs) in enumerate(cases):
			with self.subTest(verb=verb, path=path):
				response, correlation = self._run(
					verb,
					path,
					label=f"verbs-{index}",
					json_body=kwargs.get("json_body"),
					query=kwargs.get("query"),  # type: ignore[arg-type]
				)
				self._assert_refused_and_audited(response, correlation, name)
		# A plain read of the record is not a document method and is not touched.
		response, correlation = self._run("GET", f"/api/resource/AI Action Log/{name}", label="verbs-read")
		self.assertEqual(getattr(response, "status", None), 200, getattr(response, "body", None))
		self.assertEqual(self.residue.audit_by_correlation(correlation["X-Correlation-ID"]), [])

	def test_an_unprotected_document_is_not_refused_under_any_spelling(self) -> None:
		self._setup_caller("pr49-r5-unprotected")
		missing = {"doctype": "ToDo", "name": "PR49-R5-NO-SUCH-TODO"}
		for index, (verb, path, kwargs) in enumerate(
			(
				(
					"QUERY",
					"/api/v1/method/run_doc_method",
					{"json_body": {"method": "get_title", "docs": missing}},
				),
				(
					"QUERY",
					"/api/method/frappe.handler.run_doc_method",
					{"json_body": {"method": "get_title", "docs": missing}},
				),
				(
					"QUERY",
					"/",
					{
						"query": {
							"cmd": "run_doc_method",
							"method": "get_title",
							"dt": "ToDo",
							"dn": "PR49-R5-NO-SUCH-TODO",
						}
					},
				),
			)
		):
			with self.subTest(verb=verb, path=path):
				response, correlation = self._run(
					verb,
					path,
					label=f"unprot-{index}",
					json_body=kwargs.get("json_body"),
					query=kwargs.get("query"),  # type: ignore[arg-type]
				)
				# Frappe answers (the record does not exist); the boundary refused nothing. ToDo is not an audited
				# DocType, so a wrong refusal would leave no audit row either: the status must not be the 403 as well.
				self.assertNotEqual(getattr(response, "status", None), 403, getattr(response, "body", None))
				self.assertEqual(self.residue.audit_by_correlation(correlation["X-Correlation-ID"]), [])

	def test_a_json_string_document_naming_a_protected_single_is_refused_and_audited(self) -> None:
		"""Opus R3 H-1: ``frappe.parse_json('"AI Settings"')`` is the str ``AI Settings`` and ``frappe.get_doc`` loads that
		Single (v1 ``docs``, ``handler.py:310-311``; v2 ``document``, ``api/v2.py:253-254``). A System Manager reads it, so
		the method ran with no refusal and no audit row."""
		self._setup_caller("pr49-r6-single")
		cases = (
			("QUERY", "/api/method/run_doc_method", "docs", "AI Settings", "AI Settings"),
			(
				"POST",
				"/api/method/run_doc_method",
				"docs",
				"AI Automation Settings",
				"AI Automation Settings",
			),
			("GET", "/api/method/run_doc_method", "docs", "ai settings ", "AI Settings"),
			("QUERY", "/api/v2/method/run_doc_method", "document", "AI Settings", "AI Settings"),
			(
				"GET",
				"/api/v2/method/run_doc_method",
				"document",
				"AI Automation Settings",
				"AI Automation Settings",
			),
		)
		for index, (verb, path, key, spelled, canonical) in enumerate(cases):
			with self.subTest(verb=verb, path=path, key=key, doctype=spelled):
				payload = {"method": "add_comment", key: json.dumps(spelled)}
				response, correlation = self._run(
					verb,
					path,
					label=f"single-{index}",
					json_body=None if verb == "GET" else payload,
					query=payload if verb == "GET" else None,
				)
				self._assert_refused_and_audited(response, correlation, canonical, doctype=canonical)

	def test_protected_document_target_collects_every_candidate(self) -> None:
		protected = {"doctype": "AI Action Log", "name": "AAL-1"}
		cases: list[tuple[str, dict[str, object], tuple[str, str | None] | None]] = [
			("/api/method/run_doc_method", {"docs": protected}, ("AI Action Log", "AAL-1")),
			("/api/method/run_doc_method", {"docs": json.dumps(protected)}, ("AI Action Log", "AAL-1")),
			(
				"/api/method/run_doc_method",
				{"docs": [{"doctype": "Contact"}] * 500 + [protected]},
				("AI Action Log", "AAL-1"),
			),
			(
				"/api/method/run_doc_method",
				{"dt": "AI Action Log", "dn": "AAL-2"},
				("AI Action Log", "AAL-2"),
			),
			(
				"/api/method/run_doc_method",
				{"doctype": "Contact", "dt": "AI Action Log", "dn": "AAL-2"},
				("AI Action Log", "AAL-2"),
			),
			(
				"/api/v2/method/run_doc_method",
				{"doctype": "Contact", "document": protected},
				("AI Action Log", "AAL-1"),
			),
			("/api/resource/AI Settings/AI Settings", {}, ("AI Settings", "AI Settings")),
			("/api/v2/document/AI Settings/AI Settings/method/x/", {}, ("AI Settings", "AI Settings")),
			(
				"/api/method/run_doc_method",
				{"dt": "ai settings ", "dn": "AI Settings"},
				("AI Settings", "AI Settings"),
			),
			("/api/method/run_doc_method", {"docs": {"doctype": "Contact", "name": "C"}}, None),
			("/api/method/run_doc_method", {"docs": "not json", "document": 5, "doc": [1, 2]}, None),
			("/api/resource/ToDo/x", {}, None),
			# A JSON string literal is a Single named by it (`frappe.parse_json` then `get_doc(str)`), under every key.
			(
				"/api/method/run_doc_method",
				{"docs": json.dumps("AI Settings")},
				("AI Settings", "AI Settings"),
			),
			(
				"/api/v2/method/run_doc_method",
				{"document": json.dumps("AI Settings")},
				("AI Settings", "AI Settings"),
			),
			(
				"/api/method/run_doc_method",
				{"doc": json.dumps("AI Automation Settings")},
				("AI Automation Settings",) * 2,
			),
			(
				"/api/method/run_doc_method",
				{"data": json.dumps(" ai settings ")},
				("AI Settings", "AI Settings"),
			),
			("/api/method/run_doc_method", {"docs": json.dumps("Contact")}, None),
			# Not valid JSON: Frappe's `orjson.loads` raises before `get_doc`, so it is not a candidate; a string of a
			# string, or a list of strings, is not a document either.
			("/api/method/run_doc_method", {"docs": "AI Settings"}, None),
			("/api/method/run_doc_method", {"docs": json.dumps(json.dumps("AI Settings"))}, None),
			("/api/method/run_doc_method", {"docs": json.dumps(["AI Settings"])}, None),
		]
		for path, form, expected in cases:
			with self.subTest(path=path, form=str(form)[:80]):
				self.assertEqual(boundary._protected_document_target(path, form), expected)

	def test_alias_resolution_follows_frappes_own_lookup(self) -> None:
		self.assertTrue(boundary._is_run_doc_method_alias("frappe.handler.run_doc_method"))
		self.assertFalse(boundary._is_run_doc_method_alias("frappe.ping"))
		self.assertFalse(boundary._is_run_doc_method_alias("no_such_app.module.run_doc_method"))
		self.assertFalse(boundary._is_run_doc_method_alias("frappe.no_such_module.run_doc_method"))
		self.assertFalse(boundary._is_run_doc_method_alias("not_dotted"))
		# An ``override_whitelisted_methods`` entry changes what Frappe runs for a name (``handler.py:59``): resolved.
		with mock.patch.object(
			frappe, "override_whitelisted_method", return_value="frappe.handler.run_doc_method"
		):
			self.assertTrue(boundary._is_run_doc_method_alias("frappe.ping"))
		# ...to the handler's shorthand too (a bare name is resolved from the handler's globals), and only to the runner.
		with mock.patch.object(frappe, "override_whitelisted_method", return_value="run_doc_method"):
			self.assertTrue(boundary._is_run_doc_method_alias("frappe.ping"))
			self.assertTrue(boundary._is_run_doc_method_alias("ping"))
		with mock.patch.object(frappe, "override_whitelisted_method", return_value="login"):
			self.assertFalse(boundary._is_run_doc_method_alias("ping"))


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
		path: str | None = None,
		form: dict[str, object] | None = None,
	) -> None:
		def header(name: str) -> str | None:
			if name == "Authorization":
				return authorization
			return token if name == boundary.CSRF_HEADER_NAME else None

		request = SimpleNamespace(method="QUERY", path=path or self.PATH, form={})
		session = frappe._dict(user=self.USER, sid=sid, data={"csrf_token": session_token})
		with (
			mock.patch.object(frappe, "request", request, create=True),
			mock.patch.object(frappe.local, "form_dict", form or {}, create=True),
			mock.patch.object(frappe, "session", session),
			mock.patch.object(frappe, "get_request_header", side_effect=header),
		):
			boundary.refuse_query_doc_methods(None)

	def test_cookie_session_on_a_cmd_dispatched_route_needs_the_csrf_token(self) -> None:
		"""Neon R2 #2: a ``cmd`` form value is dispatched on any path (``app.py:122``) and every spelling of
		``run_doc_method`` is one method, so the cookie-session CSRF rule applies to all of them, not to one URL."""
		routes = (
			("/", {"cmd": "run_doc_method"}),
			("/", {"cmd": "frappe.handler.run_doc_method"}),
			("/api/resource/ToDo", {"cmd": "run_doc_method"}),
			("/api/v2/document/ToDo", {"cmd": "frappe.handler.run_doc_method"}),
			("/api/v1/method/run_doc_method", {}),
			("/api/method/frappe.handler.run_doc_method", {}),
			("/api/v1/method/frappe.handler.run_doc_method", {}),
			("/api/method/run_doc_method/extra", {}),
		)
		for path, form in routes:
			with self.subTest(path=path, form=form):
				with self.assertRaises(frappe.PermissionError):
					self._call(token=None, path=path, form=dict(form))
				with self.assertRaises(frappe.PermissionError):
					self._call(token="wrong", path=path, form=dict(form))
				self._call(token="good-csrf-token", path=path, form=dict(form))  # the token passes
				# A token-authenticated caller (sid is the user name) is not checked here.
				self._call(token=None, path=path, form=dict(form), sid=self.USER)

	def test_a_cmd_that_names_another_method_is_not_a_document_method(self) -> None:
		"""``cmd`` wins on every path: a document-method URL with ``cmd=frappe.ping`` runs ``ping`` and needs no token."""
		self._call(token=None, path=self.PATH, form={"cmd": "frappe.ping"})
		self._call(token=None, path="/api/v2/method/run_doc_method", form={"cmd": "frappe.ping"})

	def test_http_cookie_session_without_csrf_on_a_cmd_dispatched_route_is_403(self) -> None:
		_principal, desk = self.desk("pr49-cmd-csrf", ["System Manager"])
		cookie_only = {"Cookie": desk["Cookie"], **ACCEPT}
		target = {
			"method": "get_title",
			"dt": "ToDo",
			"dn": "PR49-CSRF",
		}  # a missing ToDo: only the guard answers 403
		for path, query in (
			("/", {"cmd": "run_doc_method", **target}),
			("/", {"cmd": "frappe.handler.run_doc_method", **target}),
			("/api/resource/ToDo", {"cmd": "run_doc_method", **target}),
			("/api/v1/method/run_doc_method", target),
			("/api/method/frappe.handler.run_doc_method", target),
			("/api/v1/method/frappe.handler.run_doc_method", target),
			("/api/method/run_doc_method/extra", target),
		):
			with self.subTest(path=path, query=sorted(query)):
				response = http("QUERY", path, headers=cookie_only, query=query)
				self.assertEqual(response.status, 403, response.body)
				# Positive control: the same request with the session CSRF token passes the check (the missing ToDo is
				# Frappe's own answer, not a 403).
				with_token = http("QUERY", path, headers={**desk, **ACCEPT}, query=query)
				self.assertNotEqual(with_token.status, 403, with_token.body)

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
