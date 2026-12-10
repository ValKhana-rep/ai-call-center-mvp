"""SEC-02g proofs: ``operations.get_operation`` polling (docs/12 §2.2, §7.3 SEC-02g; OC-1, S8, E-07).

Committing tests over Frappe's real WSGI application (see tests/support.py); everything a test commits
is removed in cleanup. Expected values are literals from docs/12, never production constants (E-14).

Sessions (SEC-02b): the cross-session tests use real ``AI Session`` rows (``sessions.start_session``,
``end_session``, ``rotate_credential``; expiry by moving the committed timestamps back). Nothing in
``ai_call_center.sessions`` or ``api/operations.py`` is patched.
"""

import json
from datetime import timedelta
from unittest.mock import patch

import frappe

from ai_call_center import sessions
from ai_call_center.api import operations  # registers the covered method
from ai_call_center.boundary import AI_RECEPTIONIST, trusted_write
from ai_call_center.tests.support import (
	PUBLISHED_METHODS,
	assert_native_mcp_refused,
	http,
	operations_for,
	unique,
)
from ai_call_center.tests.test_boundary import BoundaryTestCase

GET_OP = "ai_call_center.api.operations.get_operation"
GET_OP_PATH = f"/api/method/{GET_OP}"
PROBE_PATH = "/api/method/ai_call_center.api.testonly.journal_probe"
SUPERVISOR = "System Manager"  # docs/12 §7.4 S8
SESSION_HEADER = "X-AI-Session"  # docs/12 §1
DATA_KEYS = {
	"operation_id",
	"kind",
	"outcome",
	"target_doctype",
	"target_name",
	"result",
	"created_at",
	"updated_at",
}
KIND = "test.sec02g"


def session_name(header: dict[str, str]) -> str:
	"""The ``AI Session`` name of an ``X-AI-Session`` header (``<session name>.<secret>``)."""
	return header[SESSION_HEADER].split(".", 1)[0]


class GetOperationTestCase(BoundaryTestCase):
	def make_op(
		self,
		user: str,
		*,
		session_id: str = "none",
		status: str = "committed",
		result: dict | None = None,
		last_error: str | None = None,
	) -> str:
		"""An ``AI Operation`` claimed by ``user`` through the journal's trusted write path, committed."""
		frappe.set_user(user)  # AI Operation.before_insert takes principal_id from the session user
		try:
			op = frappe.get_doc(
				{
					"doctype": "AI Operation",
					"session_id": session_id,
					"kind": KIND,
					"idempotency_key": unique("key"),
					"request_fingerprint": "v1:sec02g",
					"status": status,
					"result_redacted": json.dumps(result) if result is not None else None,
					"last_error": last_error,
				}
			)
			with trusted_write():
				op.insert(ignore_permissions=True)
		finally:
			frappe.set_user("Administrator")
		frappe.db.commit()
		return op.name

	def get_op(self, operation_id: str, headers: dict[str, str], label: str = "get"):
		corr = self.residue.correlation(label)
		response = http("GET", GET_OP_PATH, headers={**headers, **corr}, query={"operation_id": operation_id})
		return response, corr["X-Correlation-ID"]

	def assertNotFound(self, response, correlation_id: str, actor: str, reason: str) -> dict:
		message = self.assertError(response, 404, "not_found")
		self.assertOneDenialRow(correlation_id, actor=actor, action=GET_OP, reason=reason, outcome="denied")
		return {k: v for k, v in message.items() if k != "correlation_id"}


class TestGetOperationOwner(GetOperationTestCase):
	def test_the_session_is_judged_on_the_utc_clock_whatever_the_site_clock(self) -> None:
		"""``AI Session`` times are naive UTC (docs/12 §1.5). With the module's site-local ``now_datetime``
		(old code) patched 7 hours ahead of UTC, a live session would look idle-expired and the poll would
		answer 404; the UTC clock is unaffected, so this holds on a UTC site as well."""
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		live = self.residue.ai_session(ai)
		operation_id = self.make_op(ai.user, session_id=session_name(live))
		shifted = sessions.utcnow() + timedelta(hours=7)
		with patch.object(operations, "now_datetime", create=True, return_value=shifted):
			response, _corr = self.get_op(operation_id, {**ai.auth, **live}, "utc-clock")
		self.assertEqual(response.status, 200, response.body)

	def test_published_unkeyed_read(self) -> None:
		self.assertEqual(PUBLISHED_METHODS[GET_OP], {"keyed": False, "kind": None, "events": ()})

	def test_owner_reads_committed_operation_with_safe_result_and_no_new_operation(self) -> None:
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		title = unique("note")
		probe = http(
			"POST",
			PROBE_PATH,
			headers={**ai.auth, "Idempotency-Key": unique("key")},
			json_body={"title": title},
		)
		self.assertEqual(probe.status, 200, probe.body)
		operation_id = probe.message["operation_id"]

		response, corr = self.get_op(operation_id, ai.auth)
		self.assertEqual(response.status, 200, response.body)
		message = response.message
		self.assertEqual(set(message), {"status", "correlation_id", "operation_id", "data"}, message)
		self.assertEqual(message["status"], "committed")
		self.assertEqual(message["operation_id"], operation_id)
		data = message["data"]
		self.assertEqual(set(data), DATA_KEYS, data)
		self.assertEqual(
			(data["operation_id"], data["kind"], data["outcome"]),
			(operation_id, "test.journal_probe", "committed"),
		)
		self.assertEqual(data["target_doctype"], "Note")
		self.assertEqual(data["result"], {"note": data["target_name"], "title": title})
		# A read: no AI Operation is created, and a successful poll leaves no denial row.
		self.assertEqual(len(operations_for(ai.user)), 1)
		self.assertEqual(self.residue.audit_by_correlation(corr), [])

	def test_pending_unknown_and_failed_outcomes(self) -> None:
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		marker = unique("leak")
		cases = (
			(self.make_op(ai.user, status="pending"), "pending", "pending", None),
			(self.make_op(ai.user, status="unknown"), "unknown", "unknown", None),
			(self.make_op(ai.user, status="failed", last_error="slot_taken"), "ok", "failed", "slot_taken"),
			# A free-text last_error is never echoed: only a reason-code-shaped value is.
			(
				self.make_op(ai.user, status="failed", last_error=f"Traceback {marker}"),
				"ok",
				"failed",
				"operation_failed",
			),
		)
		for operation_id, envelope_status, outcome, error_code in cases:
			response, _corr = self.get_op(operation_id, ai.auth)
			self.assertEqual(response.status, 200, response.body)
			self.assertEqual(response.message["status"], envelope_status)
			data = response.message["data"]
			self.assertEqual(data["outcome"], outcome)
			self.assertIsNone(data["result"])
			self.assertEqual(data.get("error_code"), error_code)
			self.assertNotIn(marker, json.dumps(response.body))

	def test_no_secret_fields_in_response(self) -> None:
		"""E-07: credentials, tokens, codes and journal internals never leave the server."""
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		marker = unique("secret")
		result = {
			"session_id": "sess-1",
			"expires_at": "2026-12-01T10:00:00-05:00",
			"session_token": marker,
			"credential": marker,
			"nested": {"api_secret": marker, "verification_token": marker, "code": marker, "kept": 1},
			"items": [{"password": marker, "otp": marker, "service_code": "CONSULT"}],
		}
		operation_id = self.make_op(ai.user, result=result)
		response, _corr = self.get_op(operation_id, ai.auth)
		self.assertEqual(response.status, 200, response.body)
		body = json.dumps(response.body)
		self.assertNotIn(marker, body)
		for internal in (
			"request_fingerprint",
			"identity_key",
			"idempotency_key",
			"principal_id",
			"v1:sec02g",
		):
			self.assertNotIn(internal, body)
		self.assertEqual(
			response.message["data"]["result"],
			{
				"session_id": "sess-1",
				"expires_at": "2026-12-01T10:00:00-05:00",
				"nested": {"kept": 1},
				"items": [{"service_code": "CONSULT"}],
			},
		)


class TestGetOperationDenials(GetOperationTestCase):
	def test_cross_user_refused_without_existence_leak(self) -> None:
		owner = self.residue.user("owner", [AI_RECEPTIONIST])
		other = self.residue.user("other", [AI_RECEPTIONIST])
		operation_id = self.make_op(owner.user)
		response, corr = self.get_op(operation_id, other.auth, "cross-user")
		hidden = self.assertNotFound(response, corr, other.user, "operation_not_visible")
		self.assertNotIn(operation_id, json.dumps(response.body))
		response, corr = self.get_op(unique("missing")[:10], other.auth, "missing")
		missing = self.assertNotFound(response, corr, other.user, "operation_not_found")
		self.assertEqual(hidden, missing)  # identical apart from the correlation ID

	def test_cross_session_and_revoked_session_refused_without_existence_leak(self) -> None:
		"""OC-1: the owner may read only in the session the operation was claimed in. Real SEC-02b
		sessions: another session, no session, an ended, absolutely expired, idle or rotated credential
		and an unknown ID all answer the identical 404 (an ended or expired session is not 401
		``session_expired``: that would reveal the session exists)."""
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		live, other = self.residue.ai_session(ai), self.residue.ai_session(ai)
		ended, expired, idle, rotated = (self.residue.ai_session(ai) for _ in range(4))
		live_id = session_name(live)
		op_live = self.make_op(ai.user, session_id=live_id)
		op_none = self.make_op(ai.user)
		ops = {
			name: self.make_op(ai.user, session_id=session_name(header))
			for name, header in (("ended", ended), ("expired", expired), ("idle", idle), ("rotated", rotated))
		}
		frappe.db.rollback()
		frappe.set_user("Administrator")
		sessions.end_session(frappe.get_doc("AI Session", session_name(ended)), outcome="abandoned")
		past = sessions.utcnow() - timedelta(days=1)  # AI Session times are naive UTC (docs/12 §1.5)
		frappe.db.set_value("AI Session", session_name(expired), "expires_at", past, update_modified=False)
		frappe.db.set_value("AI Session", session_name(idle), "last_activity_at", past, update_modified=False)
		sessions.rotate_credential(frappe.get_doc("AI Session", session_name(rotated)))
		frappe.db.commit()
		activity_before = frappe.db.get_value("AI Session", live_id, "last_activity_at")

		ok, _corr = self.get_op(op_live, {**ai.auth, **live}, "own-session")
		self.assertEqual(ok.status, 200, ok.body)
		self.assertEqual(ok.message["operation_id"], op_live)
		# A poll is not session activity (docs/12 §2.2): last_activity_at is left as it was.
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("AI Session", live_id, "last_activity_at"), activity_before)

		missing = unique("missing")[:10]
		responses = []
		for operation_id, headers, reason in (
			(op_live, other, "operation_not_visible"),  # another session of the same principal
			(op_live, {}, "operation_not_visible"),  # no session presented
			(op_none, live, "operation_not_visible"),  # not bound to this session
			(ops["ended"], ended, "session_not_current"),  # ended session, its own operation
			(ops["expired"], expired, "session_not_current"),  # absolute expiry
			(ops["idle"], idle, "session_not_current"),  # idle expiry
			(ops["rotated"], rotated, "session_not_current"),  # superseded credential
			(missing, ended, "session_not_current"),
			(missing, expired, "session_not_current"),
			(missing, live, "operation_not_found"),  # unknown ID
		):
			response, corr = self.get_op(operation_id, {**ai.auth, **headers}, "cross-session")
			responses.append(self.assertNotFound(response, corr, ai.user, reason))
			self.assertNotIn(operation_id, json.dumps(response.body))
		self.assertEqual(len({json.dumps(r, sort_keys=True) for r in responses}), 1)
		# The session credential never reaches an audit row.
		for row in self.residue.audit_rows():
			for header in (live, other, ended, expired, idle, rotated):
				self.assertNotIn(header[SESSION_HEADER], frappe.as_json(row))

	def test_supervisor_reads_any_operation_staff_without_system_manager_cannot(self) -> None:
		"""S8: System Manager is the supervisor path; another staff role is refused."""
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		supervisor = self.residue.user("supervisor", [SUPERVISOR])
		agent = self.residue.user("agent", ["Agent"])
		operation_id = self.make_op(ai.user, session_id="sec02g-sess-A", result={"ticket_id": "T-1"})

		response, corr = self.get_op(operation_id, supervisor.auth, "supervisor")
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.message["status"], "committed")
		self.assertEqual(response.message["data"]["result"], {"ticket_id": "T-1"})
		self.assertEqual(self.residue.audit_by_correlation(corr), [])
		response, corr = self.get_op(unique("missing")[:10], supervisor.auth, "supervisor-missing")
		self.assertNotFound(response, corr, supervisor.user, "operation_not_found")

		response, corr = self.get_op(operation_id, agent.auth, "agent")
		self.assertError(response, 403, "forbidden")
		self.assertNotIn("T-1", json.dumps(response.body))
		self.assertOneDenialRow(corr, actor=agent.user, action=GET_OP, reason="role_missing")

	def test_anonymous_disabled_and_administrator_refused(self) -> None:
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		operation_id = self.make_op(ai.user)
		response, corr = self.get_op(operation_id, {}, "anon")
		self.assertError(response, 401, "unauthenticated")
		self.assertOneDenialRow(corr, actor="Guest", action=GET_OP, reason="no_credentials")

		user, cookie = self.login("sm", [SUPERVISOR])
		self.assertEqual(self.get_op(operation_id, cookie, "sm-session")[0].status, 200)

		frappe.db.set_value("User", ai.user, "enabled", 0)
		frappe.db.set_value("User", user, "enabled", 0)  # no controller hooks: the session is kept
		frappe.db.commit()
		response, corr = self.get_op(operation_id, ai.auth, "disabled-key")
		self.assertError(response, 401, "unauthenticated")
		self.assertOneDenialRow(corr, actor="Guest", reason="credential_rejected")
		response, corr = self.get_op(operation_id, cookie, "disabled-session")
		self.assertError(response, 401, "unauthenticated")
		self.assertOneDenialRow(corr, actor=user, action=GET_OP, reason="user_disabled")

		response, corr = self.get_op(operation_id, self.admin_auth(), "admin")  # E-06
		self.assertError(response, 403, "forbidden")
		self.assertOneDenialRow(corr, actor="Administrator", reason="administrator_not_ai_principal")

	def test_field_validation_and_wrong_verb(self) -> None:
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		for query, reason in (
			({}, "missing_field"),
			({"operation_id": "x" * 141}, "field_length"),
			# The session credential is a header only (E-07): as a request field it is refused.
			({"operation_id": "abc", "session_token": unique("tok")}, "unknown_field"),
		):
			corr = self.residue.correlation("invalid")
			response = http("GET", GET_OP_PATH, headers={**ai.auth, **corr}, query=query)
			self.assertError(response, 400, "invalid_request")
			self.assertOneDenialRow(corr["X-Correlation-ID"], action=GET_OP, reason=reason)
		corr = self.residue.correlation("verb")
		response = http("POST", GET_OP_PATH, headers={**ai.auth, **corr}, json_body={"operation_id": "abc"})
		self.assertError(response, 405, "method_not_allowed")
		self.assertOneDenialRow(corr["X-Correlation-ID"], reason="http_method_not_allowed")


class TestGetOperationEntryPoints(GetOperationTestCase):
	"""§7.3 SEC-02g (b): the §7.2 (b) covered-method list, incl. MCP ``call_method`` (E-01-E-03, E-09)."""

	def test_route_aliases(self) -> None:
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		operation_id = self.make_op(ai.user)
		query = {"operation_id": operation_id}
		for path in (GET_OP_PATH, f"/api/v1/method/{GET_OP}", f"{GET_OP_PATH}/"):
			response = http("GET", path, headers=ai.auth, query=query)
			self.assertEqual(response.status, 200, (path, response.body))
			self.assertEqual(response.message["operation_id"], operation_id)
		# The werkzeug test client refuses a query string both in the path and as an argument.
		for path, args in (
			(f"/api/v2/method/{GET_OP}", query),
			(f"{GET_OP_PATH}/extra", query),
			(f"/?cmd={GET_OP}&operation_id={operation_id}", None),
		):
			corr = self.residue.correlation("alias")
			response = http("GET", path, headers={**ai.auth, **corr}, query=args)
			self.assertError(response, 404, "route_not_supported")
			self.assertNotIn(f'"{operation_id}"', json.dumps(response.body))
			self.assertOneDenialRow(corr["X-Correlation-ID"], actor=ai.user, reason="route_alias_rejected")
			corr = self.residue.correlation("alias-anon")
			self.assertError(http("GET", path, headers=corr, query=args), 401, "unauthenticated")
			self.assertOneDenialRow(corr["X-Correlation-ID"], actor="Guest")

	def test_pre_dispatch_rejections(self) -> None:
		"""E-01/E-02: a malformed JSON body and a cookie-session POST without the CSRF token."""
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		corr = self.residue.correlation("badjson")
		response = http(
			"GET",
			GET_OP_PATH,
			headers={**ai.auth, **corr},
			data='{"operation_id": ',
			content_type="application/json",
		)
		self.assertError(response, 400, "invalid_request")
		self.assertOneDenialRow(corr["X-Correlation-ID"], action=GET_OP, outcome="denied")

		user, cookie = self.login("sm", [SUPERVISOR])
		sid = cookie["Cookie"].removeprefix("sid=")
		token = frappe.generate_hash()
		session = frappe.cache.hget("session", sid)
		session["data"]["csrf_token"] = token
		frappe.cache.hset("session", sid, session)
		corr = self.residue.correlation("csrf")
		response = http("POST", GET_OP_PATH, headers={**cookie, **corr}, json_body={"operation_id": "abc"})
		self.assertError(response, 401, "unauthenticated")
		self.assertOneDenialRow(corr["X-Correlation-ID"], action=GET_OP, reason="credential_rejected")
		# Control: with the token the request passes Frappe and reaches the boundary (GET only -> 405).
		corr = self.residue.correlation("csrf-ok")
		response = http(
			"POST",
			GET_OP_PATH,
			headers={**cookie, **corr, "X-Frappe-CSRF-Token": token},
			json_body={"operation_id": "abc"},
		)
		self.assertError(response, 405, "method_not_allowed")
		self.assertOneDenialRow(corr["X-Correlation-ID"], actor=user, reason="http_method_not_allowed")

	def test_mcp_call_method_is_refused_and_audited(self) -> None:
		"""E-03: a supervisor here is a System Manager, a desk user without a Nod role: the default-deny gate refuses
		its native MCP call before the body can run (I3, HTTP 200 tool error); the receptionist (Website User) and
		Guest are refused before dispatch; all audited."""
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		supervisor = self.residue.user("supervisor", [SUPERVISOR])
		operation_id = self.make_op(ai.user, result={"ticket_id": "T-1"})
		previous = frappe.db.get_single_value("System Settings", "enable_mcp")

		def restore() -> None:
			frappe.db.rollback()
			frappe.db.set_single_value("System Settings", "enable_mcp", previous)
			frappe.db.commit()

		self.addCleanup(restore)
		frappe.db.set_single_value("System Settings", "enable_mcp", 1)
		frappe.db.commit()

		def call(principal, path: str):
			corr = self.residue.correlation("mcp")
			response = http(
				"POST",
				path,
				headers={**(principal.auth if principal else {}), **corr, "Accept": "application/json"},
				json_body={
					"jsonrpc": "2.0",
					"id": 1,
					"method": "tools/call",
					"params": {
						"name": "call_method",
						"arguments": {"method": GET_OP, "args": {"operation_id": operation_id}},
					},
				},
			)
			self.assertNotIn("T-1", json.dumps(response.body))  # the covered body never ran
			return response, corr["X-Correlation-ID"]

		for path in ("/api/v2/mcp", "/api/v2/mcp/"):
			response, corr = call(supervisor, path)
			self.assertEqual(response.status, 200, response.body)
			self.assertTrue(response.body["result"]["isError"], response.body)
			assert_native_mcp_refused(self, response, corr, supervisor.user)
			for principal, status, code in ((ai, 403, "forbidden"), (None, 401, "unauthenticated")):
				response, corr = call(principal, path)
				self.assertEqual(response.status, status, response.body)
				self.assertOneDenialRow(
					corr,
					actor=principal.user if principal else "Guest",
					action=GET_OP,
					result_code=code,
					reason="mcp_transport_refused",
				)
