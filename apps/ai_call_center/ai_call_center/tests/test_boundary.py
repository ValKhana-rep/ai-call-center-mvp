"""FND-02 boundary proofs over Frappe's real WSGI application (P3, P6, P7, P8, P9, OC-13, R1-R4).

Committing tests: each request runs on its own DB connection (see tests/support.py); everything a
test commits is removed in tearDown and the CI residue check asserts nothing is left behind.
"""

import logging
from unittest.mock import patch

import frappe
from frappe.core.doctype.user.user import generate_keys
from frappe.tests.utils import FrappeTestCase

from ai_call_center import (
	boundary,
	desk_guard,
	hooks,
	journal,
	setup_guard,
	staff_sessions,
	upload_guard,
	upstream_guard,
)
from ai_call_center.api import (  # operations: registers get_operation
	automation,
	kb,
	management_read,
	operations,
	testonly,
	ticket,
)
from ai_call_center.api import booking as booking_api  # registers the BOOK-03 methods
from ai_call_center.api import call_notify as call_notify_api  # registers the S1-9 notification methods
from ai_call_center.api import call_panel as call_panel_api  # registers the W8c and S1-9 methods
from ai_call_center.api import calls as calls_api  # registers the CALL-01 method
from ai_call_center.api import customer as customer_api  # registers the SEC-02f methods
from ai_call_center.api import handoff as handoff_api  # registers the HANDOFF-01 methods
from ai_call_center.api import management as management_api  # registers the NOD-02c methods
from ai_call_center.api import session as session_api  # imported: registers the SEC-02b methods
from ai_call_center.api import ticket_ref as ticket_ref_api  # registers the S3-9b find_my_ticket method
from ai_call_center.api import verification as verification_api  # registers the SEC-02e methods
from ai_call_center.boundary import AI_RECEPTIONIST
from ai_call_center.reexports import REEXPORTS
from ai_call_center.tests.support import (
	NATIVE_MCP_REFUSED,
	PUBLISHED_METHODS,
	Residue,
	assert_native_mcp_refused,
	bind_csrf_token,
	events_for,
	http,
	in_new_connection,
	operations_for,
	reset_ai_request_state,
	unique,
)

PING = "ai_call_center.api.ping"
SEARCH = "ai_call_center.api.kb.search_kb"
PROBE = "ai_call_center.api.testonly.journal_probe"
PROBE_PATH = f"/api/method/{PROBE}"
ERROR_KEYS = {"status", "code", "correlation_id", "retryable"}


class BoundaryTestCase(FrappeTestCase):
	def setUp(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		reset_ai_request_state()  # in-process calls leave request/denial state on the test thread
		self.addCleanup(reset_ai_request_state)
		self.residue = Residue()
		self.addCleanup(self.residue.cleanup)

	def assertError(self, response, status: int, code: str) -> dict:
		self.assertEqual(response.status, status, response.body)
		self.assertEqual(set(response.body), {"message"}, response.body)  # nothing else leaks
		message = response.message
		self.assertEqual(set(message), ERROR_KEYS, message)
		self.assertEqual(message["code"], code, message)
		self.assertIn(message["status"], ("rejected", "failed"))
		self.assertEqual(response.headers.get("X-Correlation-ID"), message["correlation_id"])
		return message

	def admin_auth(self) -> dict[str, str]:
		"""Token credentials for Administrator, removed again in cleanup."""
		secret = generate_keys("Administrator")["api_secret"]
		key = frappe.db.get_value("User", "Administrator", "api_key")
		frappe.db.commit()

		def revoke() -> None:
			frappe.db.rollback()
			frappe.db.set_value("User", "Administrator", "api_key", None)
			frappe.db.delete(
				"__Auth", {"doctype": "User", "name": "Administrator", "fieldname": "api_secret"}
			)
			frappe.db.commit()

		self.addCleanup(revoke)
		return {"Authorization": f"token {key}:{secret}"}

	def login(self, label: str, roles: list[str]) -> tuple[str, dict[str, str]]:
		password = frappe.generate_hash(length=24)
		user = self.residue.user(label, roles, keys=False, password=password)
		login = http("POST", "/api/method/login", data={"usr": user.user, "pwd": password})
		self.assertEqual(login.status, 200, login.body)
		return user.user, {"Cookie": f"sid={login.cookies['sid']}"}

	def assertOneDenialRow(self, correlation_id: str, **expected) -> dict:
		rows = self.residue.audit_by_correlation(correlation_id)
		self.assertEqual(len(rows), 1, rows)
		for key, value in expected.items():
			self.assertEqual(rows[0][key], value, (key, rows[0]))
		self.assertEqual(rows[0].policy_version, boundary.POLICY_VERSION)
		self.assertTrue(rows[0].timestamp)
		return rows[0]

	def own_todo(self, user: str, tag: str | None = None) -> str:
		"""A ToDo owned by and allocated to ``user`` (no like/assign notification), removed in cleanup."""
		tag = tag or unique("tag")
		frappe.set_user(user)
		try:
			todo = frappe.get_doc(
				{"doctype": "ToDo", "description": tag, "allocated_to": user, "assigned_by": user}
			).insert(ignore_permissions=True)
		finally:
			frappe.set_user("Administrator")
		frappe.db.commit()
		self.addCleanup(self._remove_todo, todo.name, tag)
		return todo.name

	def _remove_todo(self, todo: str, tag: str) -> None:
		frappe.db.rollback()
		frappe.db.delete("Comment", {"reference_doctype": "ToDo", "reference_name": todo})
		frappe.db.delete("Tag Link", {"document_type": "ToDo", "document_name": todo})
		frappe.db.delete("Tag", {"name": tag})
		# Frappe may notify about the ToDo; on a site without outgoing email that logs an Error Log row.
		notifications = frappe.get_all(
			"Notification Log", filters={"document_type": "ToDo", "document_name": todo}, pluck="name"
		)
		if notifications:
			frappe.db.delete(
				"Error Log",
				{"reference_doctype": "Notification Log", "reference_name": ["in", notifications]},
			)
			frappe.db.delete("Notification Log", {"name": ["in", notifications]})
		frappe.db.delete("ToDo", {"name": todo})
		frappe.db.commit()


class TestAuthBoundary(BoundaryTestCase):
	def test_service_user_key_health_and_read_tool_succeed(self) -> None:
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		corr = self.residue.correlation("ping")
		ping = http("GET", f"/api/method/{PING}", headers={**ai.auth, **corr})
		self.assertEqual(ping.status, 200, ping.body)
		self.assertEqual(ping.message["status"], "ok")
		self.assertEqual(ping.message["correlation_id"], corr["X-Correlation-ID"])
		self.assertEqual(ping.headers["X-Correlation-ID"], corr["X-Correlation-ID"])
		self.assertOneDenialRow(corr["X-Correlation-ID"], actor=ai.user, outcome="success", action="ping")

		session = self.residue.ai_session(ai)  # SEC-02b (S6): the AI principal presents an AI Session
		search = http(
			"GET", f"/api/method/{SEARCH}", headers={**ai.auth, **session}, query={"query": "Demo Clinic"}
		)
		self.assertEqual(search.status, 200, search.body)
		data = search.message["data"]
		titles = {item["title"] for item in data["items"]}
		self.assertIn("Demo Clinic: Hours and Location", titles)
		self.assertNotIn("Demo Clinic: Draft Seasonal Notice", titles)  # Draft never returned
		self.assertEqual(set(data), {"items", "next_cursor", "as_of"})
		self.assertEqual(
			set(data["items"][0]), {"article_id", "title", "excerpt", "modified", "published_on"}
		)

	def test_read_tool_pagination_and_field_validation(self) -> None:
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		auth = {**ai.auth, **self.residue.ai_session(ai)}  # SEC-02b (S6)
		first = http("GET", f"/api/method/{SEARCH}", headers=auth, query={"query": "Demo Clinic", "limit": 1})
		self.assertEqual(len(first.message["data"]["items"]), 1)
		cursor = first.message["data"]["next_cursor"]
		self.assertTrue(cursor)
		second = http(
			"GET",
			f"/api/method/{SEARCH}",
			headers=auth,
			query={"query": "Demo Clinic", "limit": 1, "cursor": cursor},
		)
		self.assertNotEqual(first.message["data"]["items"], second.message["data"]["items"])

		for query, reason in (
			({"query": "x", "role": "System Manager"}, "unknown_field"),
			({}, "missing_field"),
			({"query": "x" * 501}, "field_length"),
			({"query": "x", "limit": 101}, "field_range"),
			({"query": "x", "cursor": "not-a-cursor"}, "invalid_cursor"),
		):
			corr = self.residue.correlation("invalid")
			response = http("GET", f"/api/method/{SEARCH}", headers={**auth, **corr}, query=query)
			self.assertError(response, 400, "invalid_request")
			self.assertOneDenialRow(corr["X-Correlation-ID"], reason=reason, outcome="denied")

	def test_unauthenticated_framework_rejection_is_audited(self) -> None:
		# Phase-1 gap: without the hooks the framework answered 403 "not whitelisted", no audit row.
		corr = self.residue.correlation("anon")
		response = http("GET", f"/api/method/{PING}", headers=corr)
		self.assertError(response, 401, "unauthenticated")
		row = self.assertOneDenialRow(corr["X-Correlation-ID"], actor="Guest", reason="no_credentials")
		self.assertEqual(row.action, PING)
		self.assertEqual(row.outcome, "denied")

	def test_fresh_worker_denial_keeps_published_method_name(self) -> None:
		"""Round 5: a freshly started worker has imported no API module, so ``REGISTRY`` is empty when a
		request is denied before method resolution; the audit row still names the published method."""
		with patch.dict(boundary.REGISTRY, clear=True):
			corr = self.residue.correlation("fresh-worker")
			response = http("GET", f"/api/method/{PING}", headers=corr)
			self.assertEqual(boundary.REGISTRY, {})
		self.assertError(response, 401, "unauthenticated")
		self.assertOneDenialRow(corr["X-Correlation-ID"], action=PING, actor="Guest", outcome="denied")

	def test_invalid_and_disabled_credentials_are_indistinguishable(self) -> None:
		"""P3: sanitized reason; no unverified key state (not even the key's user) is leaked or logged."""
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		disabled = self.residue.user("disabled", [AI_RECEPTIONIST])
		frappe.db.set_value("User", disabled.user, "enabled", 0)
		frappe.db.commit()

		bodies = []
		for label, headers in (
			("bad-secret", {"Authorization": f"token {ai.api_key}:wrong-secret"}),
			("unknown-key", {"Authorization": "token no-such-key:no-such-secret"}),
			("disabled", disabled.auth),
		):
			corr = self.residue.correlation(label)
			response = http("GET", f"/api/method/{PING}", headers={**headers, **corr})
			message = self.assertError(response, 401, "unauthenticated")
			bodies.append({k: v for k, v in message.items() if k != "correlation_id"})
			row = self.assertOneDenialRow(
				corr["X-Correlation-ID"], actor="Guest", reason="credential_rejected"
			)
			for value in row.values():
				self.assertNotIn(ai.user, str(value))
				self.assertNotIn(disabled.user, str(value))
				self.assertNotIn(ai.api_key, str(value))
		self.assertEqual(bodies[0], bodies[1])
		self.assertEqual(bodies[1], bodies[2])

	def test_wrong_role_and_administrator_are_forbidden_and_audited(self) -> None:
		staff = self.residue.user("sales", ["Sales User"])
		corr = self.residue.correlation("role")
		self.assertError(http("GET", f"/api/method/{PING}", headers={**staff.auth, **corr}), 403, "forbidden")
		self.assertOneDenialRow(corr["X-Correlation-ID"], actor=staff.user, reason="role_missing")

		admin_secret = generate_keys("Administrator")["api_secret"]
		admin_key = frappe.db.get_value("User", "Administrator", "api_key")
		frappe.db.commit()
		try:
			corr = self.residue.correlation("admin")
			response = http(
				"GET",
				f"/api/method/{SEARCH}",
				headers={"Authorization": f"token {admin_key}:{admin_secret}", **corr},
				query={"query": "Demo"},
			)
			self.assertError(response, 403, "forbidden")
			self.assertOneDenialRow(
				corr["X-Correlation-ID"], actor="Administrator", reason="administrator_not_ai_principal"
			)
		finally:
			frappe.db.rollback()
			frappe.db.set_value("User", "Administrator", "api_key", None)
			frappe.db.delete(
				"__Auth", {"doctype": "User", "name": "Administrator", "fieldname": "api_secret"}
			)
			frappe.db.commit()

	def test_wrong_http_method_and_unknown_method(self) -> None:
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		corr = self.residue.correlation("verb")
		self.assertError(
			http("POST", f"/api/method/{PING}", headers={**ai.auth, **corr}), 405, "method_not_allowed"
		)
		self.assertOneDenialRow(corr["X-Correlation-ID"], reason="http_method_not_allowed")
		corr = self.residue.correlation("unknown")
		response = http("GET", "/api/method/ai_call_center.api.no_such_method", headers={**ai.auth, **corr})
		self.assertError(response, 404, "not_found")
		self.assertOneDenialRow(corr["X-Correlation-ID"], reason="unknown_method")

	def test_unresolved_target_name_is_never_recorded(self) -> None:
		"""Round 4 (A): a requested target that is not a published covered method is recorded as
		``(unresolved)`` in the audit row ``action`` and in the throttle log line (as in the diagnostic);
		the request-chosen name (a synthetic marker) reaches neither, via the URL path or ``cmd``."""
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		marker = unique("unresolved-marker")
		target = f"ai_call_center.api.{marker}"
		requests = (
			(f"/api/method/{target}", 404, "not_found"),
			(f"/?cmd={target}", 404, "route_not_supported"),
		)
		for path, status, code in requests:
			corr = self.residue.correlation("unresolved")
			response = http("GET", path, headers={**ai.auth, **corr})
			self.assertError(response, status, code)
			row = self.assertOneDenialRow(corr["X-Correlation-ID"], action=boundary.UNRESOLVED_METHOD)
			self.assertNotIn(marker, frappe.as_json(row))

		# Throttled (limit 1): the first request is counted, the second rejected and only logged.
		throttled_ai = self.residue.user("ai-throttled", [AI_RECEPTIONIST])
		observe = patch.object(boundary, "observe_throttle", wraps=boundary.observe_throttle)
		with (
			patch.object(boundary, "ai_rate_limit", return_value=1),
			observe as observed,
			self.assertLogs(boundary.throttle_logger(), level="WARNING") as logs,
		):
			for path, _status, _code in requests:
				corr = self.residue.correlation("unresolved-throttle")
				last = http("GET", path, headers={**throttled_ai.auth, **corr})
		self.assertError(last, 429, "rate_limited")
		self.assertEqual(self.residue.audit_by_correlation(corr["X-Correlation-ID"]), [])
		self.assertEqual(observed.call_count, 1)
		self.assertEqual(len(logs.output), 1, logs.output)  # the line the real request wrote
		line = "\n".join(logs.output)
		self.assertIn(boundary.UNRESOLVED_METHOD, line)
		self.assertNotIn(marker, line)
		frappe.db.rollback()
		rows = frappe.get_all(
			"AI Action Log", filters={"actor": ["in", [ai.user, throttled_ai.user]]}, fields=["*"]
		)
		self.assertTrue(rows)
		self.assertNotIn(marker, frappe.as_json(rows))

	def test_expired_session_is_unauthenticated_with_reason_and_audit(self) -> None:
		"""P8: a real login session that expires is rejected as unauthenticated (session_expired)."""
		password = frappe.generate_hash(length=24)
		staff = self.residue.user("agent", ["Agent"], keys=False, password=password)
		login = http("POST", "/api/method/login", data={"usr": staff.user, "pwd": password})
		self.assertEqual(login.status, 200, login.body)
		sid = login.cookies["sid"]
		cookie = {"Cookie": f"sid={sid}"}
		ok = http("GET", f"/api/method/{SEARCH}", headers=cookie, query={"query": "Demo"})
		self.assertEqual(ok.status, 200, ok.body)

		frappe.sessions.delete_session(sid, reason="Session Expired")
		frappe.db.commit()
		corr = self.residue.correlation("expired")
		response = http("GET", f"/api/method/{SEARCH}", headers={**cookie, **corr}, query={"query": "Demo"})
		self.assertError(response, 401, "session_expired")
		self.assertOneDenialRow(corr["X-Correlation-ID"], actor="Guest", reason="session_expired")

	def test_disabled_user_with_open_session_is_unauthenticated(self) -> None:
		"""Documented reason ``user_disabled``: the session stays open, the boundary re-reads the user."""
		user, cookie = self.login("agent", ["Agent"])
		self.assertEqual(
			http("GET", f"/api/method/{SEARCH}", headers=cookie, query={"query": "Demo"}).status, 200
		)
		frappe.db.set_value("User", user, "enabled", 0)  # no controller hooks: the session is kept
		frappe.db.commit()
		corr = self.residue.correlation("disabled-session")
		response = http("GET", f"/api/method/{SEARCH}", headers={**cookie, **corr}, query={"query": "Demo"})
		self.assertError(response, 401, "unauthenticated")
		self.assertOneDenialRow(
			corr["X-Correlation-ID"], actor=user, reason="user_disabled", outcome="denied"
		)


class TestRejectedBeforeBoundaryHooks(BoundaryTestCase):
	"""R1 (P7): covered requests Frappe rejects inside ``init_request``, before any ``before_request``
	hook runs, still get the stable envelope and exactly one durable audit row."""

	def test_cookie_session_post_without_csrf_token(self) -> None:
		user, cookie = self.login("agent", ["Agent"])
		sid = cookie["Cookie"].removeprefix("sid=")
		# What loading /desk does (frappe.sessions.get_csrf_token): bind a CSRF token to the session.
		token = frappe.generate_hash()
		bind_csrf_token(sid, token)

		corr = self.residue.correlation("csrf")
		response = http("POST", PROBE_PATH, headers={**cookie, **corr}, json_body={"title": unique("note")})
		self.assertError(response, 401, "unauthenticated")
		row = self.assertOneDenialRow(corr["X-Correlation-ID"], action=PROBE, outcome="denied")
		self.assertEqual(row.reason, "credential_rejected")
		self.assertEqual(operations_for(user), [])

		# Control: with the session's token the same request passes Frappe and reaches the boundary.
		corr = self.residue.correlation("csrf-ok")
		response = http(
			"POST",
			PROBE_PATH,
			headers={**cookie, **corr, "X-Frappe-CSRF-Token": token},
			json_body={"title": unique("note")},
		)
		self.assertError(response, 403, "forbidden")
		self.assertOneDenialRow(corr["X-Correlation-ID"], actor=user, reason="role_missing")

	def test_malformed_json_body(self) -> None:
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		corr = self.residue.correlation("badjson")
		response = http(
			"POST",
			PROBE_PATH,
			headers={**ai.auth, **corr, "Idempotency-Key": unique("key")},
			data='{"title": ',
			content_type="application/json",
		)
		self.assertError(response, 400, "invalid_request")
		self.assertOneDenialRow(corr["X-Correlation-ID"], action=PROBE, outcome="denied")
		self.assertEqual(operations_for(ai.user), [])


class TestRouteAliases(BoundaryTestCase):
	"""P6: one canonical v1 route pair is served; every other dispatch alias is rejected uniformly."""

	SERVED = (f"/api/method/{PING}", f"/api/v1/method/{PING}", f"/api/method/{PING}/")
	REJECTED = (
		f"/api/v2/method/{PING}",
		f"/api/method/{PING}/extra",
		f"/?cmd={PING}",
		f"/api/method/frappe.ping?cmd={PING}",
		"/api/v2/method/AI Operation/validate",
	)

	def test_served_aliases_behave_identically(self) -> None:
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		staff = self.residue.user("sales", ["Sales User"])
		for path in self.SERVED:
			ok = http("GET", path, headers=ai.auth)
			self.assertEqual(ok.status, 200, (path, ok.body))
			self.assertEqual(set(ok.message), {"status", "correlation_id", "data"}, path)
			for headers, status, code in (({}, 401, "unauthenticated"), (staff.auth, 403, "forbidden")):
				corr = self.residue.correlation("alias")
				self.assertError(http("GET", path, headers={**headers, **corr}), status, code)
				self.assertOneDenialRow(corr["X-Correlation-ID"])

	def test_other_aliases_are_rejected_enveloped_and_audited(self) -> None:
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		for path in self.REJECTED:
			corr = self.residue.correlation("rejected")
			response = http("GET", path, headers={**ai.auth, **corr})
			self.assertError(response, 404, "route_not_supported")
			self.assertOneDenialRow(corr["X-Correlation-ID"], actor=ai.user, reason="route_alias_rejected")
			corr = self.residue.correlation("rejected-anon")
			self.assertError(http("GET", path, headers=corr), 401, "unauthenticated")
			self.assertOneDenialRow(corr["X-Correlation-ID"], actor="Guest")

	def test_call_log_methods_resolve_under_their_calls_contract_names_only(self) -> None:
		"""S1-7 (call-logs.md §3-§4): the two call-log methods are the registered covered methods of
		``ai_call_center.api.calls``; the module they were first written in serves no dispatch name."""
		for name in ("start_call_log", "end_call_log"):
			method = frappe.get_attr(f"ai_call_center.api.calls.{name}")
			self.assertIn(method, boundary.REGISTRY)
			self.assertEqual(boundary.REGISTRY[method].name, f"ai_call_center.api.calls.{name}")
			with self.assertRaises(AttributeError):
				frappe.get_attr(f"ai_call_center.api.call_logs.{name}")

	def test_unauthorized_route_never_runs_a_covered_body(self) -> None:
		"""Fail closed for routes the boundary did not authorize (MCP tool calls, server scripts, ...)."""
		frappe.set_user("Administrator")
		frappe.local.request = frappe._dict(path="/api/v2/mcp", method="POST", headers={})
		frappe.local.ai_request = None
		try:
			with self.assertRaises(boundary.RouteNotSupported):
				kb.search_kb(query="Demo")
			self.assertEqual(frappe.local.ai_request.error.reason, "route_not_authorized")
		finally:
			del frappe.local.request
			frappe.local.ai_request = None

	def test_mcp_call_method_refusal_is_audited_despite_http_200(self) -> None:
		"""R4: Frappe v16.56.0's native MCP endpoint (/api/v2/mcp, System Settings ``enable_mcp``, set
		to 1 by a Frappe patch on install/migrate) serves desk users (``Desk User`` role), e.g. the
		``Agent`` and ``System Manager`` principals of ``kb.search_kb``; its ``call_method`` tool
		dispatches to covered methods. A desk user without a Nod role is now refused by the default-deny gate
		before the transport runs (I3): an HTTP 200 tool result, one ``mcp_tool_refused`` row. The refusal is durably
		audited although the transport answers HTTP 200."""
		agent = self.residue.user("agent", ["Agent"])
		ai = self.residue.user("ai", [AI_RECEPTIONIST])  # role-only service principal: a Website User
		previous = frappe.db.get_single_value("System Settings", "enable_mcp")

		def restore() -> None:
			frappe.db.rollback()
			frappe.db.set_single_value("System Settings", "enable_mcp", previous)
			frappe.db.commit()

		def call(principal, method: str, corr: dict[str, str], path: str = "/api/v2/mcp", args=None):
			return http(
				"POST",
				path,
				headers={**(principal.auth if principal else {}), **corr, "Accept": "application/json"},
				json_body={
					"jsonrpc": "2.0",
					"id": 1,
					"method": "tools/call",
					"params": {
						"name": "call_method",
						"arguments": {
							"method": method,
							"args": args or ({"query": "Demo"} if method == SEARCH else {}),
						},
					},
				},
			)

		self.addCleanup(restore)
		frappe.db.set_single_value("System Settings", "enable_mcp", 1)
		frappe.db.commit()
		# T4: Frappe's API url map has strict_slashes=False, so /api/v2/mcp/ reaches the same endpoint.
		for method, path in ((SEARCH, "/api/v2/mcp"), (PING, "/api/v2/mcp"), (SEARCH, "/api/v2/mcp/")):
			corr = self.residue.correlation("mcp")
			response = call(agent, method, corr, path)
			self.assertEqual(response.status, 200, response.body)
			self.assertTrue(response.body["result"]["isError"], response.body)
			self.assertNotIn("items", str(response.body["result"]))  # the covered body never ran
			row = self.assertOneDenialRow(
				corr["X-Correlation-ID"],
				actor=agent.user,
				action="mcp_tool_refused",
				result_code="policy_refused",
				reason=NATIVE_MCP_REFUSED,
			)
			self.assertIn('"transport_status": 200', row.details)
			self.assertIn('"route": "mcp"', row.details)  # classified, not only the decorator's fallback
			self.assertIn(
				method, row.details
			)  # the refused target is recorded by name (allowlisted names only)

		# S1: the AI-role-only principal (a Website User) is declined by the central AI-role gate
		# (boundary.decline_non_app_request) before the MCP transport runs, so it gets Frappe's own 403, not
		# MCP's JSON-RPC framing; an anonymous caller is refused by MCP itself (Frappe's JSON-RPC framing and
		# status are kept). Either way the refused covered call leaves exactly one durable denial row
		# (classified from the JSON-RPC body) with the same code and reason as before the gate.
		pre = ((ai, 403, "forbidden", "/api/v2/mcp"), (None, 401, "unauthenticated", "/api/v2/mcp"))
		for principal, status, code, path in (*pre, (ai, 403, "forbidden", "/api/v2/mcp/")):
			corr = self.residue.correlation("mcp-pre")
			response = call(principal, SEARCH, corr, path)
			self.assertEqual(response.status, status, response.body)
			if principal is None:
				self.assertEqual(response.body["jsonrpc"], "2.0", response.body)
				self.assertEqual(response.body["error"]["code"], -32600, response.body)  # MCP INVALID_REQUEST
			else:
				self.assertNotIn("jsonrpc", response.body)  # declined before the MCP transport ran
				self.assertNotIn("result", response.body)
			self.assertNotIn("message", response.body)  # not rewritten into the REST envelope
			row = self.assertOneDenialRow(
				corr["X-Correlation-ID"],
				actor=principal.user if principal else "Guest",
				action=SEARCH,
				result_code=code,
				reason="mcp_transport_refused",
				outcome="denied",
			)
			self.assertIn('"route": "mcp"', row.details)

		# Non-covered MCP traffic: the AI-role principal is declined by the request gate (its own 403, no MCP framing);
		# no classification, no correlation header, no row. A Desk user's non-covered call (frappe.ping) is refused
		# by the default-deny gate before the transport runs (I3): one audited refusal, no covered body.
		corr = self.residue.correlation("mcp-other")
		response = call(ai, "frappe.ping", corr)
		self.assertEqual(response.status, 403, response.body)
		self.assertNotIn("X-Correlation-ID", response.headers)
		self.assertEqual(self.residue.audit_by_correlation(corr["X-Correlation-ID"]), [])
		corr = self.residue.correlation("mcp-ping")
		response = call(agent, "frappe.ping", corr)
		assert_native_mcp_refused(self, response, corr["X-Correlation-ID"], agent.user)

		# T3: our Desk metadata guards are not AI methods on any route. A like on the agent's own ToDo (a guard,
		# reached over REST) is not classified and leaves no denial row. Over MCP a Desk user is refused by the
		# default-deny gate (I3), so the guard's MCP path is no longer reachable for it.
		todo = self.own_todo(agent.user)
		corr = self.residue.correlation("mcp-guard")
		args = {"doctype": "ToDo", "name": todo, "add": "Yes"}
		response = http(
			"POST",
			"/api/method/ai_call_center.desk_guard.toggle_like",
			headers={**agent.auth, **corr, "Accept": "application/json"},
			json_body=args,
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertNotIn("X-Correlation-ID", response.headers)
		self.assertEqual(self.residue.audit_by_correlation(corr["X-Correlation-ID"]), [])
		frappe.db.rollback()
		self.assertIn(agent.user, frappe.db.get_value("ToDo", todo, "_liked_by"))

	def test_static_published_set_matches_registry(self) -> None:
		"""Round 5: ``boundary.PUBLISHED_METHODS`` (the label source) equals the names ``ai_method``
		registered once every API module is imported, so a new covered method needs its static entry."""
		import ai_call_center.api  # with automation, kb, management_read, testonly: every API module is imported

		self.assertTrue(automation.delivery_callback)
		# NOD-02b: management_read is imported at module level (ticket_detail is a covered method).
		self.assertEqual(management_read.ticket_detail.__module__, "ai_call_center.api.management_read")
		self.assertIn(call_panel_api.issue_capability, boundary.REGISTRY)  # W8c (S1-6)
		self.assertEqual({spec.name for spec in boundary.REGISTRY.values()}, boundary.PUBLISHED_METHODS)
		self.assertEqual(boundary.PUBLISHED_METHODS, set(PUBLISHED_METHODS))

	def test_every_whitelisted_app_method_is_covered_and_published(self) -> None:
		"""OC-13: the registry equals the docs/12 §2.1 published method table (a literal copy in
		tests/support.py, bound to docs/12 by tests/test_docs12_oc13.py in the repository)."""
		self.assertEqual(
			PUBLISHED_METHODS,
			{
				"ai_call_center.api.ping": {"keyed": False, "kind": None, "events": ()},
				"ai_call_center.api.kb.search_kb": {"keyed": False, "kind": None, "events": ()},
				"ai_call_center.api.operations.get_operation": {"keyed": False, "kind": None, "events": ()},
				"ai_call_center.api.management_read.ticket_detail": {
					"keyed": False,
					"kind": None,
					"events": (),
				},
				"ai_call_center.api.management_read.ticket_context": {
					"keyed": False,
					"kind": None,
					"events": (),
				},
				"ai_call_center.api.testonly.journal_probe": {
					"keyed": True,
					"kind": "test.journal_probe",
					"events": ("followup.requested",),
				},
				"ai_call_center.api.session.start_session": {
					"keyed": True,
					"kind": "session.start",
					"events": (),
				},
				"ai_call_center.api.session.end_session": {"keyed": False, "kind": None, "events": ()},
				"ai_call_center.api.verification.verify_customer": {
					"keyed": False,
					"kind": None,
					"events": (),
				},
				"ai_call_center.api.verification.list_test_messages": {
					"keyed": False,
					"kind": None,
					"events": (),
				},
				"ai_call_center.api.verification.complete_verification": {
					"keyed": True,
					"kind": "verification.complete",
					"events": (),
				},
				"ai_call_center.api.customer.get_my_profile": {"keyed": False, "kind": None, "events": ()},
				"ai_call_center.api.customer.update_profile_field": {
					"keyed": True,
					"kind": "customer.update_profile",
					"events": ("customer.updated",),
				},
				# NOD-02c (docs/12 §2.1); kinds/events proven in test_nod02c_management.py
				"ai_call_center.api.management.request_action": {
					"keyed": True,
					"kind": "management.request_action",
					"events": (),
				},
				"ai_call_center.api.management.approve_action": {
					"keyed": True,
					"kind": "management.approve_action",
					"events": (),
				},
				"ai_call_center.api.management.execute_action": {
					"keyed": True,
					"kind": "management.execute_action",
					"events": {
						"reassign_ticket": ("ticket.assigned",),
						"request_callback": ("callback.requested",),
					},
				},
				"ai_call_center.api.automation.delivery_callback": {
					"keyed": False,
					"kind": None,
					"events": (),
				},
				"ai_call_center.api.booking.find_slots": {"keyed": False, "kind": None, "events": ()},
				"ai_call_center.api.booking.get_my_appointments": {
					"keyed": False,
					"kind": None,
					"events": (),
				},
				"ai_call_center.api.booking.propose_booking": {
					"keyed": True,
					"kind": "booking.propose",
					"events": (),
				},
				"ai_call_center.api.booking.confirm_booking_choice": {
					"keyed": False,
					"kind": None,
					"events": (),
				},
				"ai_call_center.api.automation.get_event": {"keyed": False, "kind": None, "events": ()},
				"ai_call_center.api.booking.book": {
					"keyed": True,
					"kind": "booking.book",
					"events": ("appointment.booked",),
				},
				"ai_call_center.api.booking.reschedule": {
					"keyed": True,
					"kind": "booking.reschedule",
					"events": ("appointment.changed",),
				},
				"ai_call_center.api.booking.cancel": {
					"keyed": True,
					"kind": "booking.cancel",
					"events": ("appointment.cancelled",),
				},
				"ai_call_center.api.ticket.create_ticket": {
					"keyed": True,
					"kind": "ticket.create_ticket",
					"events": ("ticket.created",),
				},
				"ai_call_center.api.ticket.escalate": {
					"keyed": True,
					"kind": "ticket.escalate",
					"events": ("ticket.escalated",),
				},
				"ai_call_center.api.ticket.assign_ticket": {
					"keyed": True,
					"kind": "ticket.assign_ticket",
					"events": ("ticket.assigned",),
				},
				"ai_call_center.api.ticket.set_callback_details": {
					"keyed": True,
					"kind": "ticket.set_callback_details",
					"events": (),
				},
				"ai_call_center.api.transcripts.store_transcript": {
					"keyed": True,
					"kind": "transcripts.store",
					"events": (),
				},
				"ai_call_center.api.calls.log_call": {"keyed": True, "kind": "calls.log_call", "events": ()},
				"ai_call_center.api.calls.start_call_log": {
					"keyed": True,
					"kind": "calls.start_call_log",
					"events": (),
				},
				"ai_call_center.api.calls.end_call_log": {
					"keyed": True,
					"kind": "calls.end_call_log",
					"events": (),
				},
				"ai_call_center.api.calls.record_call_event": {"keyed": False, "kind": None, "events": ()},
				"ai_call_center.api.handoff.request_grant": {"keyed": False, "kind": None, "events": ()},
				"ai_call_center.api.handoff.release": {"keyed": False, "kind": None, "events": ()},
				"ai_call_center.api.handoff.list_pending": {"keyed": False, "kind": None, "events": ()},
				"ai_call_center.api.session.verification_state": {"keyed": False, "kind": None, "events": ()},
				"ai_call_center.api.handoff.validate": {"keyed": False, "kind": None, "events": ()},
				"ai_call_center.api.handoff.complete": {
					"keyed": True,
					"kind": "handoff.complete",
					"events": (),
				},
				"ai_call_center.api.call_panel.issue_capability": {"keyed": False, "kind": None, "events": ()},  # W8c
				"ai_call_center.api.call_panel.join_view": {"keyed": False, "kind": None, "events": ()},
				"ai_call_center.api.call_panel.join_config": {"keyed": False, "kind": None, "events": ()},
				"ai_call_center.api.call_notify.renotify": {
					"keyed": True,
					"kind": "call_notify.renotify",
					"events": (),
				},
				"ai_call_center.api.call_notify.mark_unanswered": {
					"keyed": True,
					"kind": "call_notify.unanswered",
					"events": (),
				},
				"ai_call_center.api.calls.set_call_live": {
					"keyed": True,
					"kind": "calls.set_call_live",
					"events": (),
				},
				"ai_call_center.api.handoff.reset_after_recovery": {
					"keyed": True,
					"kind": "handoff.reset",
					"events": (),
				},
				"ai_call_center.api.ticket_ref.find_my_ticket": {"keyed": False, "kind": None, "events": ()},
			},
		)
		self.assertIn(session_api.start_session, boundary.REGISTRY)  # SEC-02b module registered
		self.assertIn(verification_api.complete_verification, boundary.REGISTRY)  # SEC-02e
		self.assertIn(customer_api.update_profile_field, boundary.REGISTRY)  # SEC-02f
		self.assertIn(booking_api.book, boundary.REGISTRY)  # BOOK-03
		self.assertIn(calls_api.log_call, boundary.REGISTRY)  # CALL-01
		self.assertIn(handoff_api.complete, boundary.REGISTRY)  # HANDOFF-01
		self.assertIn(ticket_ref_api.find_my_ticket, boundary.REGISTRY)  # S3-9b
		covered = {spec.name: spec for spec in boundary.REGISTRY.values()}
		self.assertEqual(
			{n: s.keyed for n, s in covered.items()}, {n: m["keyed"] for n, m in PUBLISHED_METHODS.items()}
		)
		# The keyed method's kind and event list (committed rows: test_p2_atomic_finalization_...).
		self.assertEqual(testonly.KIND, "test.journal_probe")
		self.assertEqual(testonly.EVENTS, ("followup.requested",))
		# KB-TKT ticket tools (committed event rows: test_kb_tkt2_tickets.py).
		self.assertEqual(
			(ticket.KIND_CREATE, ticket.EVENTS_CREATE), ("ticket.create_ticket", ("ticket.created",))
		)
		self.assertEqual(
			(ticket.KIND_ESCALATE, ticket.EVENTS_ESCALATE), ("ticket.escalate", ("ticket.escalated",))
		)
		self.assertEqual(
			(ticket.KIND_ASSIGN, ticket.EVENTS_ASSIGN), ("ticket.assign_ticket", ("ticket.assigned",))
		)
		# The only other whitelisted app functions are the Desk metadata guards (S3), the SEC-02d
		# bulk User Permission wrappers and the setup wizard and upstream guards (docs/12 §1.11): exactly the
		# override_whitelisted_methods targets, never classified as AI methods on their native paths, plus the
		# two FCRM Settings controller methods (override_doctype_class), whitelisted by the subclass.
		wrapped = {
			**desk_guard.GUARDED,
			**staff_sessions.WRAPPED,
			**setup_guard.GUARDED,
			**upstream_guard.GUARDED_UPSTREAM,
			# X-11b (docs/12 §1.11): methods with required arguments, guarded by name.
			**upstream_guard.GUARDED_UPSTREAM_CALLS,
			# The upload route's override on every dispatch name (upload_guard.OVERRIDE_KEYS), and Helpdesk's bulk_insert,
			# which calls the upload handler in-process (upload_guard.BULK_INSERT_KEY).
			**dict.fromkeys(upload_guard.OVERRIDE_KEYS, upload_guard.OVERRIDE_TARGET),
			upload_guard.BULK_INSERT_KEY: upload_guard.BULK_INSERT_TARGET,
			# Upstream re-exports of the natives above, routed to the same wrapper (reexports.py).
			**{alias: wrapper for wrapper, aliases in REEXPORTS.items() for alias in aliases},
		}
		guards = set(wrapped.values()) | upstream_guard.DOCTYPE_METHOD_GUARDS
		self.assertEqual(
			frappe.get_hooks("override_whitelisted_methods", app_name="ai_call_center"),
			{k: [v] for k, v in wrapped.items()},
		)
		self.assertEqual(
			frappe.get_hooks("override_doctype_class", app_name="ai_call_center")["FCRM Settings"],
			[upstream_guard.DOCTYPE_CONTROLLERS["FCRM Settings"]],
		)
		# X-11b: the ERPNext CRM Settings controller and the User Invitation before_insert guard (hooks.py).
		self.assertEqual(
			frappe.get_hooks("override_doctype_class", app_name="ai_call_center")["ERPNext CRM Settings"],
			[upstream_guard.DOCTYPE_CONTROLLERS["ERPNext CRM Settings"]],
		)
		self.assertEqual(
			hooks.doc_events["User Invitation"],
			{
				"before_insert": upstream_guard.USER_INVITATION_GUARD,
				"validate": upstream_guard.USER_INVITATION_GUARD,
			},
		)
		# X-11b: the identity filters install on web workers (before_request) and on RQ workers (before_job); both
		# lists are pinned exactly, so a dropped or reordered entry fails here.
		self.assertEqual(
			hooks.before_request,
			[
				"ai_call_center.boundary.before_request",
				"ai_call_center.staff_sessions.before_request",
				"ai_call_center.upstream_guard.install_identity_filters",
			],
		)
		self.assertEqual(
			hooks.before_job,
			[
				"ai_call_center.booking_guard.before_follow_digest_job",
				"ai_call_center.upstream_guard.install_identity_filters",
				"ai_call_center.flow_guard.mark_flow_background_job",
				"ai_call_center.insights_security.refuse_protected_import_job",
			],
		)
		# The upload guard's table (upload_guard.UPLOAD_FILE_GUARDS) names exactly the setup wizard and upstream guards,
		# native and wrapper paths alike, with the role each override enforces: Administrator for the setup wizard,
		# System Manager (or Administrator) for the Telephony list.
		upload_names = {*setup_guard.GUARDED, *setup_guard.GUARDED.values()}
		upload_names |= {*upstream_guard.GUARDED_UPSTREAM, *upstream_guard.GUARDED_UPSTREAM.values()}
		self.assertEqual(set(upload_guard.UPLOAD_FILE_GUARDS), upload_names)
		for name, kind in upload_guard.UPLOAD_FILE_GUARDS.items():
			expected = "system_manager" if "fetch_applications" in name else "administrator"
			self.assertEqual(kind, expected, name)
		for fn in frappe.whitelisted:
			if getattr(fn, "__module__", "").startswith("ai_call_center"):
				if f"{fn.__module__}.{fn.__name__}" in guards:
					continue
				self.assertIn(
					fn, boundary.REGISTRY, f"{fn.__module__}.{fn.__qualname__} bypasses the boundary"
				)
		for native, guard in wrapped.items():
			self.assertIsNone(boundary.classify(f"/api/method/{native}", {}), native)
			self.assertIsNone(boundary.classify(f"/api/method/{guard}", {}), guard)  # T3
			mcp = {"method": "tools/call", "params": {"name": "call_method", "arguments": {"method": guard}}}
			self.assertIsNone(boundary.classify("/api/v2/mcp", mcp), guard)


class TestRateLimit(BoundaryTestCase):
	"""P7: AI principals share one throttle budget across routes; staff are never throttled."""

	def test_ai_principal_throttled_staff_not(self) -> None:
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		agent = self.residue.user("agent", ["Agent"])
		observe = patch.object(boundary, "observe_throttle", wraps=boundary.observe_throttle)
		with patch.object(boundary, "ai_rate_limit", return_value=3), observe as observed:
			for _ in range(6):
				staff = http("GET", f"/api/method/{SEARCH}", headers=agent.auth, query={"query": "Demo"})
				self.assertEqual(staff.status, 200, staff.body)
			paths = (f"/api/method/{PING}", f"/api/v1/method/{PING}", f"/api/v2/method/{PING}")
			statuses = [http("GET", path, headers=ai.auth).status for path in paths]
			self.assertEqual(statuses, [200, 200, 404])
			corr = self.residue.correlation("throttled")
			throttled = http(
				"GET", f"/api/method/{SEARCH}", headers={**ai.auth, **corr}, query={"query": "Demo"}
			)
			message = self.assertError(throttled, 429, "rate_limited")
			self.assertTrue(message["retryable"])
			self.assertEqual(throttled.headers.get("Retry-After"), str(boundary.RATE_LIMIT_WINDOW_SECONDS))
		# Throttle exception: observable (site log), not an AI Action Log row.
		self.assertEqual(self.residue.audit_by_correlation(corr["X-Correlation-ID"]), [])
		self.assertEqual(observed.call_count, 1)
		# The line must actually be emitted (frappe.logger defaults to ERROR and would drop it).
		self.assertTrue(boundary.throttle_logger().isEnabledFor(logging.WARNING))
		with patch.object(logging.Handler, "handle") as handled:
			boundary.observe_throttle(observed.call_args.args[0])
		self.assertTrue(handled.called)
		self.assertEqual(observed.call_args.args[0].principal, ai.user)


class TestNativePermissionDenials(BoundaryTestCase):
	"""P9: Frappe permission-layer denials on protected AI DocTypes leave a durable audit row."""

	def test_rest_and_desk_writes_denied_and_audited(self) -> None:
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		manager = self.residue.user("sysmgr", ["System Manager"])
		cases = (
			(
				ai,
				"POST",
				"/api/resource/AI Action Log",
				{"json_body": {"actor": "x", "action": "x", "result_code": "x"}},
			),
			(ai, "GET", "/api/resource/AI Operation", {}),
			(
				manager,
				"POST",
				"/api/resource/AI Operation",
				{"json_body": {"kind": "x", "idempotency_key": "k", "request_fingerprint": "f"}},
			),
			(
				manager,
				"POST",
				"/api/method/frappe.desk.form.save.savedocs",
				{
					"data": {
						"doc": frappe.as_json(
							{"doctype": "AI Action Log", "actor": "x", "action": "x", "result_code": "x"}
						),
						"action": "Save",
					}
				},
			),
			(manager, "POST", "/api/v2/document/AI Action Log", {"json_body": {"actor": "x", "action": "x"}}),
		)
		for principal, method, path, kwargs in cases:
			corr = self.residue.correlation("native")
			response = http(method, path, headers={**principal.auth, **corr}, **kwargs)
			self.assertEqual(response.status, 403, (path, response.body))
			row = self.assertOneDenialRow(
				corr["X-Correlation-ID"],
				actor=principal.user,
				result_code="permission_denied",
				outcome="denied",
			)
			self.assertIn(row.target_doctype, boundary.PROTECTED_DOCTYPES)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("AI Operation", {"principal_id": manager.user}), 0)


class TestProtectedRecords(BoundaryTestCase):
	"""R2/R3 (P9): protected records are written only by the app's trusted server-side path. Every
	other write - Administrator included, native REST, Desk and the bulk client API - is refused,
	writes nothing, and leaves exactly one durable denial row naming the target."""

	def _pending_operation(self, owner: str) -> str:
		frappe.set_user(owner)
		frappe.local.ai_request = None
		try:
			op = journal.claim_external(
				kind=testonly.KIND,
				payload={"title": "x"},
				external_ref=unique("ext"),
				idempotency_key=unique("key"),
			)
		finally:
			frappe.set_user("Administrator")
		return op.name

	def _denied(self, headers, method, path, *, status=403, target=None, name=None, actor, **kwargs):
		corr = self.residue.correlation("protected")
		response = http(method, path, headers={**headers, **corr}, **kwargs)
		self.assertEqual(response.status, status, (path, response.body))
		row = self.assertOneDenialRow(corr["X-Correlation-ID"], actor=actor, outcome="denied")
		self.assertEqual(row.target_doctype, target, (path, row))
		if name:
			self.assertEqual(row.target_name, name, (path, row))
		return row

	def test_administrator_cannot_write_protected_records(self) -> None:
		admin = self.admin_auth()
		ai = self.residue.user("ai", [AI_RECEPTIONIST], keys=False)
		op = self._pending_operation(ai.user)
		marker = unique("forged")
		event = {
			"doctype": "AI Operation Event",
			"parenttype": "AI Operation",
			"parent": op,
			"parentfield": "events",
			"event_id": marker,
			"event_type": "followup.requested",
		}
		cases = (
			(
				"POST",
				"/api/resource/AI Action Log",
				{"json_body": {"actor": marker, "action": marker}},
				"AI Action Log",
				None,
			),
			(
				"POST",
				"/api/resource/AI Operation",
				{"json_body": {"kind": marker, "idempotency_key": marker, "request_fingerprint": "f"}},
				"AI Operation",
				None,
			),
			(
				"PUT",
				f"/api/resource/AI Operation/{op}",
				{"json_body": {"status": "committed"}},
				"AI Operation",
				op,
			),
			(  # parent-mediated child write
				"PUT",
				f"/api/resource/AI Operation/{op}",
				{"json_body": {"events": [{k: v for k, v in event.items() if k != "doctype"}]}},
				"AI Operation",
				op,
			),
			("POST", "/api/resource/AI Operation Event", {"json_body": event}, "AI Operation", op),
			(
				"POST",
				"/api/method/frappe.client.insert",
				{"data": {"doc": frappe.as_json(event)}},
				"AI Operation",
				op,
			),
			("DELETE", f"/api/resource/AI Operation/{op}", {}, "AI Operation", op),
			(  # Desk save path
				"POST",
				"/api/method/frappe.desk.form.save.savedocs",
				{
					"data": {
						"doc": frappe.as_json(
							{"doctype": "AI Action Log", "actor": marker, "action": marker}
						),
						"action": "Save",
					}
				},
				"AI Action Log",
				None,
			),
			(
				"POST",
				"/api/method/frappe.client.insert_many",
				{
					"data": {
						"docs": frappe.as_json(
							[{"doctype": "AI Action Log", "actor": marker, "action": marker}]
						)
					}
				},
				"AI Action Log",
				None,
			),
		)
		for method, path, kwargs, target, name in cases:
			self._denied(admin, method, path, target=target, name=name, actor="Administrator", **kwargs)
		# bulk_update swallows the refusal into a 200 body: still refused, still audited.
		self._denied(
			admin,
			"POST",
			"/api/method/frappe.client.bulk_update",
			status=200,
			target="AI Operation",
			name=op,
			actor="Administrator",
			data={
				"docs": frappe.as_json([{"doctype": "AI Operation", "docname": op, "status": "committed"}])
			},
		)

		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("AI Operation", op, "status"), "pending")
		self.assertEqual(events_for(op), [])
		self.assertEqual(frappe.db.count("AI Operation", {"kind": marker}), 0)
		self.assertEqual(frappe.db.count("AI Operation Event", {"event_id": marker}), 0)
		self.assertEqual(frappe.db.count("AI Action Log", {"action": marker}), 0)

	def test_bulk_and_child_writes_by_staff_are_denied_and_audited(self) -> None:
		"""R3: native bulk-write shapes (``docs`` lists) and direct child-row writes by a role holder."""
		manager = self.residue.user("sysmgr", ["System Manager"])
		ai = self.residue.user("ai", [AI_RECEPTIONIST], keys=False)
		op = self._pending_operation(ai.user)
		marker = unique("forged")
		event = {
			"doctype": "AI Operation Event",
			"parenttype": "AI Operation",
			"parent": op,
			"parentfield": "events",
			"event_id": marker,
			"event_type": "followup.requested",
		}
		cases = (
			(
				"POST",
				"/api/method/frappe.client.insert_many",
				{
					"data": {
						"docs": frappe.as_json(
							[{"doctype": "AI Action Log", "actor": marker, "action": marker}]
						)
					}
				},
				403,
				"AI Action Log",
				None,
			),
			(
				"POST",
				"/api/method/frappe.client.insert_many",
				{"data": {"docs": frappe.as_json([{"doctype": "Note", "title": marker}, event])}},
				403,
				"AI Operation",
				op,
			),
			(
				"POST",
				"/api/resource/AI Operation Event",
				{"json_body": event},
				403,
				"AI Operation",  # a child row reports its protected parent
				op,
			),
			(
				"POST",
				"/api/method/frappe.client.bulk_update",
				{
					"data": {
						"docs": frappe.as_json(
							[{"doctype": "AI Operation", "docname": op, "status": "committed"}]
						)
					}
				},
				200,
				"AI Operation",
				op,
			),
		)
		for method, path, kwargs, status, target, name in cases:
			self._denied(
				manager.auth,
				method,
				path,
				status=status,
				target=target,
				name=name,
				actor=manager.user,
				**kwargs,
			)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("AI Operation", op, "status"), "pending")
		self.assertEqual(events_for(op), [])
		self.assertEqual(frappe.db.count("AI Operation Event", {"event_id": marker}), 0)
		self.assertEqual(frappe.db.count("AI Action Log", {"action": marker}), 0)
		self.assertEqual(frappe.db.count("Note", {"title": marker}), 0)

	def test_child_row_delete_denial_names_protected_parent(self) -> None:
		"""S2 (P9): deleting an existing ``AI Operation Event`` row as System Manager over REST v2 and v1.
		v2: ``frappe.client.delete_doc`` checks the parent with ``has_permission("write")`` and raises
		DoesNotExistError; Frappe v16.56.0's ``handle_does_not_exist_error`` then re-checks doctype read
		on the child DocType, which has none, so the client gets Frappe's 403 (kept). v1:
		``frappe.api.v1.delete_doc`` calls ``frappe.delete_doc``, whose ``check_permission("delete")`` on
		the child row raises PermissionError (403). The row stays and
		exactly one denial row names the protected parent (read from a separate connection). A plain
		GET of a record that does not exist (404) is not audited."""
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		manager = self.residue.user("sysmgr", ["System Manager"])
		probe = http(
			"POST",
			PROBE_PATH,
			headers={**ai.auth, "Idempotency-Key": unique("key")},
			json_body={"title": unique("note")},
		)
		self.assertEqual(probe.status, 200, probe.body)
		op = probe.message["operation_id"]
		event = events_for(op)[0].name

		def rows_for(correlation_id: str) -> list:
			return in_new_connection(
				lambda: frappe.get_all(
					"AI Action Log", filters={"correlation_id": correlation_id}, fields=["*"]
				)
			)

		paths = (f"/api/v2/document/AI Operation Event/{event}", f"/api/resource/AI Operation Event/{event}")
		for path in paths:
			corr = self.residue.correlation("child-delete")
			response = http("DELETE", path, headers={**manager.auth, **corr})
			self.assertEqual(response.status, 403, (path, response.body))
			rows = rows_for(corr["X-Correlation-ID"])
			self.assertEqual(len(rows), 1, (path, rows))
			self.assertEqual(
				(rows[0].actor, rows[0].outcome, rows[0].result_code, rows[0].target_doctype),
				(manager.user, "denied", "permission_denied", "AI Operation"),
			)
			self.assertEqual(rows[0].target_name, op, path)
		self.assertEqual([e.name for e in events_for(op)], [event])

		corr = self.residue.correlation("absent")
		missing = http(
			"GET", f"/api/v2/document/AI Operation/{unique('missing')}", headers={**manager.auth, **corr}
		)
		self.assertEqual(missing.status, 404, missing.body)
		self.assertEqual(rows_for(corr["X-Correlation-ID"]), [])

	def test_trusted_path_still_writes(self) -> None:
		"""The app's own path (journal + audit) is unaffected by the guard."""
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		response = http(
			"POST",
			PROBE_PATH,
			headers={**ai.auth, "Idempotency-Key": unique("key")},
			json_body={"title": unique("note")},
		)
		self.assertEqual(response.status, 200, response.body)
		ops = operations_for(ai.user)
		self.assertEqual([o.status for o in ops], ["committed"])
		self.assertEqual(len(events_for(ops[0].name)), 1)


class TestDeskMetadataGuard(BoundaryTestCase):
	"""S3 (R2): Desk metadata methods write ``_liked_by``/``_user_tags``/``_assign``/``_comments`` with
	raw ``frappe.db`` calls after a READ check. On protected rows they are refused (403), write nothing
	and leave one denial row; on other DocTypes they work unchanged (override_whitelisted_methods)."""

	def test_like_tag_assign_comment_refused_on_protected_rows_only(self) -> None:
		manager = self.residue.user("sysmgr", ["System Manager"])
		# A protected row the manager can READ (System Manager has read on AI Action Log).
		corr = self.residue.correlation("seed")
		http(
			"POST", "/api/resource/AI Action Log", headers={**manager.auth, **corr}, json_body={"actor": "x"}
		)
		log = self.assertOneDenialRow(corr["X-Correlation-ID"], actor=manager.user).name
		tag = unique("tag")
		cases = (
			("frappe.desk.like.toggle_like", {"doctype": "AI Action Log", "name": log, "add": "Yes"}),
			("frappe.desk.doctype.tag.tag.add_tag", {"tag": tag, "dt": "AI Action Log", "dn": log}),
			(
				"frappe.desk.form.assign_to.add",
				{"doctype": "AI Action Log", "name": log, "assign_to": frappe.as_json([manager.user])},
			),
			(
				"frappe.desk.form.utils.add_comment",
				{
					"reference_doctype": "AI Action Log",
					"reference_name": log,
					"content": tag,
					"comment_email": manager.user,
					"comment_by": "x",
				},
			),
		)
		for method, data in cases:
			corr = self.residue.correlation("desk")
			response = http("POST", f"/api/method/{method}", headers={**manager.auth, **corr}, data=data)
			self.assertEqual(response.status, 403, (method, response.body))
			row = self.assertOneDenialRow(
				corr["X-Correlation-ID"],
				actor=manager.user,
				outcome="denied",
				result_code="protected_record",
				reason="protected_record_desk_metadata",
				target_doctype="AI Action Log",
			)
			self.assertEqual(row.target_name, log, method)
		frappe.db.rollback()
		self.assertEqual(
			frappe.db.get_value("AI Action Log", log, ["_liked_by", "_user_tags", "_assign", "_comments"]),
			(None, None, None, None),
		)
		self.assertEqual(frappe.db.count("Comment", {"reference_doctype": "AI Action Log"}), 0)
		self.assertEqual(frappe.db.count("ToDo", {"reference_type": "AI Action Log"}), 0)

		# The same actions on a non-protected DocType still work (delegated unchanged).
		# Owned by the liking user, so Frappe sends no like notification (no outgoing email on test sites).
		todo = self.own_todo(manager.user, tag)
		for method, data in (
			("frappe.desk.like.toggle_like", {"doctype": "ToDo", "name": todo, "add": "Yes"}),
			("frappe.desk.doctype.tag.tag.add_tag", {"tag": tag, "dt": "ToDo", "dn": todo}),
		):
			corr = self.residue.correlation("desk-ok")
			response = http("POST", f"/api/method/{method}", headers={**manager.auth, **corr}, data=data)
			self.assertEqual(response.status, 200, (method, response.body))
			self.assertEqual(self.residue.audit_by_correlation(corr["X-Correlation-ID"]), [])
		frappe.db.rollback()
		liked_by, user_tags = frappe.db.get_value("ToDo", todo, ["_liked_by", "_user_tags"])
		self.assertIn(manager.user, liked_by)
		self.assertIn(tag, user_tags)

	def test_assign_add_multiple_refused_on_protected_rows(self) -> None:
		"""Negative: ``assign_to.add_multiple`` on a protected row is refused (403), audited, and writes nothing."""
		manager = self.residue.user("sysmgr", ["System Manager"])
		# A protected row the manager can READ (System Manager has read on AI Action Log).
		corr = self.residue.correlation("seed")
		http(
			"POST", "/api/resource/AI Action Log", headers={**manager.auth, **corr}, json_body={"actor": "x"}
		)
		log = self.assertOneDenialRow(corr["X-Correlation-ID"], actor=manager.user).name
		corr = self.residue.correlation("desk")
		response = http(
			"POST",
			"/api/method/frappe.desk.form.assign_to.add_multiple",
			headers={**manager.auth, **corr},
			data={
				"doctype": "AI Action Log",
				"name": frappe.as_json([log]),
				"assign_to": frappe.as_json([manager.user]),
			},
		)
		self.assertEqual(response.status, 403, response.body)
		# The guard records the first parsed document name of the list as the audit target.
		self.assertOneDenialRow(
			corr["X-Correlation-ID"],
			actor=manager.user,
			outcome="denied",
			result_code="protected_record",
			reason="protected_record_desk_metadata",
			target_doctype="AI Action Log",
			target_name=log,
		)
		frappe.db.rollback()
		self.assertEqual(
			frappe.db.get_value("AI Action Log", log, ["_liked_by", "_user_tags", "_assign", "_comments"]),
			(None, None, None, None),
		)
		self.assertEqual(frappe.db.count("ToDo", {"reference_type": "AI Action Log"}), 0)

	def test_assign_remove_multiple_refused_on_protected_rows(self) -> None:
		"""Negative: ``assign_to.remove_multiple`` on a protected row is refused (403), audited, and writes nothing."""
		manager = self.residue.user("sysmgr", ["System Manager"])
		# A protected row the manager can READ (System Manager has read on AI Action Log).
		corr = self.residue.correlation("seed")
		http(
			"POST", "/api/resource/AI Action Log", headers={**manager.auth, **corr}, json_body={"actor": "x"}
		)
		log = self.assertOneDenialRow(corr["X-Correlation-ID"], actor=manager.user).name
		corr = self.residue.correlation("desk")
		response = http(
			"POST",
			"/api/method/frappe.desk.form.assign_to.remove_multiple",
			headers={**manager.auth, **corr},
			data={"doctype": "AI Action Log", "names": frappe.as_json([log])},
		)
		self.assertEqual(response.status, 403, response.body)
		# The guard records the first parsed document name of the list as the audit target.
		self.assertOneDenialRow(
			corr["X-Correlation-ID"],
			actor=manager.user,
			outcome="denied",
			result_code="protected_record",
			reason="protected_record_desk_metadata",
			target_doctype="AI Action Log",
			target_name=log,
		)
		frappe.db.rollback()
		self.assertEqual(
			frappe.db.get_value("AI Action Log", log, ["_liked_by", "_user_tags", "_assign", "_comments"]),
			(None, None, None, None),
		)
		self.assertEqual(frappe.db.count("ToDo", {"reference_type": "AI Action Log"}), 0)


class TestRequestStateHygiene(BoundaryTestCase):
	"""``frappe.local.ai_request`` / ``ai_protected_denial`` of the TEST thread are per process, not per
	test: ``http()`` requests run in their own threads, so ``before_request`` never resets this one. These
	pin the two behaviours that made unrelated tests fail in CI (``tests/support.reset_ai_request_state``)."""

	def test_an_in_process_ai_method_call_leaves_its_request_until_the_state_is_reset(self) -> None:
		frappe.set_user("Administrator")  # an AI-role-less caller: refused, in-process, deterministically
		with self.assertRaises(boundary.Forbidden):
			kb.search_kb(query="Demo")
		leaked = boundary.current_request()
		self.assertIsNotNone(leaked)  # nothing clears it after the call: that is the leak
		self.assertEqual((leaked.route, leaked.error.reason), ("internal", "administrator_not_ai_principal"))
		reset_ai_request_state()
		self.assertIsNone(boundary.current_request())

	def test_the_first_protected_denial_stands_until_the_state_is_reset(self) -> None:
		stale = {"result_code": "permission_denied", "reason": "native_permission_layer"}
		fresh = {"result_code": "protected_record", "reason": "protected_record_update"}
		boundary.record_denial("AI Session", "stale", **stale)
		boundary.record_denial("AI Automation Settings", None, **fresh)
		# What failed the installer-exemption test: a denial left by an earlier in-process permission check
		# hides the denial the test provokes, because ``record_denial`` keeps only the first.
		self.assertEqual(frappe.local.ai_protected_denial["doctype"], "AI Session")
		reset_ai_request_state()
		boundary.record_denial("AI Automation Settings", None, **fresh)
		self.assertEqual(frappe.local.ai_protected_denial["doctype"], "AI Automation Settings")
