"""Nod MCP allowlist (council 2026-12-07; docs/12 §2.5): the only MCP surface a Nod record role holder gets.

Real HTTP through Frappe's WSGI application against ``/api/v2/mcp`` with one OAuth bearer token per person (the
only credential the gate accepts). Covers the council's required list: allowed paths per role, every refusal with
its framing and audit row, ``approve_action`` refused, ``cmd`` routing, duplicate keys, verb drift, the idempotency
key (required, invalid, replay, conflict, header conflict), cookie + bearer and API-key refusals, OAuth revocation by
``revoke_user_sessions``, the rate limit (429), the proposal cap, notifications, the AI roles, mixed roles, E2E-17
(supervisors denied the MIS reports), the report filter allowlist and the Frappe pins (tool registry, verb rule).

Frappe 16.65.0 is pinned by :func:`test_frappe_pins`; the ``frappe`` sources read by the pins are not in this repo.
"""

from __future__ import annotations

import dataclasses
import inspect
import json
import threading
from typing import Any
from unittest.mock import patch

import frappe
from frappe.installer import update_site_config
from frappe.mcp import protocol
from frappe.mcp.tools import methods as mcp_methods
from frappe.mcp.tools import registry
from frappe.utils import add_to_date, now_datetime

from ai_call_center import boundary, management, nod_access, nod_mcp, staff_sessions
from ai_call_center.boundary import AI_RECEPTIONIST, InProgress
from ai_call_center.tests.auto02_support import RaceErrorLogs
from ai_call_center.tests.support import (
	NATIVE_MCP_REFUSED,
	Principal,
	assert_native_mcp_refused,
	http,
	set_enable_mcp,
	unique,
)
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
	"search_doctypes",
	"get_doctype_schema",
	"search_methods",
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


def as_latest(body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
	"""The latest-revision form of ``body`` (Frappe's ``test_transport`` shape): ``params._meta`` with the protocol
	version and client capabilities, and the ``MCP-Protocol-Version`` and ``Mcp-Method`` headers the transport checks
	against it (``Mcp-Name`` too for ``tools/call``). Returns the body and the headers to send with it."""
	params = {
		**body.get("params", {}),
		"_meta": {protocol.META_VERSION: protocol.LATEST_VERSION, protocol.META_CAPABILITIES: {}},
	}
	headers = {"MCP-Protocol-Version": protocol.LATEST_VERSION, "Mcp-Method": body["method"]}
	if body["method"] == "tools/call":
		headers["Mcp-Name"] = params["name"]
	return {**body, "params": params}, headers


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

	def mcp(
		self,
		headers: dict[str, str],
		body: Any,
		*,
		raw: str | None = None,
		path: str = MCP,
		on_worker: Any = None,
	):
		corr = self.residue.correlation("nodmcp")
		all_headers = {**headers, **corr, **ACCEPT}
		if raw is not None:
			response = http(
				"POST",
				path,
				headers=all_headers,
				data=raw,
				content_type="application/json",
				on_worker=on_worker,
			)
		else:
			response = http("POST", path, headers=all_headers, json_body=body, on_worker=on_worker)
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
		"""A successful ``call_method`` result: ``structuredContent`` is ``{"result": <the method's Outcome>}`` (Frappe's
		``tools.success_result``); a tool error (``isError``) has no structuredContent, so it is asserted first."""
		self.assertEqual(response.status, 200, response.body)
		self.assertFalse(response.body["result"].get("isError"), response.body)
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

	def no_refusal_row(self, corr: str) -> None:
		self.assertFalse(
			[r for r in self.residue.audit_by_correlation(corr) if r.action == "mcp_tool_refused"]
		)

	def report(self, principal: Principal, name: str, filters: Any = None, **extra: Any) -> tuple[Any, str]:
		"""A ``frappe.desk.query_report.run`` call over the Nod MCP gate (shared by the report tests)."""
		args: dict[str, Any] = {"report_name": name, "filters": {} if filters is None else filters, **extra}
		return self.mcp(self.bearer(principal), call_method(QUERY_REPORT, args))

	def proposals_of(self, user: str) -> int:
		frappe.db.rollback()
		return frappe.db.count("AI Management Proposal", {"principal_id": user})

	def configure_site_flag(self, key: str, value: Any) -> None:
		"""Site config, as the other tests do (the WSGI request runs on a worker thread that reads site config)."""
		update_site_config(key, value)
		frappe.local.conf[key] = value

		def restore() -> None:
			update_site_config(key, "None")  # removes the key and clears the config cache
			frappe.local.conf.pop(key, None)

		self.addCleanup(restore)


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

	def test_tools_list_advertises_only_call_method_to_a_gated_principal(self) -> None:
		"""Council 2026-12-08 (TOOLSELECT): a gated principal's tools/list names call_method alone, with a method enum
		and a description of the targets that work for the caller's roles; the native tools stay refused on tools/call
		(the refusal tests). The manager is refused ticket_detail and request_action (role_missing), so it sees neither."""
		expected = {
			SUPERVISOR: [QUERY_REPORT, TICKET_DETAIL, REQUEST_ACTION],  # execute_action is off by default
			MANAGER: [QUERY_REPORT],
		}
		for role in NOD_ROLES:
			with self.subTest(role=role):
				principal = self.residue.user(f"list-{role.split()[-1]}", [role], keys=False)
				response, corr = self.mcp(self.bearer(principal), rpc("tools/list"))
				self.assertEqual(response.status, 200, response.body)
				tools = response.body["result"]["tools"]
				self.assertEqual([t["name"] for t in tools], ["call_method"])
				tool = tools[0]
				self.assertEqual(tool["inputSchema"]["required"], ["method"])
				self.assertFalse(tool["inputSchema"]["additionalProperties"])
				self.assertEqual(tool["inputSchema"]["properties"]["method"]["enum"], expected[role])
				text = tool["description"]
				for target in (QUERY_REPORT, TICKET_DETAIL, REQUEST_ACTION, EXECUTE_ACTION):
					if target in expected[role]:
						self.assertIn(target, text)
					else:
						self.assertNotIn(target, text)
				reports = {
					SUPERVISOR: (["AI Team Queue"], ["AI Operations KPIs", "AI Staffing Suggestion"]),
					# the manager holds no HD Ticket report permission (NOD-02b grants it to the supervisor only)
					MANAGER: (["AI Operations KPIs", "AI Staffing Suggestion"], ["AI Team Queue"]),
				}[role]
				for report in reports[0]:
					self.assertIn(report, text)
				for report in reports[1]:
					self.assertNotIn(report, text)  # E2E-17: native report permission refuses it
				if REQUEST_ACTION in expected[role]:
					self.assertIn("reused unchanged when retrying", text)  # one key per logical operation
				else:
					self.assertNotIn("idempotency_key", text)
				self.assertIn("report_name", text)
				if role == SUPERVISOR:
					self.assertIn("overdue", text)
				self.assertNotIn(APPROVE_ACTION, text)
				self.assertNotIn("approve_action", text)
				for native in MCP_TOOLS:
					if native != nod_mcp.TOOL:
						self.assertNotIn(native, text, native)
				self.no_rows(corr)  # an authorized success writes no refusal row

	def test_tools_list_follows_a_custom_role_override_of_a_report(self) -> None:
		"""Frappe's effective report permission decides the listed reports: a Custom Role override that restricts
		AI Operations KPIs to System Manager removes it from the manager's list (Report.is_permitted)."""
		custom = frappe.get_doc(
			{"doctype": "Custom Role", "report": "AI Operations KPIs", "roles": [{"role": "System Manager"}]}
		).insert(ignore_permissions=True)

		def drop_override() -> None:
			frappe.delete_doc("Custom Role", custom.name, ignore_permissions=True)
			frappe.db.commit()

		self.addCleanup(drop_override)
		frappe.db.commit()
		principal = self.residue.user("list-override", [MANAGER], keys=False)
		response, corr = self.mcp(self.bearer(principal), rpc("tools/list"))
		self.assertEqual(response.status, 200, response.body)
		text = response.body["result"]["tools"][0]["description"]
		self.assertIn("AI Staffing Suggestion", text)
		self.assertNotIn("AI Operations KPIs", text)
		self.no_rows(corr)

	def test_tools_list_drops_a_disabled_report_and_its_method(self) -> None:
		"""A disabled AI Team Queue is not callable (get_report_doc), so a supervisor, who may run no other MIS report,
		is listed neither the report nor frappe.desk.query_report.run."""

		def enable() -> None:
			frappe.db.set_value("Report", "AI Team Queue", "disabled", 0)
			frappe.db.commit()

		self.addCleanup(enable)
		frappe.db.set_value("Report", "AI Team Queue", "disabled", 1)
		frappe.db.commit()
		principal = self.residue.user("list-disabled", [SUPERVISOR], keys=False)
		response, corr = self.mcp(self.bearer(principal), rpc("tools/list"))
		self.assertEqual(response.status, 200, response.body)
		tool = response.body["result"]["tools"][0]
		self.assertEqual(tool["inputSchema"]["properties"]["method"]["enum"], [TICKET_DETAIL, REQUEST_ACTION])
		self.assertNotIn("AI Team Queue", tool["description"])
		self.assertNotIn(QUERY_REPORT, tool["description"])
		self.no_rows(corr)

	def test_tools_list_for_a_non_gated_desk_user_is_refused(self) -> None:
		"""I3 (default deny): a Desk user without a Nod role never gets Frappe's native tool list. The refusal is a
		JSON-RPC 403 and leaves one ``mcp_tool_refused`` row (it was the documented residual before I3)."""
		plain = self.residue.user("list-plain", ["Desk User"], keys=False)
		response, corr = self.mcp(self.bearer(plain), rpc("tools/list"))
		self.assertEqual(response.status, 403, response.body)
		self.assertNotIn("tools", str(response.body))
		self.assertEqual(response.body["error"]["code"], protocol.INVALID_REQUEST, response.body)
		self.refusal_row(corr, actor=plain.user, reason=NATIVE_MCP_REFUSED, result_code="policy_refused")

	def disable_mcp(self) -> None:
		frappe.db.set_single_value("System Settings", "enable_mcp", 0)
		frappe.db.commit()

	def test_disabled_mcp_answers_frappes_native_404_to_a_caller_without_a_nod_role(self) -> None:
		"""Disabled mode (docs/12 §2.5, docs/15, ``acc_frappe_boundary.py --mcp-mode disabled``): with
		``enable_mcp = 0`` Frappe's own entry point answers 404 and the default-deny gate stays out of the way, so a
		Desk user gets the native 404 (not the gate's 403) on every method. The gate writes no ``native_mcp_not_permitted``
		row; the only row is the boundary's existing one for a ``call_method`` of a covered method
		(``mcp_transport_refused``, ``not_found``, HTTP 404). Nothing is opened: Frappe refuses and nothing runs."""
		self.disable_mcp()
		plain = self.residue.user("disabled-plain", ["Desk User"], keys=False)
		headers = self.bearer(plain)
		for body in (rpc("tools/list"), rpc("initialize")):
			response, corr = self.mcp(headers, body)
			self.assertEqual(response.status, 404, (body["method"], response.body))
			self.assertNotIn(NATIVE_MCP_REFUSED, str(response.body))
			self.no_rows(corr)
		response, corr = self.mcp(headers, call_method(TICKET_DETAIL))
		self.assertEqual(response.status, 404, response.body)
		self.assertNotIn(NATIVE_MCP_REFUSED, str(response.body))
		rows = self.residue.audit_by_correlation(corr)  # the boundary's existing row for a covered call_method
		self.assertEqual(len(rows), 1, rows)
		self.assertEqual(
			(rows[0].actor, rows[0].action, rows[0].reason, rows[0].result_code),
			(plain.user, TICKET_DETAIL, "mcp_transport_refused", "not_found"),
			rows[0],
		)
		for name in MCP_TOOLS:
			response, corr = self.mcp(headers, rpc("tools/call", {"name": name, "arguments": {}}))
			self.assertEqual(response.status, 404, (name, response.body))
			self.no_rows(corr)

	def test_enabled_mcp_still_refuses_a_caller_without_a_nod_role_after_disabled_mode(self) -> None:
		"""The disabled-mode return is keyed only on the site setting: switching it back on restores the audited
		default-deny refusal for the same caller (the enabled-mode contract is unchanged)."""
		plain = self.residue.user("toggle-plain", ["Desk User"], keys=False)
		headers = self.bearer(plain)
		self.disable_mcp()
		response, corr = self.mcp(headers, rpc("tools/list"))
		self.assertEqual(response.status, 404, response.body)
		self.no_rows(corr)
		frappe.db.set_single_value("System Settings", "enable_mcp", 1)
		frappe.db.commit()
		response, corr = self.mcp(headers, rpc("tools/list"))
		self.assertEqual(response.status, 403, response.body)
		self.refusal_row(corr, actor=plain.user, reason=NATIVE_MCP_REFUSED, result_code="policy_refused")

	def test_a_request_never_reads_a_stale_system_settings_copy(self) -> None:
		"""``set_single_value`` clears only Redis. This process's copy of System Settings is dropped by
		the invalidator thread a moment later, so a request sent at once could still see the old
		``enable_mcp``. Here that thread is held back for the whole block: the copy stays stale, the old
		way of switching on still answers 404 (the control that proves the fault), and
		``set_enable_mcp`` answers 403 at once."""
		plain = self.residue.user("stale-plain", ["Desk User"], keys=False)
		headers = self.bearer(plain)
		cc = frappe.client_cache
		self.assertIsNotNone(cc)
		self.assertTrue(cc.healthy)  # a switched-off copy would make the test prove nothing
		self.assertTrue(cc.invalidator_thread.is_alive())
		real_pop = cc._pop

		def held_back(key: bytes) -> None:
			if threading.current_thread() is not cc.invalidator_thread:
				real_pop(key)

		with patch.object(cc, "_pop", new=held_back):
			set_enable_mcp(0)
			response, corr = self.mcp(headers, rpc("tools/list"))  # also fills the copy with "off"
			self.assertEqual(response.status, 404, response.body)
			self.no_rows(corr)
			frappe.db.set_single_value("System Settings", "enable_mcp", 1)  # old way: copy not cleared
			frappe.db.commit()
			response, corr = self.mcp(headers, rpc("tools/list"))
			self.assertEqual(response.status, 404, response.body)  # control: the copy is still stale
			self.no_rows(corr)
			set_enable_mcp(1)
			response, corr = self.mcp(headers, rpc("tools/list"))
			self.assertEqual(response.status, 403, response.body)
			self.refusal_row(corr, actor=plain.user, reason=NATIVE_MCP_REFUSED, result_code="policy_refused")
		set_enable_mcp(1)  # the copy may be stale again once the patch is gone: clear it for the next test

	def test_native_mcp_is_refused_for_every_caller_without_a_nod_role(self) -> None:
		"""I3, default deny (docs/12 §2.5): Desk users with any ordinary role, Agent, Sales User and System Manager,
		get no native MCP. Every tools/list is a JSON-RPC 403 and every tools/call an HTTP 200 ``isError`` envelope;
		each refusal leaves exactly one ``mcp_tool_refused`` row for that caller."""
		for label, roles in (
			("desk", ["Desk User"]),
			("agent", ["Agent"]),
			("sales", ["Sales User"]),
			("sysmgr", ["System Manager"]),
		):
			caller = self.residue.user(f"native-{label}", roles)
			response, corr = self.mcp(caller.auth, rpc("tools/list"))
			self.assertEqual(response.status, 403, (label, response.body))
			self.refusal_row(corr, actor=caller.user, reason=NATIVE_MCP_REFUSED, result_code="policy_refused")
			for name in MCP_TOOLS:
				response, corr = self.mcp(caller.auth, rpc("tools/call", {"name": name, "arguments": {}}))
				assert_native_mcp_refused(self, response, corr, caller.user)

	def test_every_native_tool_name_is_gated_for_nod_and_refused_for_others(self) -> None:
		"""I3: each tool name of Frappe's registry is checked against both gates. A caller without a Nod role is
		refused by name-independent default deny. A Nod principal may call only ``call_method``: every other name
		is refused by the allowlist (``tool_not_allowed``). The list is compared with the live registry, so an
		upstream tool that is missing from ``MCP_TOOLS`` fails this test instead of slipping through."""
		self.assertEqual(sorted(t.name for t in registry()), sorted(MCP_TOOLS))
		plain = self.residue.user("native-enum", ["Desk User"])
		nod = self.manager("native-enum-nod")
		nod_headers = self.bearer(nod)
		for name in MCP_TOOLS:
			response, corr = self.mcp(plain.auth, rpc("tools/call", {"name": name, "arguments": {}}))
			assert_native_mcp_refused(self, response, corr, plain.user)
			response, corr = self.mcp(nod_headers, rpc("tools/call", {"name": name, "arguments": {}}))
			envelope = self.envelope(response)
			if name == "call_method":
				self.assertNotEqual(envelope["reason"], "tool_not_allowed", envelope)
			else:
				self.assertEqual(envelope["reason"], "tool_not_allowed", (name, envelope))
				self.refusal_row(corr, actor=nod.user, reason="tool_not_allowed")

	def test_tools_list_description_omits_execute_action_while_execute_is_disabled(self) -> None:
		manager = self.manager("list-exec-off")
		response, _ = self.mcp(self.bearer(manager), rpc("tools/list"))
		tool = response.body["result"]["tools"][0]
		self.assertNotIn(EXECUTE_ACTION, tool["description"])
		self.assertNotIn("execute_action", tool["description"])
		self.assertNotIn(EXECUTE_ACTION, tool["inputSchema"]["properties"]["method"]["enum"])

	def test_tools_list_description_lists_execute_action_only_when_the_site_flag_is_set(self) -> None:
		manager = self.manager("list-exec-on")
		self.configure_site_flag(nod_mcp.EXECUTE_FLAG, 1)
		response, _ = self.mcp(self.bearer(manager), rpc("tools/list"))
		tool = response.body["result"]["tools"][0]
		self.assertIn(EXECUTE_ACTION, tool["description"])
		self.assertIn(EXECUTE_ACTION, tool["inputSchema"]["properties"]["method"]["enum"])
		self.assertNotIn(APPROVE_ACTION, tool["description"])

	def test_tools_list_under_the_latest_version_keeps_the_envelope(self) -> None:
		manager = self.manager("list-latest")
		body, headers = as_latest(rpc("tools/list"))
		response, corr = self.mcp({**self.bearer(manager), **headers}, body)
		self.assertEqual(response.status, 200, response.body)
		result = response.body["result"]
		self.assertEqual(result["resultType"], "complete")
		self.assertEqual(result["ttlMs"], 3600000)
		self.assertEqual([t["name"] for t in result["tools"]], ["call_method"])
		self.no_rows(corr)

	def test_tools_list_shaping_fails_closed_on_an_unexpected_body(self) -> None:
		from werkzeug.wrappers import Response

		response = Response("data: not-json", status=200, mimetype="text/event-stream")
		setattr(frappe.local, nod_mcp.TOOLS_LIST_FLAG, frozenset({SUPERVISOR}))
		try:
			nod_mcp.shape_tools_list(response)
		finally:
			delattr(frappe.local, nod_mcp.TOOLS_LIST_FLAG)
		self.assertEqual(response.status_code, 500)
		self.assertEqual(response.mimetype, "application/json")
		body = json.loads(response.get_data(as_text=True))
		self.assertEqual(body["error"]["code"], protocol.INTERNAL_ERROR)
		self.assertNotIn("result", body)

	def test_tools_list_shaping_fails_closed_when_the_logger_also_fails(self) -> None:
		"""The native list must never survive a shaping failure, even when the diagnostic logger raises too."""
		from werkzeug.wrappers import Response

		native = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "list_documents"}]}})
		response = Response(native, status=200, mimetype="application/json")
		setattr(frappe.local, nod_mcp.TOOLS_LIST_FLAG, frozenset({SUPERVISOR}))
		try:
			with (
				patch.object(nod_mcp, "call_method_definition", side_effect=RuntimeError("shape")),
				patch.object(frappe, "logger", side_effect=OSError("log dir")),
			):
				nod_mcp.shape_tools_list(response)
		finally:
			delattr(frappe.local, nod_mcp.TOOLS_LIST_FLAG)
		self.assertEqual(response.status_code, 500)
		body = json.loads(response.get_data(as_text=True))
		self.assertEqual(body["error"]["code"], protocol.INTERNAL_ERROR)
		self.assertNotIn("list_documents", response.get_data(as_text=True))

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

	def test_server_discover_under_the_latest_version(self) -> None:
		"""NB-2: ``server/discover`` answers under the LATEST protocol version, sent in the exact request shape of Frappe's
		``test_modern_discovery`` (``_meta`` and the version and method headers). A gate refusal is not expected: no row."""
		principal = self.manager("discover")
		body, headers = as_latest(rpc("server/discover"))
		response, corr = self.mcp({**self.bearer(principal), **headers}, body)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.body["id"], 1)
		self.assertEqual(response.body["result"]["resultType"], "complete")
		self.assertIn("supportedVersions", response.body["result"])
		self.no_rows(corr)

	def test_trailing_slash_path_is_the_same_route(self) -> None:
		"""NB-2: ``/api/v2/mcp/`` (trailing slash) reaches the same gate and transport as ``/api/v2/mcp``."""
		principal = self.manager("slash")
		response, corr = self.mcp(self.bearer(principal), rpc("ping"), path=f"{MCP}/")
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.body["result"], {})
		self.no_rows(corr)

	def test_json_rpc_batch_is_refused_as_invalid_body(self) -> None:
		"""NB-2: a JSON-RPC batch (an array body) is refused before dispatch: 400 ``invalid_body``."""
		principal = self.manager("batch")
		raw = json.dumps([rpc("ping"), rpc("tools/list", req_id=2)])
		response, corr = self.mcp(self.bearer(principal), None, raw=raw)
		self.assertEqual(response.status, 400, response.body)
		self.refusal_row(corr, actor=principal.user, reason="invalid_body")

	def test_body_session_id_with_a_junk_bearer_is_refused(self) -> None:
		"""O-M1: a ``sid`` in the JSON body (Frappe pops it and resumes that Desk session) with a junk bearer is refused as
		``credential_not_oauth``: the bearer must be the session user's live OAuth grant. The same body with a valid
		bearer of that user is refused as ``cookie_and_bearer``."""
		desk_principal, desk = self.desk("omone", [SUPERVISOR])
		body = {
			**rpc("ping"),
			"sid": desk["Cookie"].split("=", 1)[1],
			"csrf_token": desk["X-Frappe-CSRF-Token"],
		}
		junk = {"Authorization": f"Bearer {unique('junk')}"}
		response, corr = self.mcp(junk, body)
		self.assertEqual(response.status, 403, response.body)
		self.refusal_row(corr, actor=desk_principal.user, reason="credential_not_oauth")
		response, corr = self.mcp(self.bearer(desk_principal), body)
		self.assertEqual(response.status, 403, response.body)
		self.refusal_row(corr, actor=desk_principal.user, reason="cookie_and_bearer")

	def test_revocation_keeps_the_token_revoked_and_invalidates_the_codes(self) -> None:
		"""O-L4: revocation sets the bearer row to ``Revoked`` (the row remains) and the user's valid authorization code
		to ``Invalid``; the revoked token then authenticates nothing."""
		principal = self.manager("o-l4")
		headers = self.bearer(principal)
		token = headers["Authorization"].split(" ", 1)[1]
		client = self.tokens[-1][1]
		code = unique("code")
		frappe.get_doc(
			{
				"doctype": "OAuth Authorization Code",
				"client": client,
				"user": principal.user,
				"authorization_code": code,
				"expiration_time": add_to_date(now_datetime(), minutes=5),
				"validity": "Valid",
				"scopes": "all openid",
				"redirect_uri_bound_to_authorization_code": "http://localhost/callback",
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.addCleanup(self._drop_code, code)
		staff_sessions.revoke_user_sessions(principal.user, reason="test_o_l4")
		frappe.db.rollback()
		bearer = frappe.db.get_value("OAuth Bearer Token", token, ["status"], as_dict=True)
		self.assertIsNotNone(bearer)  # the row remains
		self.assertEqual(bearer.status, "Revoked")
		validity = frappe.db.get_value("OAuth Authorization Code", {"authorization_code": code}, "validity")
		self.assertEqual(validity, "Invalid")
		response, _ = self.mcp(headers, rpc("ping"))
		self.assertEqual(response.status, 401, response.body)

	@staticmethod
	def _drop_code(code: str) -> None:
		frappe.db.rollback()
		frappe.db.delete("OAuth Authorization Code", {"authorization_code": code})
		frappe.db.commit()

	def test_oauth_token_is_revoked_by_revoke_user_sessions(self) -> None:
		principal = self.manager("revoke")
		headers = self.bearer(principal)
		response, _ = self.mcp(headers, rpc("ping"))
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.body["result"], {})  # the native ping result (MCP: an empty result object)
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

	def test_malformed_args_on_a_covered_call_are_still_audited(self) -> None:
		"""O-N2: a covered ``tools/call`` whose ``args`` is not an object is still audited. A caller without a Nod role
		is refused first by the default-deny gate (I3, one ``mcp_tool_refused`` row); a Nod principal reaches the
		allowlist's own ``invalid_arguments`` refusal, which names the target."""
		plain = self.residue.user("o-n2", [], keys=False)
		body = rpc(
			"tools/call", {"name": "call_method", "arguments": {"method": TICKET_DETAIL, "args": "bad"}}
		)
		response, corr = self.mcp(self.bearer(plain), body)
		assert_native_mcp_refused(self, response, corr, plain.user)
		nod = self.manager("o-n2-nod")
		response, corr = self.mcp(self.bearer(nod), body)
		self.envelope(response)
		row = self.refusal_row(
			corr, actor=nod.user, reason="invalid_arguments", result_code="invalid_request"
		)
		self.assertIn(TICKET_DETAIL, row.details)  # the refused target is recorded by name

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

	def test_execute_action_over_mcp_needs_the_mcp_flag_and_the_site_policy(self) -> None:
		"""I2b / D2: over MCP both flags are needed. The MCP flag alone is refused by the policy (execute_disabled)."""
		supervisor = self.manager("exec-mcp-only")
		self.configure_site_flag(nod_mcp.EXECUTE_FLAG, 1)
		self.configure_site_flag("ai_call_center_allow_execute", 0)
		response, _corr = self.mcp(
			self.bearer(supervisor),
			call_method(EXECUTE_ACTION, {"proposal_id": unique("nope"), "approval_id": "apv_x"}, key=unique("key")),
		)
		self.assertEqual(self.tool_text(response), "execute_disabled")  # raised by the covered method, not the gate
		self.assertEqual(self.proposals_of(supervisor.user), 0)

	def test_execute_action_over_mcp_passes_the_gate_when_both_flags_are_set(self) -> None:
		supervisor = self.manager("exec-on")
		self.configure_site_flag(nod_mcp.EXECUTE_FLAG, 1)
		self.configure_site_flag("ai_call_center_allow_execute", 1)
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


class TestIdempotencyAndProposals(NodMcpCase):
	def request_body(
		self,
		ticket: str,
		*,
		key: str | None,
		reason: str = "Synthetic workload balancing",
		assignee: str | None = None,
	) -> dict:
		assignee = assignee or self.agent(unique("assignee"))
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
		assignee = self.agent(unique("assignee"))
		body = self.request_body(ticket, key=key, assignee=assignee)
		proposal = self.proposal_id(self.mcp(headers, body)[0])
		replay, _ = self.mcp(headers, body)  # the identical body (same assignee): a replay
		self.assertEqual(self.proposal_id(replay), proposal)
		self.assertEqual(self.proposals_of(principal.user), 1)  # the replay wrote nothing
		# The conflict changes only the reason; everything else is the same body.
		conflict, corr = self.mcp(
			headers,
			self.request_body(
				ticket, key=key, reason="A different reason for the same key", assignee=assignee
			),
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

	def test_cap_count_is_read_under_the_requester_lock(self) -> None:
		"""S2: the requester's User row is locked (``FOR UPDATE``) before the open-proposal count, and the count is a
		locking current read (``LOCK IN SHARE MODE``). A two-thread race is not run (the WSGI worker and the test share
		no transaction here); the lock statement and the current-read count are asserted in process instead."""
		user = self.residue.user("s2lock", [SUPERVISOR], keys=False).user
		issued: list[str] = []
		real_sql = frappe.db.sql

		def spy(query: Any, *args: Any, **kwargs: Any) -> Any:
			issued.append(" ".join(str(query).split()))
			return real_sql(query, *args, **kwargs)

		with patch.object(frappe.db, "sql", side_effect=spy):
			management._lock_requester(user)
			self.assertEqual(management._open_proposal_count(user), 0)
		self.assertEqual(len(issued), 2, issued)
		self.assertIn("FROM `tabUser` WHERE name = %s FOR UPDATE", issued[0])
		self.assertIn("COUNT(*)", issued[1])
		self.assertIn("LOCK IN SHARE MODE", issued[1])

	def test_lock_contention_is_the_in_progress_refusal(self) -> None:
		"""S2: a lock wait or deadlock on the requester lock maps to the existing in-progress error (409)."""
		user = self.residue.user("s2busy", [SUPERVISOR], keys=False).user
		with patch.object(frappe.db, "sql", side_effect=frappe.QueryDeadlockError("deadlock")):
			with self.assertRaises(InProgress) as raised:
				management._lock_requester(user)
		self.assertEqual(raised.exception.reason, "proposal_busy")

	def test_execute_action_requires_the_key_too(self) -> None:
		principal = self.manager("execkey")
		response, corr = self.mcp(
			self.bearer(principal), call_method(EXECUTE_ACTION, {"proposal_id": "x", "approval_id": "apv_x"})
		)
		self.assertEqual(self.envelope(response)["reason"], "idempotency_key_required")
		self.refusal_row(corr, actor=principal.user, reason="idempotency_key_required")


class TestReports(NodMcpCase):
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
		"""NB-1/O-N4: an authorized report run is a success (200, no isError) and writes no refusal row. X-08: its one
		success row is the read's (row count only for an aggregate MIS report)."""
		manager = self.residue.user("kpi-mgr", [MANAGER], keys=False)
		response, corr = self.report(manager, "AI Operations KPIs", {"from_date": "2026-12-01"})
		self.assertEqual(response.status, 200, response.body)
		self.assertFalse(response.body["result"].get("isError"), response.body)
		rows = self.residue.audit_by_correlation(corr)
		self.assertEqual(len(rows), 1, rows)
		self.assertEqual(rows[0].reason, "nod_read")
		self.no_refusal_row(corr)

	def test_supervisor_reads_the_team_queue_for_its_own_team(self) -> None:
		"""O-N4: the own-team AI Team Queue is an authorized success for the supervisor (the control for E2E-17)."""
		# X-07: no HD Agent record for the supervisor (the A-10 provisioning). Helpdesk's permission_query treats
		# a user without an active HD Agent record as a customer; the queue reads without that hook, so the
		# own-team ticket is still listed (the fixture that gave the supervisor an HD Agent hid the gap).
		supervisor = self.manager("queue-sup")
		ticket = self.ticket()
		response, corr = self.report(supervisor, "AI Team Queue", {"status_category": "Open"})
		self.assertEqual(response.status, 200, response.body)
		self.assertFalse(response.body["result"].get("isError"), response.body)
		self.assertIn(ticket, json.dumps(response.body))  # the supervisor's own-team ticket is in the queue
		# X-08: one success row names the ticket the queue returned (the id, never its subject).
		rows = self.residue.audit_by_correlation(corr)
		self.assertEqual(len(rows), 1, rows)
		self.assertEqual(rows[0].outcome, "success")
		self.assertEqual(json.loads(rows[0].details)["ticket_ids"], [ticket])
		self.no_refusal_row(corr)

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
			row = self.refusal_row(corr, actor=supervisor.user, reason=reason)
			if reason.startswith("report_filter_"):
				# NB-3: a filter refusal names the (allowlisted) report, never the filter value.
				self.assertIn('"report": "AI Team Queue"', row.details, reason)
				self.assertNotIn("Customer Ledger", row.details, reason)

	def test_native_exception_text_never_reaches_the_client(self) -> None:
		"""S5/O-L1: an exception raised inside an authorized report run is audited as ``native_refused``, and the client
		gets the compact ACC envelope, never the raw exception text (HTTP 200 and the JSON-RPC framing are kept)."""
		from frappe.desk import query_report

		manager = self.residue.user("s5-mgr", [MANAGER], keys=False)
		# The injected RuntimeError has no http_status_code, so frappe.app.handle_exception treats it as a 500 and
		# queues an Error Log snapshot (log_error_snapshot, deferred insert) although the MCP client gets HTTP 200.
		# Remove exactly those snapshots, never by predicate or flush (same method as test_sec02f_profile).
		diagnostics = RaceErrorLogs()
		self.addCleanup(diagnostics.drop)
		for latest in (True, False):
			with self.subTest(latest=latest):
				body: dict[str, Any] = call_method(
					QUERY_REPORT,
					{"report_name": "AI Operations KPIs", "filters": {"from_date": "2026-12-01"}},
				)
				headers = self.bearer(manager)
				if latest:
					body, extra = as_latest(body)
					headers = {**headers, **extra}
				# Patch a helper *inside* the whitelisted run() (Hydrogen r3): replacing run itself would fail Frappe's
				# is_whitelisted identity check before the body runs, so the test would pass on a PermissionError instead.
				with (
					diagnostics.capture(),
					patch.object(
						query_report, "get_report_doc", side_effect=RuntimeError("secret_db_detail")
					) as get_report_doc,
				):
					response, corr = self.mcp(headers, body, on_worker=diagnostics.adopt)
				get_report_doc.assert_called_once()  # the patched helper really ran (the refusal is the native one)
				self.assertEqual(response.status, 200, response.body)
				self.assertNotIn("secret_db_detail", json.dumps(response.body))
				result = response.body["result"]
				self.assertTrue(result["isError"], response.body)
				self.assertEqual(response.body["jsonrpc"], "2.0")
				self.assertEqual(response.body["id"], 1)  # the request id is kept
				if latest:
					# The latest revision keeps what Frappe adds to a result: resultType and the server metadata.
					self.assertEqual(result["resultType"], "complete", response.body)
					self.assertIn(protocol.META_SERVER, result["_meta"], response.body)
				else:
					self.assertNotIn("resultType", result, response.body)
				self.assertEqual(set(result) - {"resultType", "_meta"}, {"content", "isError"}, response.body)
				envelope = json.loads(result["content"][0]["text"])
				self.assertEqual(envelope["reason"], "native_refused")
				self.refusal_row(corr, actor=manager.user, reason="native_refused", result_code="forbidden")
		# One snapshot per run (latest, legacy), each removed from the Redis queue by its exact JSON.
		self.assertEqual(diagnostics.drop(), (2, 0))

	def test_open_proposal_count_lock_contention_is_the_in_progress_refusal(self) -> None:
		"""S2/council 9.0 blocker 3: the locking open-proposal count maps a lock wait or deadlock to ``proposal_busy``
		(409), as the requester lock does; the count statement raises here, the other statements run for real."""
		user = self.residue.user("s2count", [SUPERVISOR], keys=False).user
		real_sql = frappe.db.sql

		def fail_the_count(query: Any, *args: Any, **kwargs: Any) -> Any:
			if "LOCK IN SHARE MODE" in str(query):
				raise frappe.QueryTimeoutError("lock wait timeout exceeded")
			return real_sql(query, *args, **kwargs)

		with patch.object(frappe.db, "sql", side_effect=fail_the_count):
			with self.assertRaises(InProgress) as raised:
				management._open_proposal_count(user)
		self.assertEqual(raised.exception.reason, "proposal_busy")

	def test_session_bound_method_is_refused_before_authorization(self) -> None:
		"""Opus N2: a session-bound target spec is refused ``session_bound_not_allowed`` (before authorization) with an audit
		row. The spec is patched to a session binding, since no allowlisted target carries one."""
		principal = self.manager("sessbound")
		fn = frappe.get_attr(TICKET_DETAIL)
		bound = dataclasses.replace(boundary.REGISTRY[fn], session="required")
		with patch.dict(boundary.REGISTRY, {fn: bound}):
			response, corr = self.mcp(self.bearer(principal), call_method(TICKET_DETAIL, {"ticket_id": "x"}))
		self.assertEqual(self.envelope(response)["reason"], "session_bound_not_allowed")
		self.refusal_row(corr, actor=principal.user, reason="session_bound_not_allowed")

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
		"""The allowlist is coupled to Frappe 16.65.0 (council residual): these fail loudly on an upgrade."""
		self.assertEqual(frappe.__version__, "16.65.0")
		self.assertEqual(
			[tool.name for tool in registry()],
			[
				"search_doctypes",
				"get_doctype_schema",
				"search_methods",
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

	def test_prepared_report_is_off_for_the_mis_reports(self) -> None:
		"""O-L5: the three allowlisted reports run synchronously. Turning prepared reports on is a trusted admin action
		and must change this pin on purpose (docs/12 §2.5)."""
		for name in nod_mcp.REPORT_FILTERS:
			self.assertEqual(frappe.db.get_value("Report", name, "prepared_report"), 0, name)

	def test_non_report_targets_are_not_session_bound(self) -> None:
		"""O-N1: the gate refuses a session-bound method before authorization; the allowlisted AI methods are not
		session-bound, so the refusal never applies to them."""
		for target in (TICKET_DETAIL, REQUEST_ACTION, EXECUTE_ACTION):
			spec = boundary.REGISTRY.get(frappe.get_attr(target))
			self.assertIsNotNone(spec, target)
			self.assertIsNone(spec.session, target)
