"""Nod MCP allowlist (council 2026-12-07; docs/12 §2.5): the only MCP surface a Nod record role holder gets.

Real HTTP through Frappe's WSGI application against ``/api/v2/mcp`` with one OAuth bearer token per person (the
only credential the gate accepts). Covers the council's required list: allowed paths per role, every refusal with
its framing and audit row, ``approve_action`` refused, ``cmd`` routing, duplicate keys, verb drift, the idempotency
key (required, invalid, replay, conflict, header conflict), cookie + bearer and API-key refusals, OAuth revocation by
``revoke_user_sessions``, the rate limit (429), the proposal cap, notifications, the AI roles, mixed roles, E2E-17
(supervisors denied the MIS reports), the report filter allowlist and the Frappe pins (tool registry, verb rule).

Frappe 16.56.0 is pinned by :func:`test_frappe_pins`; the ``frappe`` sources read by the pins are not in this repo.
"""

from __future__ import annotations

import inspect
import json
from typing import Any
from unittest.mock import patch

import frappe
from frappe.installer import update_site_config
from frappe.mcp.tools import methods as mcp_methods
from frappe.mcp.tools import registry
from frappe.utils import add_to_date, now_datetime

from ai_call_center import boundary, nod_access, nod_mcp, staff_sessions
from ai_call_center.boundary import AI_RECEPTIONIST
from ai_call_center.tests.support import Principal, http, unique
from ai_call_center.tests.test_nod02c_management import ManagementTestCase

MCP = "/api/v2/mcp"
ACCEPT = {"Accept": "application/json"}
SUPERVISOR = nod_access.SUPERVISOR_ROLE
MANAGER = nod_access.MANAGER_ROLE
TICKET_DETAIL = "ai_call_center.api.management_read.ticket_detail"
REQUEST_ACTION = "ai_call_center.api.management.request_action"
EXECUTE_ACTION = "ai_call_center.api.management.execute_action"
APPROVE_ACTION = "ai_call_center.api.management.approve_action"
QUERY_REPORT = "frappe.desk.query_report.run"
PING = "ai_call_center.api.ping"
MCP_TOOLS = (
	"search_doctype",
	"get_doctype_schema",
	"search_method",
	"get_method_schema",
	"list_document_methods",
	"list_documents",
	"get_document",
	"count_documents",
	"create_document",
	"update_document",
	"delete_document",
	"call_method",
	"call_document_method",
)
NOD_ROLES = (SUPERVISOR, MANAGER)


def rpc(method: str, params: dict[str, Any] | None = None, *, req_id: int = 1) -> dict[str, Any]:
	body: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
	if params is not None:
		body["params"] = params
	return body


def call_method(target: str, args: dict[str, Any] | None = None, *, key: str | None = None) -> dict[str, Any]:
	"""A ``tools/call`` of ``call_method`` naming ``target`` (``key`` goes in the arguments, where Nod sends it)."""
	arguments_args = dict(args or {})
	if key is not None:
		arguments_args["idempotency_key"] = key
	return rpc("tools/call", {"name": "call_method", "arguments": {"method": target, "args": arguments_args}})


class NodMcpCase(ManagementTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.previous_mcp = frappe.db.get_single_value("System Settings", "enable_mcp")
		self.addCleanup(self._restore_mcp)
		frappe.db.set_single_value("System Settings", "enable_mcp", 1)
		frappe.db.commit()
		self.tokens: list[tuple[str, str]] = []

	def _restore_mcp(self) -> None:
		frappe.db.rollback()
		frappe.db.set_single_value("System Settings", "enable_mcp", self.previous_mcp)
		frappe.db.commit()

	def bearer(self, principal: Principal) -> dict[str, str]:
		"""One OAuth bearer token for ``principal``: the only credential the Nod MCP gate accepts."""
		client = frappe.get_doc(
			{
				"doctype": "OAuth Client",
				"app_name": unique("nodmcp"),
				"scopes": "all openid",
				"default_redirect_uri": "http://localhost/callback",  # mandatory on OAuth Client (oauth_client.json)
			}
		).insert(ignore_permissions=True)
		token = unique("tok")
		frappe.get_doc(
			{
				"doctype": "OAuth Bearer Token",
				"access_token": token,
				"refresh_token": unique("ref"),
				"client": client.name,
				"user": principal.user,
				"scopes": "all openid",
				"expiration_time": add_to_date(now_datetime(), hours=1),
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.tokens.append((token, client.name))
		self.addCleanup(self._drop_token, token, client.name)  # runs before the residue cleanup (LIFO)
		return {"Authorization": f"Bearer {token}"}

	@staticmethod
	def _drop_token(token: str, client: str) -> None:
		frappe.db.rollback()
		frappe.db.delete("OAuth Bearer Token", {"access_token": token})
		frappe.db.delete("OAuth Client", {"name": client})
		frappe.db.commit()

	def mcp(self, headers: dict[str, str], body: Any, *, raw: str | None = None, path: str = MCP):
		corr = self.residue.correlation("nodmcp")
		all_headers = {**headers, **corr, **ACCEPT}
		if raw is not None:
			response = http("POST", path, headers=all_headers, data=raw, content_type="application/json")
		else:
			response = http("POST", path, headers=all_headers, json_body=body)
		return response, corr["X-Correlation-ID"]

	def envelope(self, response: Any) -> dict[str, Any]:
		"""A refused ``tools/call`` of the gate: HTTP 200 with an ``isError`` tool result whose text is the ACC envelope."""
		self.assertEqual(response.status, 200, response.body)
		self.assertTrue(response.body["result"]["isError"], response.body)
		return json.loads(response.body["result"]["content"][0]["text"])

	def tool_text(self, response: Any) -> str:
		"""An error the covered method itself raised (after authorization): the tool result's text is its reason."""
		self.assertEqual(response.status, 200, response.body)
		self.assertTrue(response.body["result"]["isError"], response.body)
		return response.body["result"]["content"][0]["text"]

	def proposal_id(self, response: Any) -> str:
		self.assertEqual(response.status, 200, response.body)
		return response.body["result"]["structuredContent"]["result"]["data"]["proposal_id"]

	def refusal_row(self, corr: str, *, actor: str, reason: str, **extra: Any) -> Any:
		rows = self.residue.audit_by_correlation(corr)
		self.assertEqual(len(rows), 1, rows)
		row = rows[0]
		self.assertEqual(row.action, "mcp_tool_refused", row)
		self.assertEqual(row.actor, actor)
		self.assertEqual(row.reason, reason, row)
		self.assertEqual(row.policy_version, boundary.POLICY_VERSION)
		for key, value in extra.items():
			self.assertEqual(row[key], value, (key, row))
		return row

	def no_rows(self, corr: str) -> None:
		self.assertEqual(self.residue.audit_by_correlation(corr), [])

	def proposals_of(self, user: str) -> int:
		frappe.db.rollback()
		return frappe.db.count("AI Management Proposal", {"principal_id": user})


class TestProtocolAndPrincipals(NodMcpCase):
	def test_allowed_protocol_methods_for_both_roles(self) -> None:
		for role in NOD_ROLES:
			principal = self.residue.user(f"nod-{role.split()[-1]}", [role], keys=False)
			headers = self.bearer(principal)
			for body in (
				rpc(
					"initialize",
					{
						"protocolVersion": "2025-11-25",
						"capabilities": {},
						"clientInfo": {"name": "t", "version": "1"},
					},
				),
				rpc("ping"),
				rpc("tools/list"),
			):
				response, corr = self.mcp(headers, body)
				self.assertEqual(response.status, 200, (role, body, response.body))
				self.assertIn("result", response.body)
				self.no_rows(corr)  # an authorized success writes no refusal row

	def test_tools_list_exposes_the_native_tools_but_only_call_method_is_callable(self) -> None:
		principal = self.manager("list-sup")
		response, corr = self.mcp(self.bearer(principal), rpc("tools/list"))
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(sorted(t["name"] for t in response.body["result"]["tools"]), sorted(MCP_TOOLS))
		self.no_rows(corr)

	def test_refused_protocol_method_is_a_jsonrpc_403_with_a_refusal_row(self) -> None:
		principal = self.manager("proto")
		response, corr = self.mcp(self.bearer(principal), rpc("resources/list"))
		self.assertEqual(response.status, 403, response.body)
		self.assertEqual(response.body["error"]["message"], "method_not_allowed", response.body)
		self.refusal_row(corr, actor=principal.user, reason="method_not_allowed")

	def test_notifications_are_accepted_and_never_dispatch(self) -> None:
		principal = self.manager("notify")
		response, corr = self.mcp(
			self.bearer(principal), {"jsonrpc": "2.0", "method": "notifications/initialized"}
		)
		self.assertEqual(response.status, 202, response.body)
		self.no_rows(corr)

	def test_guest_is_refused_before_the_gate(self) -> None:
		guest, corr = self.mcp({}, rpc("ping"))
		self.assertIn(guest.status, (401, 403), guest.body)
		self.no_rows(corr)  # Guest never reaches the gate: Frappe refuses it before the allowlist

	def test_ai_roles_stay_refused_even_with_a_nod_role(self) -> None:
		principal = self.residue.user("ai-nod", [AI_RECEPTIONIST, SUPERVISOR], keys=False)
		response, _ = self.mcp(self.bearer(principal), rpc("ping"))
		self.assertEqual(response.status, 403, response.body)
		self.assertNotIn("result", response.body)  # declined before the MCP transport ran

	def test_mixed_nod_and_agent_role_is_refused(self) -> None:
		principal = self.residue.user("mixed-agent", [SUPERVISOR, "Agent"], keys=False)
		response, corr = self.mcp(self.bearer(principal), rpc("ping"))
		self.assertEqual(response.status, 403, response.body)
		self.refusal_row(corr, actor=principal.user, reason="mixed_role_refused")

	def test_protected_field_reader_is_refused(self) -> None:
		principal = self.manager("prot-reader")
		with patch.object(nod_access, "reads_protected_fields", return_value=True):
			response, corr = self.mcp(self.bearer(principal), rpc("ping"))
		self.assertEqual(response.status, 403, response.body)
		self.refusal_row(corr, actor=principal.user, reason="nod_principal_reads_protected_fields")

	def test_api_key_and_cookie_without_bearer_are_refused(self) -> None:
		principal = self.manager("keyonly")  # holds an API key
		response, corr = self.mcp(principal.auth, rpc("ping"))
		self.assertEqual(response.status, 403, response.body)
		self.refusal_row(corr, actor=principal.user, reason="credential_not_oauth")
		desk_principal, desk = self.desk("cookieonly", [SUPERVISOR])
		# Full Desk headers (Cookie + CSRF token), so the request reaches the gate rather than failing CSRF first.
		response, corr = self.mcp(desk, rpc("ping"))
		self.assertEqual(response.status, 403, response.body)
		self.refusal_row(corr, actor=desk_principal.user, reason="credential_not_oauth")

	def test_cookie_and_bearer_together_are_refused(self) -> None:
		desk_principal, desk = self.desk("both", [SUPERVISOR])
		headers = {
			**self.bearer(desk_principal),
			**desk,
		}  # Cookie + X-Frappe-CSRF-Token, as a Desk session sends
		response, corr = self.mcp(headers, rpc("ping"))
		self.assertEqual(response.status, 403, response.body)
		self.refusal_row(corr, actor=desk_principal.user, reason="cookie_and_bearer")

	def test_oauth_token_is_revoked_by_revoke_user_sessions(self) -> None:
		principal = self.manager("revoke")
		headers = self.bearer(principal)
		response, _ = self.mcp(headers, rpc("ping"))
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.body["result"]["structuredContent"]["result"], "pong")
		staff_sessions.revoke_user_sessions(principal.user, reason="test_oauth_revocation")
		response, _ = self.mcp(headers, rpc("ping"))
		self.assertEqual(response.status, 401, response.body)
		self.assertNotIn("result", response.body)

	def test_rate_limit_answers_429_for_every_attempt(self) -> None:
		principal = self.manager("ratelimit")
		headers = self.bearer(principal)
		with patch.object(nod_mcp, "nod_mcp_rate_limit", return_value=2):
			statuses = [self.mcp(headers, rpc("ping"))[0].status for _ in range(3)]
		self.assertEqual(statuses, [200, 200, 429])

	def test_gate_that_cannot_decide_refuses(self) -> None:
		principal = self.manager("failclosed")
		with patch.object(nod_mcp, "_authorize_call", side_effect=RuntimeError("boom")):
			response, corr = self.mcp(self.bearer(principal), call_method(TICKET_DETAIL, {"ticket_id": "x"}))
		self.assertEqual(self.envelope(response)["reason"], "gate_error")
		self.refusal_row(corr, actor=principal.user, reason="gate_error")


class TestToolsAndTargets(NodMcpCase):
	def test_ticket_detail_is_allowed_for_the_supervisor_only(self) -> None:
		supervisor = self.manager("td-sup")
		response, corr = self.mcp(
			self.bearer(supervisor), call_method(TICKET_DETAIL, {"ticket_id": "NO-SUCH-TICKET"})
		)
		# The covered method ran (its own refusal, not_found, is the tool result) and is audited as the method.
		self.assertEqual(response.status, 200, response.body)
		self.assertTrue(response.body["result"]["isError"], response.body)
		self.assertEqual(response.body["result"]["content"][0]["text"], "not_found")
		rows = self.residue.audit_by_correlation(corr)
		self.assertEqual([(r.action, r.result_code) for r in rows], [(TICKET_DETAIL, "not_found")])

		manager = self.residue.user("td-mgr", [MANAGER], keys=False)
		response, corr = self.mcp(self.bearer(manager), call_method(TICKET_DETAIL, {"ticket_id": "x"}))
		self.assertEqual(self.envelope(response)["reason"], "role_missing")
		row = self.refusal_row(corr, actor=manager.user, reason="role_missing", target_name=None)
		self.assertIn('"tool": "call_method"', row.details)  # a refused call_method call names its tool

	def test_every_other_tool_is_refused_with_the_envelope(self) -> None:
		principal = self.manager("othertools")
		headers = self.bearer(principal)
		for tool in MCP_TOOLS:
			if tool == "call_method":
				continue
			body = rpc("tools/call", {"name": tool, "arguments": {"doctype": "ToDo", "name": "x"}})
			response, corr = self.mcp(headers, body)
			self.assertEqual(self.envelope(response)["reason"], "tool_not_allowed", tool)
			row = self.refusal_row(corr, actor=principal.user, reason="tool_not_allowed")
			self.assertIn(
				'"tool": null', row.details, tool
			)  # any other tool is recorded as None, never echoed

	def test_approve_action_is_refused_for_every_nod_role(self) -> None:
		for role in NOD_ROLES:
			principal = self.residue.user(f"approve-{role.split()[-1]}", [role], keys=False)
			response, corr = self.mcp(
				self.bearer(principal),
				call_method(APPROVE_ACTION, {"proposal_id": "x", "approve": True}, key=unique("key")),
			)
			self.assertEqual(self.envelope(response)["reason"], "target_not_allowed", role)
			self.refusal_row(corr, actor=principal.user, reason="target_not_allowed")
			self.assertEqual(self.proposals_of(principal.user), 0)

	def test_manager_is_refused_request_and_execute_by_role(self) -> None:
		manager = self.residue.user("req-mgr", [MANAGER], keys=False)
		for target in (REQUEST_ACTION, EXECUTE_ACTION):
			response, corr = self.mcp(
				self.bearer(manager),
				call_method(target, {"proposal_id": "x", "approval_id": "apv_x"}, key=unique("key")),
			)
			self.assertEqual(self.envelope(response)["reason"], "role_missing", target)
			self.refusal_row(corr, actor=manager.user, reason="role_missing")

	def test_cmd_key_routes_to_a_refusal_not_to_the_method(self) -> None:
		principal = self.manager("cmd")
		body = call_method(REQUEST_ACTION, {"action": "request_callback"}, key=unique("key"))
		body["cmd"] = REQUEST_ACTION
		response, corr = self.mcp(self.bearer(principal), body)
		self.assertEqual(self.envelope(response)["reason"], "cmd_key_refused")
		self.refusal_row(corr, actor=principal.user, reason="cmd_key_refused")
		self.assertEqual(self.proposals_of(principal.user), 0)

	def test_duplicate_json_keys_are_refused(self) -> None:
		principal = self.manager("dupkeys")
		raw = (
			'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"call_method","arguments":'
			'{"method":"frappe.ping","method":"' + TICKET_DETAIL + '","args":{"ticket_id":"x"}}}}'
		)
		response, corr = self.mcp(self.bearer(principal), None, raw=raw)
		self.assertEqual(response.status, 400, response.body)
		self.assertEqual(response.body["error"]["message"], "duplicate_json_key", response.body)
		self.refusal_row(corr, actor=principal.user, reason="duplicate_json_key")

	def test_verb_drift_is_refused(self) -> None:
		principal = self.manager("drift")
		drifted = nod_mcp.Target("POST", (SUPERVISOR,))  # the pinned verb of ticket_detail is GET
		with patch.dict(nod_mcp.TARGETS, {TICKET_DETAIL: drifted}):
			response, corr = self.mcp(self.bearer(principal), call_method(TICKET_DETAIL, {"ticket_id": "x"}))
		self.assertEqual(self.envelope(response)["reason"], "verb_drift")
		self.refusal_row(corr, actor=principal.user, reason="verb_drift")

	def test_server_script_substitution_is_refused(self) -> None:
		principal = self.manager("script")
		with patch.object(nod_mcp, "_server_script_names", return_value=frozenset({TICKET_DETAIL})):
			response, corr = self.mcp(self.bearer(principal), call_method(TICKET_DETAIL, {"ticket_id": "x"}))
		self.assertEqual(self.envelope(response)["reason"], "server_script_rejected")
		self.refusal_row(corr, actor=principal.user, reason="server_script_rejected")

	def test_override_substitution_is_refused(self) -> None:
		principal = self.manager("override")
		real = frappe.override_whitelisted_method

		def substitute(method: str) -> str:
			return f"{method}.overridden" if method == TICKET_DETAIL else real(method)

		with patch("frappe.override_whitelisted_method", side_effect=substitute):
			response, corr = self.mcp(self.bearer(principal), call_method(TICKET_DETAIL, {"ticket_id": "x"}))
		self.assertEqual(self.envelope(response)["reason"], "override_rejected")
		self.refusal_row(corr, actor=principal.user, reason="override_rejected")

	def test_execute_action_over_mcp_is_off_by_default(self) -> None:
		"""Council condition (2026-12-07): execute_action over MCP needs the site flag; refused with its own code."""
		supervisor = self.manager("exec-off")
		response, corr = self.mcp(
			self.bearer(supervisor),
			call_method(EXECUTE_ACTION, {"proposal_id": "x", "approval_id": "apv_x"}, key=unique("key")),
		)
		self.assertEqual(self.envelope(response)["code"], nod_mcp.EXECUTE_DISABLED)
		row = self.refusal_row(corr, actor=supervisor.user, reason="mcp_execute_disabled")
		self.assertIn('"tool": "call_method"', row.details)
		self.assertEqual(self.proposals_of(supervisor.user), 0)

	def test_execute_action_over_mcp_flag_parses_strictly_and_fails_closed(self) -> None:
		supervisor = self.manager("exec-odd")
		for value in ("0", "false", "off", "None ", 2):
			with self.subTest(value=value):
				self.configure_site_flag(nod_mcp.EXECUTE_FLAG, value)
				self.assertFalse(nod_mcp.execute_over_mcp_allowed())
				response, _ = self.mcp(
					self.bearer(supervisor),
					call_method(
						EXECUTE_ACTION, {"proposal_id": "x", "approval_id": "apv_x"}, key=unique("key")
					),
				)
				self.assertEqual(self.envelope(response)["code"], nod_mcp.EXECUTE_DISABLED)

	def test_execute_action_over_mcp_passes_the_gate_when_the_site_flag_is_set(self) -> None:
		supervisor = self.manager("exec-on")
		self.configure_site_flag(nod_mcp.EXECUTE_FLAG, 1)
		response, corr = self.mcp(
			self.bearer(supervisor),
			call_method(
				EXECUTE_ACTION, {"proposal_id": unique("nope"), "approval_id": "apv_x"}, key=unique("key")
			),
		)
		# The covered method answers for the synthetic proposal (its own error); the gate let the call through.
		self.assertEqual(response.status, 200, response.body)
		self.assertNotIn(nod_mcp.EXECUTE_DISABLED, json.dumps(response.body))
		rows = self.residue.audit_by_correlation(corr)
		self.assertFalse([r for r in rows if r.action == "mcp_tool_refused"], rows)

	def configure_site_flag(self, key: str, value: Any) -> None:
		"""Site config, as the other tests do (the WSGI request runs on a worker thread that reads site config)."""
		update_site_config(key, value)
		frappe.local.conf[key] = value

		def restore() -> None:
			update_site_config(key, "None")  # removes the key and clears the config cache
			frappe.local.conf.pop(key, None)

		self.addCleanup(restore)


class TestIdempotencyAndProposals(NodMcpCase):
	def request_body(
		self, ticket: str, *, key: str | None, reason: str = "Synthetic workload balancing"
	) -> dict:
		assignee = self.agent(unique("assignee"))
		return call_method(
			REQUEST_ACTION,
			{
				"action": "reassign_ticket",
				"target_id": ticket,
				"args": {"assignee": assignee},
				"reason": reason,
				"expected_version": self.version(ticket),
			},
			key=key,
		)

	def test_idempotency_key_is_required_and_validated(self) -> None:
		principal = self.manager("keyreq")
		ticket = self.ticket()
		headers = self.bearer(principal)
		response, corr = self.mcp(headers, self.request_body(ticket, key=None))
		self.assertEqual(self.envelope(response)["reason"], "idempotency_key_required")
		self.refusal_row(corr, actor=principal.user, reason="idempotency_key_required")
		for bad in ("k" * 129, "ключ"):
			response, corr = self.mcp(headers, self.request_body(ticket, key=bad))
			self.assertEqual(self.envelope(response)["reason"], "idempotency_key_invalid", bad[:8])
			self.refusal_row(corr, actor=principal.user, reason="idempotency_key_invalid")
		self.assertEqual(self.proposals_of(principal.user), 0)

	def test_idempotency_replay_returns_the_same_proposal_and_a_conflict_is_refused(self) -> None:
		principal = self.manager("replay")
		ticket = self.ticket()
		headers = self.bearer(principal)
		key = unique("key")
		proposal = self.proposal_id(self.mcp(headers, self.request_body(ticket, key=key))[0])
		replay, _ = self.mcp(headers, self.request_body(ticket, key=key))
		self.assertEqual(self.proposal_id(replay), proposal)
		self.assertEqual(self.proposals_of(principal.user), 1)  # the replay wrote nothing
		conflict, corr = self.mcp(
			headers, self.request_body(ticket, key=key, reason="A different reason for the same key")
		)
		self.assertEqual(self.tool_text(conflict), "request_mismatch")
		self.assertEqual(self.proposals_of(principal.user), 1)
		self.assertEqual(self.residue.audit_by_correlation(corr)[0].result_code, "idempotency_conflict")

	def test_idempotency_header_that_conflicts_with_the_argument_is_refused(self) -> None:
		principal = self.manager("hdrconflict")
		ticket = self.ticket()
		headers = {**self.bearer(principal), "Idempotency-Key": unique("other")}
		response, _ = self.mcp(headers, self.request_body(ticket, key=unique("key")))
		self.assertEqual(self.tool_text(response), "idempotency_key_conflict")
		self.assertEqual(self.proposals_of(principal.user), 0)

	def test_proposal_cap_is_five_open_proposals(self) -> None:
		principal = self.manager("cap")
		ticket = self.ticket()
		headers = self.bearer(principal)
		for index in range(5):
			response, _ = self.mcp(
				headers, self.request_body(ticket, key=unique("key"), reason=f"Synthetic cap test {index}")
			)
			self.assertEqual(response.status, 200, response.body)
		response, _ = self.mcp(headers, self.request_body(ticket, key=unique("key"), reason="sixth"))
		self.assertEqual(self.tool_text(response), "proposal_cap_reached")
		self.assertEqual(self.proposals_of(principal.user), 5)

	def test_execute_action_requires_the_key_too(self) -> None:
		principal = self.manager("execkey")
		response, corr = self.mcp(
			self.bearer(principal), call_method(EXECUTE_ACTION, {"proposal_id": "x", "approval_id": "apv_x"})
		)
		self.assertEqual(self.envelope(response)["reason"], "idempotency_key_required")
		self.refusal_row(corr, actor=principal.user, reason="idempotency_key_required")


class TestReports(NodMcpCase):
	def report(self, principal: Principal, name: str, filters: Any = None, **extra: Any) -> tuple[Any, str]:
		args: dict[str, Any] = {"report_name": name, "filters": {} if filters is None else filters, **extra}
		return self.mcp(self.bearer(principal), call_method(QUERY_REPORT, args))

	def test_mis_report_is_denied_to_a_supervisor_and_audited(self) -> None:
		"""E2E-17: the gate lets the call through; Frappe's own report permission denies it (a tool error)."""
		supervisor = self.manager("e2e17")
		response, corr = self.report(
			supervisor, "AI Operations KPIs", {"from_date": "2026-12-01", "to_date": "2026-12-07"}
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertTrue(response.body["result"]["isError"], response.body)
		row = self.refusal_row(corr, actor=supervisor.user, reason="native_refused", result_code="forbidden")
		self.assertIn('"report": "AI Operations KPIs"', row.details)

	def test_manager_report_with_allowed_filters_passes_the_gate(self) -> None:
		manager = self.residue.user("kpi-mgr", [MANAGER], keys=False)
		_response, corr = self.report(manager, "AI Operations KPIs", {"from_date": "2026-12-01"})
		rows = self.residue.audit_by_correlation(corr)
		self.assertFalse([r for r in rows if r.action == "mcp_tool_refused" and r.reason != "native_refused"])

	def test_filter_allowlist_refuses_everything_else(self) -> None:
		supervisor = self.manager("filters")
		cases = (
			({"report_name": "AI Team Queue", "filters": {}, "user": "x"}, "report_argument_not_allowed"),
			(
				{"report_name": "AI Team Queue", "filters": {}, "ignore_prepared_report": True},
				"report_argument_not_allowed",
			),
			(
				{"report_name": "AI Team Queue", "filters": {"priority": "High", "custom": 1}},
				"report_filter_not_allowed",
			),
			(
				{"report_name": "AI Team Queue", "filters": {"team": {"nested": 1}}},
				"report_filter_value_type",
			),
			({"report_name": "AI Team Queue", "filters": '{"team": "x"}'}, "report_filter_invalid"),
			({"report_name": "Customer Ledger", "filters": {}}, "report_not_allowed"),
		)
		for args, reason in cases:
			response, corr = self.mcp(self.bearer(supervisor), call_method(QUERY_REPORT, args))
			self.assertEqual(self.envelope(response)["reason"], reason, args)
			self.refusal_row(corr, actor=supervisor.user, reason=reason)

	def test_allowlisted_report_filters_are_literal(self) -> None:
		self.assertEqual(
			{name: sorted(keys) for name, keys in nod_mcp.REPORT_FILTERS.items()},
			{
				"AI Team Queue": ["priority", "status_category", "team"],
				"AI Operations KPIs": ["from_date", "grouping", "to_date"],
				"AI Staffing Suggestion": ["shift_minutes", "target_utilization", "to_date"],
			},
		)


class TestPins(NodMcpCase):
	def test_frappe_pins(self) -> None:
		"""The allowlist is coupled to Frappe 16.56.0 (council residual): these fail loudly on an upgrade."""
		self.assertEqual(frappe.__version__, "16.56.0")
		self.assertEqual(
			[tool.name for tool in registry()],
			[
				"search_doctype",
				"get_doctype_schema",
				"search_method",
				"get_method_schema",
				"list_document_methods",
				"list_documents",
				"get_document",
				"count_documents",
				"create_document",
				"update_document",
				"delete_document",
				"call_method",
				"call_document_method",
			],
		)
		source = inspect.getsource(mcp_methods.request_method)
		self.assertIn('request.method = "GET"', source)
		self.assertIn('"GET" not in allowed or "POST" in allowed', source)

	def test_verb_rule_matches_the_pinned_verbs(self) -> None:
		self.assertEqual(
			{name: target.verb for name, target in nod_mcp.TARGETS.items()},
			{
				TICKET_DETAIL: "GET",
				REQUEST_ACTION: "POST",
				EXECUTE_ACTION: "POST",
				QUERY_REPORT: "POST",
			},
		)
		from frappe.desk import query_report

		self.assertEqual(nod_mcp.derived_verb(query_report.run), "POST")
		self.assertEqual(nod_mcp.derived_verb(frappe.get_attr(TICKET_DETAIL)), "GET")
		self.assertEqual(nod_mcp.derived_verb(frappe.get_attr(REQUEST_ACTION)), "POST")

	def test_model_supplied_reason_is_labelled_untrusted(self) -> None:
		"""Item 6 (council): the requester's free-text reason is model output shown to the approver in Desk. Small Text is
		escaped on the read-only display (frappe base_input.set_disp_area), and the JS never renders it."""
		field = frappe.get_meta("AI Management Proposal").get_field("reason")
		self.assertEqual(field.fieldtype, "Small Text")
		self.assertIn("requester's assistant", field.description or "")
		self.assertIn("may be untrusted", field.description or "")

	def test_ai_roles_and_the_targets_are_disjoint(self) -> None:
		self.assertFalse(boundary.AI_ROLES & set(NOD_ROLES))
		self.assertNotIn(APPROVE_ACTION, nod_mcp.TARGETS)
