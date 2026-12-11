"""SEC-42 (Flow parity design, Revision 3.4, commit 0b): characterization of Nod's MCP ``execute_action`` policy.

Committed **before** the Flow parity refactor (T1 splits ``nod_mcp._authorize_call`` into helpers) and unchanged at
head: this module must pass on the unmodified code and on every later commit of the parity PR without an edit. It pins
every combination of the two execute flags for ``execute_action`` over ``/api/v2/mcp``:

* the site policy ``ai_call_center_allow_execute`` (checked inside ``management.execute_action``), and
* the MCP-only flag ``ai_call_center_nod_mcp_allow_execute`` (checked in ``nod_mcp._authorize_call``).

The matrix is site flag x MCP flag in {0,1}^2. For each cell and each case (``tools/call`` of ``execute_action`` as a
supervisor, as a manager, with no idempotency key and with an invalid one; ``tools/list``) the test captures the
complete JSON-RPC response body, the HTTP status and every ``AI Action Log`` row of the request (action, actor, role,
result_code, outcome, reason, policy_version, target, details), and compares them **byte for byte**:

* cells that must not differ (the role and key refusals come before the execute gate, so all four cells; the
  supervisor call under MCP flag 0, whatever the site flag; ``tools/list`` under the same MCP flag) are asserted equal
  to each other as exact JSON strings (sorted keys, compact separators); and
* each cell is also asserted against the exact value the code is expected to produce: the envelope or tool text, the
  audit tuple (including ``details``), and, for ``tools/list``, the whole body (the MCP-flag-1 body is the MCP-flag-0
  body plus the ``execute_action`` enum entry and description line).

Normalised (replaced with the placeholder ``<correlation_id>`` before comparing) is only the per-request correlation
id, which the test itself generates and which Nod echoes in the refusal envelope; every audit row is looked up by it
and its own ``correlation_id`` column is excluded. Nothing else is normalised: the JSON-RPC ``id`` is fixed by the test,
and the rows' creation timestamps, names and owners are not compared (they are not part of the policy). The body's
framing is Frappe's own; it is never hard-coded here but compared across cells.

The execute spy is ``management._lock_proposal``, reached only after both policies pass: it must be called exactly once
when both flags are on and never otherwise.

Nod is retired on the Hub, but the ``nod_mcp`` code remains in the app and this characterization still holds it.
"""

from __future__ import annotations

import copy
import itertools
import json
from dataclasses import dataclass
from typing import Any
from unittest.mock import patch

from ai_call_center import boundary, management, nod_mcp
from ai_call_center.tests.support import unique
from ai_call_center.tests.test_nod_mcp_allowlist import (
	EXECUTE_ACTION,
	MANAGER,
	SUPERVISOR,
	NodMcpCase,
	call_method,
	rpc,
)

SITE_FLAG = "ai_call_center_allow_execute"
COMBINATIONS = tuple(itertools.product((0, 1), (0, 1)))  # (site policy, MCP flag)
PLACEHOLDER = "<correlation_id>"
ROW_FIELDS = (
	"action",
	"actor",
	"role",
	"result_code",
	"outcome",
	"reason",
	"policy_version",
	"target_doctype",
	"target_name",
	"details",
)


@dataclass(frozen=True)
class Capture:
	"""One request's observable result, with the correlation id normalised."""

	status: int
	body: str  # sorted keys, compact separators, correlation id replaced
	rows: tuple[tuple[Any, ...], ...]
	spy_calls: int

	def tool_text(self) -> str:
		return json.loads(self.body)["result"]["content"][0]["text"]


def canonical(value: Any) -> str:
	return json.dumps(value, sort_keys=True, separators=(",", ":"))


def details(*, status: int, target: str | None = EXECUTE_ACTION, refusal: str | None = None) -> str:
	"""The audit ``details`` JSON of a ``tools/call`` of ``call_method`` (``boundary._after_request``): the refusal row
	of the gate records ``refusal``; a covered method's own error does not. The transport answers HTTP 200 for both."""
	value: dict[str, Any] = {
		"route": "mcp",
		"http_method": "POST",
		"http_status": status,
		"tool": "call_method",
		"target": target,
		"transport_status": 200,
	}
	if refusal is not None:
		value["refusal"] = refusal
	return json.dumps(value, sort_keys=True)


def refusal_row(actor: str, reason: str, code: str, status: int) -> tuple[Any, ...]:
	"""The ``mcp_tool_refused`` row the gate writes (no role: the refusal comes before the role is bound)."""
	return (
		"mcp_tool_refused",
		actor,
		None,
		code,
		"denied",
		reason,
		boundary.POLICY_VERSION,
		None,
		None,
		details(status=status, refusal=reason),
	)


def envelope(code: str, reason: str) -> str:
	"""The compact ACC envelope text of a gate refusal (``NodMcpRefusal.envelope``) with the placeholder id."""
	return canonical({"code": code, "correlation_id": PLACEHOLDER, "reason": reason})


class TestSec42NodMcpExecuteCharacterization(NodMcpCase):
	def _flags(self, site: int, mcp: int) -> None:
		self.configure_site_flag(SITE_FLAG, site)
		self.configure_site_flag(nod_mcp.EXECUTE_FLAG, mcp)

	def _capture(self, headers: dict[str, str], body: dict[str, Any]) -> Capture:
		with patch.object(management, "_lock_proposal", wraps=management._lock_proposal) as spy:
			response, corr = self.mcp(headers, body)
		text = canonical(response.body)
		rows = tuple(
			tuple(row[field] or None for field in ROW_FIELDS)  # "" and NULL are the same
			for row in sorted(self.residue.audit_by_correlation(corr), key=lambda r: (r.creation, r.name))
		)
		for row in self.residue.audit_by_correlation(corr):
			self.assertEqual(row.correlation_id, corr, row)
		return Capture(response.status, text.replace(corr, PLACEHOLDER), rows, spy.call_count)

	def _matrix(self, headers: dict[str, str], body: dict[str, Any]) -> dict[tuple[int, int], Capture]:
		captures = {}
		for site, mcp in COMBINATIONS:
			self._flags(site, mcp)
			captures[(site, mcp)] = self._capture(headers, body)
		return captures

	def _assert_identical(
		self, captures: dict[tuple[int, int], Capture], cells: tuple[tuple[int, int], ...]
	) -> Capture:
		first = captures[cells[0]]
		for cell in cells[1:]:
			self.assertEqual(captures[cell], first, (cells[0], cell))
		return first

	def _assert_refusal_before_the_gate(
		self, captures: dict[tuple[int, int], Capture], actor: str, reason: str, code: str, status: int
	) -> None:
		"""A refusal that precedes the execute gate: all four cells byte-equal, the execute spy never called."""
		capture = self._assert_identical(captures, tuple(COMBINATIONS))
		self.assertEqual(capture.status, 200, capture)
		self.assertEqual(capture.spy_calls, 0)
		self.assertEqual(capture.rows, (refusal_row(actor, reason, code, status),))
		self.assertEqual(capture.tool_text(), envelope(code, reason))
		self.assertTrue(json.loads(capture.body)["result"]["isError"], capture.body)

	def test_supervisor_execute_action_for_every_flag_combination(self) -> None:
		supervisor = self.manager("sec42-sup")
		headers = self.bearer(supervisor)
		body = call_method(
			EXECUTE_ACTION, {"proposal_id": unique("sec42"), "approval_id": "apv_x"}, key="sec42-key-1"
		)
		captures = self._matrix(headers, body)

		# MCP flag off: the gate refuses before the method runs, whatever the site policy (byte-equal across site flags).
		disabled = self._assert_identical(captures, ((0, 0), (1, 0)))
		self.assertEqual(disabled.status, 200, disabled)
		self.assertEqual(disabled.spy_calls, 0)
		self.assertEqual(
			disabled.rows,
			(refusal_row(supervisor.user, nod_mcp.EXECUTE_DISABLED, nod_mcp.EXECUTE_DISABLED, 403),),
		)
		self.assertEqual(disabled.tool_text(), envelope(nod_mcp.EXECUTE_DISABLED, nod_mcp.EXECUTE_DISABLED))
		self.assertTrue(json.loads(disabled.body)["result"]["isError"], disabled.body)

		# MCP flag on, site policy off: the method refuses (the spy is not reached); not a gate refusal row.
		site_off = captures[(0, 1)]
		self.assertEqual(site_off.status, 200, site_off)
		self.assertEqual(site_off.spy_calls, 0)
		self.assertEqual(site_off.tool_text(), management.EXECUTE_POLICY_DISABLED)
		self.assertEqual(
			site_off.rows,
			(
				(
					EXECUTE_ACTION,
					supervisor.user,
					SUPERVISOR,
					management.EXECUTE_POLICY_DISABLED,
					"denied",
					management.EXECUTE_POLICY_DISABLED,
					boundary.POLICY_VERSION,
					None,
					None,
					details(status=403),
				),
			),
		)
		# Same JSON-RPC framing as the gate refusal: only the tool text differs.
		self.assertEqual(
			site_off.body, canonical(self._with_text(disabled.body, management.EXECUTE_POLICY_DISABLED))
		)

		# Both on: both policies pass and the method runs (the spy is reached) and answers for the synthetic proposal.
		both = captures[(1, 1)]
		self.assertEqual(both.status, 200, both)
		self.assertEqual(both.spy_calls, 1)
		self.assertEqual(both.tool_text(), "proposal_not_found")
		self.assertEqual(
			both.rows,
			(
				(
					EXECUTE_ACTION,
					supervisor.user,
					SUPERVISOR,
					"not_found",
					"denied",
					"proposal_not_found",
					boundary.POLICY_VERSION,
					None,
					None,
					details(status=404),
				),
			),
		)
		self.assertEqual(both.body, canonical(self._with_text(disabled.body, "proposal_not_found")))

	@staticmethod
	def _with_text(body: str, text: str) -> dict[str, Any]:
		value = copy.deepcopy(json.loads(body))
		value["result"]["content"][0]["text"] = text
		return value

	def test_manager_is_refused_for_role_under_every_flag_combination(self) -> None:
		manager = self.manager("sec42-mgr", [MANAGER])
		body = call_method(EXECUTE_ACTION, {"proposal_id": "x", "approval_id": "apv_x"}, key="sec42-key-2")
		captures = self._matrix(self.bearer(manager), body)
		self._assert_refusal_before_the_gate(captures, manager.user, "role_missing", "policy_refused", 403)

	def test_missing_idempotency_key_is_refused_under_every_flag_combination(self) -> None:
		supervisor = self.manager("sec42-nokey")
		body = call_method(EXECUTE_ACTION, {"proposal_id": "x", "approval_id": "apv_x"})
		captures = self._matrix(self.bearer(supervisor), body)
		self._assert_refusal_before_the_gate(
			captures, supervisor.user, "idempotency_key_required", "invalid_request", 400
		)

	def test_invalid_idempotency_key_is_refused_under_every_flag_combination(self) -> None:
		supervisor = self.manager("sec42-badkey")
		body = call_method(EXECUTE_ACTION, {"proposal_id": "x", "approval_id": "apv_x"}, key="badékey")
		captures = self._matrix(self.bearer(supervisor), body)
		self._assert_refusal_before_the_gate(
			captures, supervisor.user, "idempotency_key_invalid", "invalid_request", 400
		)

	def test_tools_list_names_execute_action_only_when_the_mcp_flag_is_set(self) -> None:
		principal = self.manager("sec42-list")
		captures = self._matrix(self.bearer(principal), rpc("tools/list"))
		for capture in captures.values():
			self.assertEqual(capture.status, 200, capture)
			self.assertEqual(capture.rows, ())  # an authorized tools/list writes no row
			self.assertEqual(capture.spy_calls, 0)
		# The site flag never changes the list: byte-equal per MCP flag.
		off = self._assert_identical(captures, ((0, 0), (1, 0)))
		on = self._assert_identical(captures, ((0, 1), (1, 1)))
		line = f"- {EXECUTE_ACTION} (keyed): run an approved proposal once. args: proposal_id, approval_id."
		expected = copy.deepcopy(json.loads(off.body))
		tool = expected["result"]["tools"][0]
		self.assertNotIn(EXECUTE_ACTION, off.body)
		tool["description"] += "\n" + line
		tool["inputSchema"]["properties"]["method"]["enum"].append(EXECUTE_ACTION)
		self.assertEqual(on.body, canonical(expected))
