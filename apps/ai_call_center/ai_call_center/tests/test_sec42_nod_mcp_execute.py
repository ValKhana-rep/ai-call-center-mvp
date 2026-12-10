"""SEC-42 (Flow parity design, Revision 3.4, commit 0b): characterization of Nod's MCP ``execute_action`` policy.

Committed **before** the Flow parity refactor (T1 splits ``nod_mcp._authorize_call`` into helpers) and unchanged at
head: this module must pass on the unmodified code and on every later commit of the parity PR without an edit. It pins
the outcome of every combination of the two execute flags for ``execute_action`` over ``/api/v2/mcp``:

* the site policy ``ai_call_center_allow_execute`` (checked inside ``management.execute_action``), and
* the MCP-only flag ``ai_call_center_nod_mcp_allow_execute`` (checked in ``nod_mcp._authorize_call``).

Assertions are outcome-level: the refusal code and audit reason, the isError text, the HTTP status, the absence of a
refusal row, the tools/list description, and a spy on ``management._lock_proposal`` (reached only after both policies
pass). The design asked for byte-equal JSON-RPC bodies; Nod bodies carry per-call correlation data, so the byte
comparison is not made here and is recorded as a limit in FLOW-PARITY-COMMIT0.md.

The role and key refusals come before the execute gate, so they are the same under every flag combination.
"""

from __future__ import annotations

import itertools
from unittest.mock import patch

from ai_call_center import management, nod_mcp
from ai_call_center.tests.support import unique
from ai_call_center.tests.test_nod_mcp_allowlist import (
	EXECUTE_ACTION,
	MANAGER,
	NodMcpCase,
	call_method,
	rpc,
)

SITE_FLAG = "ai_call_center_allow_execute"
COMBINATIONS = tuple(itertools.product((0, 1), (0, 1)))  # (site policy, MCP flag)


class TestSec42NodMcpExecuteCharacterization(NodMcpCase):
	def _flags(self, site: int, mcp: int) -> None:
		self.configure_site_flag(SITE_FLAG, site)
		self.configure_site_flag(nod_mcp.EXECUTE_FLAG, mcp)

	def test_execute_action_outcomes_for_every_flag_combination(self) -> None:
		supervisor = self.manager("sec42-sup")
		manager = self.manager("sec42-mgr", [MANAGER])
		for site, mcp in COMBINATIONS:
			with self.subTest(site=site, mcp=mcp):
				self._flags(site, mcp)
				with patch.object(management, "_lock_proposal", wraps=management._lock_proposal) as spy:
					# A supervisor with a valid key: the only case the execute flags decide.
					response, corr = self.mcp(
						self.bearer(supervisor),
						call_method(EXECUTE_ACTION, {"proposal_id": unique("sec42"), "approval_id": "apv_x"}, key=unique("k")),
					)
					if mcp == 0:
						# The MCP gate refuses before the method runs, whatever the site policy.
						self.assertEqual(self.envelope(response)["code"], nod_mcp.EXECUTE_DISABLED)
						self.refusal_row(corr, actor=supervisor.user, reason=nod_mcp.EXECUTE_DISABLED)
						self.assertEqual(spy.call_count, 0)
					elif site == 0:
						# Both gates pass into the method, whose site policy refuses it; the spy is not reached.
						self.assertEqual(self.tool_text(response), "execute_disabled")
						self.no_refusal_row(corr)
						self.assertEqual(spy.call_count, 0)
					else:
						# Both flags on: the gate and the site policy pass; the method answers for the synthetic id.
						self.assertEqual(response.status, 200, response.body)
						self.assertNotIn(nod_mcp.EXECUTE_DISABLED, str(response.body))
						self.no_refusal_row(corr)
						self.assertEqual(spy.call_count, 1)

				# Refusals that come before the execute gate never depend on the flags.
				with patch.object(management, "_lock_proposal", wraps=management._lock_proposal) as spy:
					response, corr = self.mcp(
						self.bearer(manager),
						call_method(EXECUTE_ACTION, {"proposal_id": "x", "approval_id": "apv_x"}, key=unique("k")),
					)
					self.assertEqual(self.envelope(response)["reason"], "role_missing")
					self.refusal_row(corr, actor=manager.user, reason="role_missing")
					self.assertEqual(spy.call_count, 0)

					response, corr = self.mcp(
						self.bearer(supervisor),
						call_method(EXECUTE_ACTION, {"proposal_id": "x", "approval_id": "apv_x"}),
					)
					self.assertEqual(self.envelope(response)["reason"], "idempotency_key_required")
					self.refusal_row(corr, actor=supervisor.user, reason="idempotency_key_required")

					response, corr = self.mcp(
						self.bearer(supervisor),
						call_method(EXECUTE_ACTION, {"proposal_id": "x", "approval_id": "apv_x"}, key="badékey"),
					)
					self.assertEqual(self.envelope(response)["reason"], "idempotency_key_invalid")
					self.refusal_row(corr, actor=supervisor.user, reason="idempotency_key_invalid")
					self.assertEqual(spy.call_count, 0)

	def test_tools_list_names_execute_action_only_when_the_mcp_flag_is_set(self) -> None:
		principal = self.manager("sec42-list")
		for site, mcp in COMBINATIONS:
			with self.subTest(site=site, mcp=mcp):
				self._flags(site, mcp)
				response, _ = self.mcp(self.bearer(principal), rpc("tools/list"))
				tool = response.body["result"]["tools"][0]
				if mcp:
					self.assertIn(EXECUTE_ACTION, tool["description"])
					self.assertIn(EXECUTE_ACTION, tool["inputSchema"]["properties"]["method"]["enum"])
				else:
					self.assertNotIn(EXECUTE_ACTION, tool["description"])
					self.assertNotIn(EXECUTE_ACTION, tool["inputSchema"]["properties"]["method"]["enum"])
