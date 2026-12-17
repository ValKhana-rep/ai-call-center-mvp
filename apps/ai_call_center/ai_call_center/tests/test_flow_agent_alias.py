"""Flow reassignment through opaque agent aliases (option B, Council 2026-12-17).

The Flow route sees a staff member only as ``agent-`` plus ten consonants, an HMAC of the pepper over the requester and
the user. ``ticket_detail`` lists aliases (``assigned_to``, ``assignable``); ``request_action`` resolves one alias inside
its keyed operation to the one team member it names, and the unchanged checks then decide. Nod and REST keep user ids.
Frappe site tests: they run in GitHub CI, not on the PC.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import frappe

from ai_call_center import boundary, call_redaction, flow_transport, flow_turn, management, nod_access
from ai_call_center.boundary import NotFound, PolicyRefused
from ai_call_center.tests.support import http, unique
from ai_call_center.tests.test_flow_guard import FLOW_PATH, request_at
from ai_call_center.tests.test_nod02c_management import ManagementTestCase

PROPOSAL = "AI Management Proposal"
TICKET = "HD Ticket"
SUPERVISOR = nod_access.SUPERVISOR_ROLE
REQUEST = "ai_call_center.api.management.request_action"
TICKET_DETAIL = "ai_call_center.api.management_read.ticket_detail"
DETAIL_HTTP = "/api/method/ai_call_center.api.management_read.ticket_detail"
UNKNOWN_ALIAS = "agent-bcdfghjkmn"


class FlowAliasCase(ManagementTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.last_flow_request: boundary.AIRequest | None = None

	# --- helpers -----------------------------------------------------------------------------------

	def flow_call(self, path: str, principal_user: str, inner: dict[str, Any], key: str | None = None) -> Any:
		"""Run one Flow-route method in process, as the gate would have authorized it (T5/T6/T7)."""
		fn = frappe.get_attr(path)
		spec = boundary.REGISTRY[fn]
		req = boundary.AIRequest(
			method=spec.name,
			route="flow",
			canonical=True,
			correlation_id=unique("corr"),
			principal=principal_user,
			role=SUPERVISOR,
			spec=spec,
			authorized=True,
			idempotency_key=key,
			extra={"tool": "call_api", "target": spec.name, "args_fp": boundary.flow_args_fp(inner)},
		)
		frappe.local.ai_request = req
		self.last_flow_request = req
		frappe.set_user(principal_user)
		try:
			with request_at(FLOW_PATH, {}, {}), patch.object(boundary, "_commit_inside_boundary"):
				return fn(**inner, **({"idempotency_key": key} if key else {}))["data"]
		finally:
			frappe.local.ai_request = None
			frappe.set_user("Administrator")

	def _request_inner(self, ticket: str, assignee: Any) -> dict[str, Any]:
		return {
			"action": "reassign_ticket",
			"target_id": ticket,
			"args": {"assignee": assignee},
			"reason": "Synthetic workload balancing",
			"expected_version": self.version(ticket),
		}

	def _clear(self, ticket: str) -> None:
		"""Cancel the open assignments the team's Assignment Rule made at insert, so each test starts unassigned."""
		frappe.db.rollback()
		frappe.set_user("Administrator")
		names = frappe.get_all(
			"ToDo",
			filters={"reference_type": TICKET, "reference_name": ticket, "status": "Open"},
			pluck="name",
		)
		for name in names:
			todo = frappe.get_doc("ToDo", name)
			todo.status = "Cancelled"
			todo.save(ignore_permissions=True)
		frappe.db.commit()

	def _assigned(self, ticket: str) -> list[str]:
		frappe.db.rollback()
		return json.loads(frappe.db.get_value(TICKET, ticket, "_assign") or "[]")

	def _deactivate(self, user: str) -> None:
		frappe.db.set_value("HD Agent", user, "is_active", 0)
		frappe.db.commit()

	# --- D1: the alias ------------------------------------------------------------------------------

	def test_alias_is_stable_opaque_and_letters_only(self) -> None:
		requester = self.manager("req")
		agent = self.agent("b")
		alias = management.agent_alias(requester.user, agent)
		self.assertEqual(alias, management.agent_alias(requester.user, agent))
		self.assertTrue(flow_transport.is_agent_alias(alias))
		self.assertFalse(any(c.isdigit() or c == "@" for c in alias))
		self.assertNotIn(agent, alias)
		self.assertEqual(call_redaction.redact_contact_strict(alias)[1], 0)
		# Typed-text check on the alias alone: a ticket name would carry digits of its own.
		self.assertIsNone(flow_turn.contact_refusal([f"reassign to {alias}"]))

	def test_alias_depends_on_requester_and_pepper(self) -> None:
		requester = self.manager("req")
		other = self.manager("other")
		agent = self.agent("b")
		alias = management.agent_alias(requester.user, agent)
		self.assertNotEqual(alias, management.agent_alias(other.user, agent))
		with patch.object(management, "_pepper", return_value=b"a-different-pepper-value"):
			self.assertNotEqual(alias, management.agent_alias(requester.user, agent))

	# --- D2: ticket_detail on the Flow route -----------------------------------------------------------

	def test_flow_ticket_detail_shows_aliases_and_no_user_id(self) -> None:
		requester = self.manager("req")
		a = self.agent("a")
		b = self.agent("b")
		ticket = self.ticket()
		self._clear(ticket)
		self.native_assign(ticket, a)
		data = self.flow_call(TICKET_DETAIL, requester.user, {"ticket_id": ticket})
		assigned = self._assigned(ticket)
		self.assertEqual(
			data["assigned_to"], sorted(management.agent_alias(requester.user, u) for u in assigned)
		)
		self.assertIn(management.agent_alias(requester.user, a), data["assigned_to"])
		self.assertIn(management.agent_alias(requester.user, b), data["assignable"])
		self.assertNotIn(management.agent_alias(requester.user, a), data["assignable"])
		self.assertEqual(set(data), flow_transport.FLOW_RESULT_FIELDS[TICKET_DETAIL])
		dumped = json.dumps(data)
		for user in (a, b):
			self.assertNotIn(user, dumped)
		self.assertNotIn("@", dumped)
		envelope = {"status": "ok", "correlation_id": "corr", "data": data}
		content = {"action": "call_api", "title": "ticket", "result": envelope}
		self.assertFalse(flow_transport.method_content_refusal(content, TICKET_DETAIL))

	def test_assignable_lists_only_eligible_team_agents(self) -> None:
		requester = self.manager("req")
		b = self.agent("b")
		c = self.agent("c")
		self._deactivate(c)
		peer = self.manager("peer")  # a peer supervisor, restricted Nod-only principal
		self.hd_agent_record(peer)
		self.agent("e", team=self.team())  # an agent of another team
		ticket = self.ticket()
		self._clear(ticket)
		data = self.flow_call(TICKET_DETAIL, requester.user, {"ticket_id": ticket})
		self.assertEqual(data["assignable"], [management.agent_alias(requester.user, b)])

	def test_nod_route_ticket_detail_is_unchanged(self) -> None:
		requester = self.manager("req")
		a = self.agent("a")
		ticket = self.ticket()
		self._clear(ticket)
		self.native_assign(ticket, a)
		response = http("GET", DETAIL_HTTP, headers=requester.auth, query={"ticket_id": ticket})
		self.assertEqual(response.status, 200, response.body)
		data = response.message["data"]
		self.assertNotIn("assignable", data)
		self.assertEqual(data["assigned_to"], sorted(self._assigned(ticket)))
		self.assertIn(a, data["assigned_to"])

	# --- D3, D4: request_action on the Flow route --------------------------------------------------

	def test_flow_request_action_resolves_alias_and_stores_the_user(self) -> None:
		requester = self.manager("req")
		b = self.agent("b")
		ticket = self.ticket()
		self._clear(ticket)
		alias = management.agent_alias(requester.user, b)
		data = self.flow_call(
			REQUEST, requester.user, self._request_inner(ticket, alias), key=unique("key")
		)
		self.proposals.add(data["proposal_id"])
		self.assertEqual(data["status"], "proposed")
		self.assertIn(alias, data["summary"])
		self.assertNotIn(b, data["summary"])
		row = frappe.get_doc(PROPOSAL, data["proposal_id"])
		self.assertEqual(json.loads(row.args_json), {"assignee": b})
		self.assertEqual(row.action_hash, management._row_action_hash(row))

	def test_flow_request_action_refuses_a_user_id_or_email(self) -> None:
		requester = self.manager("req")
		b = self.agent("b")
		ticket = self.ticket()
		for value in (b, "x@example.test"):
			with self.subTest(value=value):
				with self.assertRaises(PolicyRefused):
					self.flow_call(
						REQUEST, requester.user, self._request_inner(ticket, value), key=unique("key")
					)
				self.assertEqual(self.last_flow_request.error.reason, "assignee_alias_required")
		self.assertEqual(frappe.db.count(PROPOSAL, {"target_name": ticket}), 0)

	def test_flow_unknown_foreign_or_other_requester_alias_is_not_eligible(self) -> None:
		requester = self.manager("req")
		other = self.manager("other")
		b = self.agent("b")
		e = self.agent("e", team=self.team())
		ticket = self.ticket()
		self._clear(ticket)
		aliases = (
			UNKNOWN_ALIAS,
			management.agent_alias(requester.user, e),
			management.agent_alias(other.user, b),
		)
		for alias in aliases:
			with self.subTest(alias=alias):
				with self.assertRaises(PolicyRefused) as ctx:
					self.flow_call(
						REQUEST, requester.user, self._request_inner(ticket, alias), key=unique("key")
					)
				self.assertEqual(ctx.exception.reason, "assignee_not_eligible")
		self.assertEqual(frappe.db.count(PROPOSAL, {"target_name": ticket}), 0)

	def test_flow_alias_of_ineligible_or_assigned_member_uses_the_unchanged_checks(self) -> None:
		requester = self.manager("req")
		c = self.agent("c")
		self._deactivate(c)
		a = self.agent("a")
		ticket = self.ticket()
		self._clear(ticket)
		self.native_assign(ticket, a)
		cases = (
			(management.agent_alias(requester.user, c), "assignee_not_eligible"),
			(management.agent_alias(requester.user, a), "already_assigned"),
			(management.agent_alias(requester.user, requester.user), "assignee_not_eligible"),
		)
		for alias, reason in cases:
			with self.subTest(reason=reason):
				with self.assertRaises(PolicyRefused) as ctx:
					self.flow_call(
						REQUEST, requester.user, self._request_inner(ticket, alias), key=unique("key")
					)
				self.assertEqual(ctx.exception.reason, reason)
		self.assertEqual(frappe.db.count(PROPOSAL, {"target_name": ticket}), 0)

	def test_nod_request_action_takes_user_ids_and_refuses_aliases(self) -> None:
		requester = self.manager("req")
		b = self.agent("b")
		ticket = self.ticket()
		self._clear(ticket)
		corr = self.residue.correlation("alias-nod")
		alias = management.agent_alias(requester.user, b)
		refused = self.request(requester, ticket, args={"assignee": alias}, corr=corr)
		self.assertDenied(refused, 403, "policy_refused", corr, reason="assignee_not_eligible")
		proposed = self.request(requester, ticket, args={"assignee": b})
		self.assertEqual(proposed.status, 200, proposed.body)

	def test_scope_and_version_are_checked_before_alias_resolution(self) -> None:
		requester = self.manager("req")
		b = self.agent("b")
		own = self.ticket()
		foreign = self.ticket(self.team())
		alias = management.agent_alias(requester.user, b)
		spy = MagicMock(wraps=management.resolve_agent_alias)
		with patch.object(management, "resolve_agent_alias", spy):
			with self.assertRaises(NotFound) as ctx:
				self.flow_call(
					REQUEST, requester.user, self._request_inner(foreign, alias), key=unique("key")
				)
			self.assertEqual(ctx.exception.reason, "target_not_found")
			stale = {**self._request_inner(own, alias), "expected_version": "2000-01-01 00:00:00"}
			with self.assertRaises(management.VersionConflict):
				self.flow_call(REQUEST, requester.user, stale, key=unique("key"))
		spy.assert_not_called()

	def test_missing_pepper_fails_closed(self) -> None:
		requester = self.manager("req")
		self.agent("b")
		ticket = self.ticket()
		self._clear(ticket)
		with patch.object(management, "_pepper", side_effect=boundary.InternalError("pepper_unavailable")):
			with self.assertRaises(boundary.InternalError):
				self.flow_call(TICKET_DETAIL, requester.user, {"ticket_id": ticket})
			with self.assertRaises(boundary.InternalError):
				self.flow_call(
					REQUEST, requester.user, self._request_inner(ticket, UNKNOWN_ALIAS), key=unique("key")
				)
		self.assertEqual(frappe.db.count(PROPOSAL, {"target_name": ticket}), 0)
