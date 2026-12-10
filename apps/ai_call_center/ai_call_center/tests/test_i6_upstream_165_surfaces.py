"""I6: request surfaces that Frappe v16.65.0 adds, classified against the Nod MCP gate and the AI boundary.

Frappe v16.64.0 serves MCP ``resources/*`` and ``skills/*`` to every Desk user (``frappe/mcp/server.py``), and
v16.56.0 through v16.65.0 add the ``QUERY`` HTTP verb to ``/api/resource``, ``/api/v2/document`` and
``/api/v2/doctype/<dt>/count`` (``frappe/api/v1.py``, ``frappe/api/v2.py``). The pinned site is Frappe 16.65.0. On the
previous pin, 16.56.0, the MCP methods below answer ``Unknown MCP method`` and ``QUERY`` is not routed. These tests run
the same requests against the current gate, so they hold whichever Frappe is installed:

* a Nod record role holder: every MCP method other than the protocol set and ``tools/call`` is refused before dispatch
  (``nod_mcp._gate``, default deny), and ``QUERY`` on ``/api/v2/mcp`` is refused by the gate's POST-only rule;
* an AI service role holder: every request that is not one of the app's own methods is refused by
  ``boundary.decline_non_app_request``, including ``QUERY`` on the native resource and document routes and the MCP
  transport (no AI principal reaches a native read through the new verb or the new methods).

Frappe-site tests: they need a bench (CI or the OMEN staging stack). Not run in the I6 worktree.
"""

from __future__ import annotations

import frappe

from ai_call_center.boundary import AI_AUTOMATION, AI_RECEPTIONIST
from ai_call_center.tests.support import http
from ai_call_center.tests.test_nod_mcp_allowlist import ACCEPT, MCP, NOD_ROLES, NodMcpCase, rpc

# Methods Frappe 16.64+ serves natively that the Nod gate does not allow (ALLOWED_PROTOCOL_METHODS is
# initialize, ping, server/discover, tools/list; tools/call is the only other method a Nod principal may send).
NEW_MCP_METHODS = {
	"resources/list": {},
	"resources/read": {"uri": "skill://crm/SKILL.md"},
	"resources/directory/read": {"uri": "skill://crm/"},
	"skills/list": {},
	"skills/get": {"uri": "skill://crm/SKILL.md"},
	"prompts/list": {},
	"prompts/get": {"name": "any"},
	"completion/complete": {
		"ref": {"type": "ref/prompt", "name": "any"},
		"argument": {"name": "a", "value": ""},
	},
	"logging/setLevel": {"level": "debug"},
	"sampling/createMessage": {"messages": [], "maxTokens": 1},
}
QUERY = "QUERY"
NATIVE_QUERY_PATHS = (
	"/api/resource/ToDo",
	"/api/v2/document/HD Ticket",
	"/api/v2/doctype/HD Ticket/count",
	"/api/v2/document/AI Action Log",
	MCP,
)


class Upstream165MethodsForNodRoles(NodMcpCase):
	def test_every_new_mcp_method_is_refused_for_each_nod_role(self) -> None:
		# Enumerates every method in NEW_MCP_METHODS for each Nod role; the gate refuses before dispatch.
		for role in NOD_ROLES:
			principal = self.residue.user(f"i6-nod-{role.split()[-1]}", [role], keys=False)
			headers = self.bearer(principal)
			for method, params in NEW_MCP_METHODS.items():
				with self.subTest(role=role, method=method):
					response, corr = self.mcp(headers, rpc(method, params))
					self.assertEqual(response.status, 403, (method, response.body))
					self.assertEqual(response.body["error"]["message"], "method_not_allowed", response.body)
					self.assertNotIn("result", response.body)
					self.refusal_row(corr, actor=principal.user, reason="method_not_allowed")

	def test_resource_and_skill_methods_are_refused_with_mcp_headers_too(self) -> None:
		# ``Mcp-Method``/``Mcp-Name`` headers are a transport check Frappe runs after the gate; they grant nothing.
		principal = self.residue.user("i6-nod-headers", [NOD_ROLES[0]], keys=False)
		headers = {
			**self.bearer(principal),
			"Mcp-Method": "resources/read",
			"Mcp-Name": "skill://crm/SKILL.md",
		}
		response, corr = self.mcp(headers, rpc("resources/read", {"uri": "skill://crm/SKILL.md"}))
		self.assertEqual(response.status, 403, response.body)
		self.refusal_row(corr, actor=principal.user, reason="method_not_allowed")


class Upstream165QueryVerb(NodMcpCase):
	def test_query_verb_on_the_mcp_endpoint_is_refused_for_a_nod_role(self) -> None:
		principal = self.residue.user("i6-nod-query", [NOD_ROLES[0]], keys=False)
		corr = self.residue.correlation("i6query")
		response = http(
			QUERY,
			MCP,
			headers={**self.bearer(principal), **corr, **ACCEPT},
			json_body=rpc("tools/call", {"name": "call_method", "arguments": {"method": "x"}}),
		)
		# The gate's POST-only rule (nod_mcp._gate: method_not_allowed, 405) runs before any dispatch.
		self.assertEqual(response.status, 405, response.body)
		self.refusal_row(corr["X-Correlation-ID"], actor=principal.user, reason="method_not_allowed")

	def test_query_verb_is_refused_for_ai_service_roles_on_native_routes(self) -> None:
		# decline_non_app_request: an AI service role may act only through the app's own methods, so every native
		# read through QUERY (resource, document, count, MCP) is a 403 before dispatch.
		for role in (AI_RECEPTIONIST, AI_AUTOMATION):
			principal = self.residue.user(f"i6-ai-{role.split()[-1]}", [role], keys=False)
			headers = self.bearer(principal)
			for path in NATIVE_QUERY_PATHS:
				with self.subTest(role=role, path=path):
					body = rpc("tools/list") if path == MCP else None
					response = http(QUERY, path, headers={**headers, **ACCEPT}, json_body=body)
					self.assertEqual(response.status, 403, (path, response.body))

	def test_query_verb_on_an_app_method_is_not_an_allowed_verb(self) -> None:
		# ai_method methods declare GET (or POST); QUERY is not in spec.http_methods, so enforce() answers 405.
		principal = self.residue.user("i6-ai-query-method", [AI_RECEPTIONIST], keys=False)
		response = http(
			QUERY,
			"/api/method/ai_call_center.api.ping",
			headers={**self.bearer(principal), **ACCEPT},
		)
		# 405 and the boundary's own code prove that enforce()'s verb check refused it, not the AI-role decline (403).
		self.assertEqual(response.status, 405, response.body)
		self.assertEqual((response.message or {}).get("code"), "method_not_allowed", response.body)

	def test_new_mcp_methods_and_document_method_routes_are_refused_for_ai_service_roles(self) -> None:
		# POST on the MCP transport with each new method, plus the 16.65 discovery, document-method and RPC routes:
		# none is an app method, so decline_non_app_request answers 403 before dispatch.
		document_routes = (
			("GET", "/api/v2/discovery"),
			("GET", "/api/v2/discovery/method"),
			("GET", "/api/v2/discovery/doctype/ToDo"),
			("GET", "/api/v2/document/ToDo/NO-SUCH-TODO/method/get_title/"),
			("POST", "/api/v2/document/ToDo/NO-SUCH-TODO/method/get_title/"),
			("POST", "/api/v2/method/ToDo/get_title"),
			("POST", "/api/v2/method/run_doc_method"),
		)
		for role in (AI_RECEPTIONIST, AI_AUTOMATION):
			principal = self.residue.user(f"i6-ai-post-{role.split()[-1]}", [role], keys=False)
			headers = {**self.bearer(principal), **ACCEPT}
			for method, params in NEW_MCP_METHODS.items():
				with self.subTest(role=role, mcp=method):
					response = http("POST", MCP, headers=headers, json_body=rpc(method, params))
					self.assertEqual(response.status, 403, (method, response.body))
			for verb, path in document_routes:
				with self.subTest(role=role, verb=verb, path=path):
					response = http(verb, path, headers=headers, json_body={} if verb == "POST" else None)
					self.assertEqual(response.status, 403, (path, response.body))


class Upstream165AccessRoleUnchanged(NodMcpCase):
	def test_additional_mcp_roles_is_empty_on_the_test_site(self) -> None:
		# Frappe v16.62.0 (frappe/mcp/access.py ``additional_roles``) lets extra roles reach MCP. The Nod gate and the AI
		# boundary assume only System User holders reach it, so a non-empty System Settings table must fail here.
		rows = frappe.get_system_settings("additional_mcp_roles") or ()
		self.assertEqual(list(rows), [], "keep additional_mcp_roles empty (I6, Frappe v16.62.0)")
