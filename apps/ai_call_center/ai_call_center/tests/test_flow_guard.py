"""I2 / R4 C1, C2, C3, C10: Frappe Flow origin guards, tested on Frappe 16.56 with no Flow app installed.

The Flow-origin marker is simulated: a request whose path is the harness callback
(``/api/method/frappe.flow.daemon.callback.callback``), as Flow 16.65.0 posts it (see the I2 report). Nothing here
imports Flow. Negative tests come first in each group: the guard must refuse, and the refusal code is asserted.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import frappe
from frappe.installer import update_site_config

from ai_call_center import flow_guard, management, nod_access, nod_mcp
from ai_call_center.tests.test_boundary import BoundaryTestCase

FLOW_PATH = "/api/method/frappe.flow.daemon.callback.callback"
NATIVE_PATH = "/api/method/ai_call_center.api.management.approve_action"
SUPERVISOR = nod_access.SUPERVISOR_ROLE
MANAGER = nod_access.MANAGER_ROLE
OWNER = "flow.owner@example.test"
REQUEST_ACTION = "ai_call_center.api.management.request_action"
EXECUTE_ACTION = "ai_call_center.api.management.execute_action"
APPROVE_ACTION = "ai_call_center.api.management.approve_action"
TICKET_DETAIL = "ai_call_center.api.management_read.ticket_detail"
QUERY_REPORT = "frappe.desk.query_report.run"


@contextmanager
def request_at(path: str, form: dict[str, Any] | None = None) -> Iterator[None]:
	"""Simulate the HTTP request a Frappe method runs in (path, and the parsed body as ``form_dict``)."""
	with (
		patch.object(frappe.local, "request", SimpleNamespace(path=path, method="POST"), create=True),
		patch.object(frappe.local, "form_dict", frappe._dict(form or {}), create=True),
	):
		yield


@contextmanager
def flow_origin(form: dict[str, Any] | None = None) -> Iterator[None]:
	with request_at(FLOW_PATH, form):
		yield


def set_execute_switch(test: Any, value: Any) -> None:
	"""The execute switch (``nod_mcp.EXECUTE_FLAG``) in site config, restored after the test. ``"None"`` removes it."""
	key = nod_mcp.EXECUTE_FLAG
	update_site_config(key, value)
	frappe.local.conf[key] = value

	def restore() -> None:
		update_site_config(key, "None")
		frappe.local.conf.pop(key, None)

	test.addCleanup(restore)


class TestDetection(BoundaryTestCase):
	"""C3 detection: the marker is the harness callback request, nothing else."""

	def test_flow_callback_path_is_a_flow_origin(self) -> None:
		with request_at(FLOW_PATH):
			self.assertTrue(flow_guard.is_flow_origin())
		with request_at("/api/method/" + flow_guard.FLOW_CALLBACK_METHOD + "/"):
			self.assertTrue(flow_guard.is_flow_origin())
		with request_at("/api/v1/method/" + flow_guard.FLOW_CALLBACK_METHOD):
			self.assertTrue(flow_guard.is_flow_origin())

	def test_native_desk_and_mcp_requests_are_not_flow_origins(self) -> None:
		for path in (
			NATIVE_PATH,
			"/api/v2/mcp",
			"/api/method/frappe.auth.get_logged_user",
			"/api/resource/HD Ticket",
		):
			with self.subTest(path=path), request_at(path):
				self.assertFalse(flow_guard.is_flow_origin())

	def test_a_lookalike_path_is_not_a_flow_origin(self) -> None:
		for path in (
			FLOW_PATH + "/../approve",
			"/api/method/frappe.flow.daemon.callback.callback.extra",
			"/x" + FLOW_PATH,
		):
			with self.subTest(path=path), request_at(path):
				self.assertFalse(flow_guard.is_flow_origin())

	def test_the_cmd_alias_of_the_callback_is_a_flow_origin(self) -> None:
		with patch.object(frappe.local, "request", SimpleNamespace(path="/", method="POST"), create=True):
			with patch.object(
				frappe.local, "form_dict", frappe._dict(cmd=flow_guard.FLOW_CALLBACK_METHOD), create=True
			):
				self.assertTrue(flow_guard.is_flow_origin())

	def test_no_request_is_not_a_flow_origin(self) -> None:
		with patch.object(frappe.local, "request", None, create=True):
			self.assertFalse(flow_guard.is_flow_origin())


class TestC3ApproveAndExecuteRefusedForFlow(BoundaryTestCase):
	"""C3: approval and execution are refused for a Flow origin, before any read, whatever the switch says."""

	def test_approve_action_refused_for_a_flow_origin_before_the_session_check(self) -> None:
		with flow_origin(), self.assertRaises(flow_guard.FlowOriginRefused) as caught:
			management.approve_action(proposal_id="PROP-NOT-READ", approve=True)
		# The refusal comes first: without it the interactive-session check would raise a different code.
		self.assertEqual(caught.exception.code, "flow_origin_refused")

	def test_execute_action_refused_for_a_flow_origin_even_with_the_switch_on(self) -> None:
		set_execute_switch(self, 1)
		with flow_origin(), self.assertRaises(flow_guard.FlowOriginRefused) as caught:
			management.execute_action(proposal_id="PROP-NOT-READ", approval_id="apv_not_read")
		self.assertEqual(caught.exception.code, "flow_origin_refused")

	def test_native_request_is_not_refused_by_the_flow_guard(self) -> None:
		"""Positive control: outside a Flow origin the guard does nothing (the native refusal is a different one)."""
		with request_at(NATIVE_PATH), self.assertRaises(Exception) as caught:
			management.approve_action(proposal_id="PROP-NOT-READ", approve=True)
		self.assertNotIsInstance(caught.exception, flow_guard.FlowOriginRefused)


class TestC2ExecuteSwitchInsideExecuteAction(BoundaryTestCase):
	"""C2: with the site flag off, execute_action refuses every caller with mcp_execute_disabled."""

	def configure_execute_switch(self, value: Any) -> None:
		set_execute_switch(self, value)

	def test_execute_action_refused_when_the_flag_is_unset(self) -> None:
		self.configure_execute_switch("None")  # the key removed: the default on every site
		with self.assertRaises(management.ExecuteDisabled) as caught:
			management.execute_action(proposal_id="PROP-NOT-READ", approval_id="apv_not_read")
		self.assertEqual(caught.exception.code, "mcp_execute_disabled")
		self.assertEqual(caught.exception.reason, "mcp_execute_disabled")

	def test_execute_action_refuses_every_value_that_is_not_strictly_true(self) -> None:
		"""The same strict parse as nod_mcp.execute_over_mcp_allowed: only True, 1, "1" or "true" enable it."""
		for value in (0, "0", "false", "no", "", "yes", 2, False):
			with self.subTest(value=value):
				self.configure_execute_switch(value)
				with self.assertRaises(management.ExecuteDisabled):
					management.execute_action(proposal_id="PROP-NOT-READ", approval_id="apv_not_read")

	def test_execute_action_passes_the_switch_when_the_flag_is_on(self) -> None:
		"""Positive control: with the flag on, the switch no longer refuses (the method then fails on the unknown
		proposal, which is a different refusal). The full execution path is covered by test_nod02c_management."""
		for value in (1, "1", "true", True):
			with self.subTest(value=value):
				self.configure_execute_switch(value)
				self.assertTrue(management.execute_switch_on())
				try:
					management.execute_action(proposal_id="PROP-NOT-READ", approval_id="apv_not_read")
				except management.ExecuteDisabled:
					self.fail("execute_action refused by the switch while the flag is on")
				except Exception:
					pass  # not found / no idempotency key: anything past the switch is fine for this check

	def test_the_switch_is_read_from_the_same_flag_as_the_mcp_gate(self) -> None:
		self.assertEqual(nod_mcp.EXECUTE_FLAG, "ai_call_center_nod_mcp_allow_execute")
		self.assertEqual(management.ExecuteDisabled.code, nod_mcp.EXECUTE_DISABLED)


class TestC1PureAllowlist(BoundaryTestCase):
	"""C1: for Nod record roles, a Flow call may reach only nod_mcp.TARGETS. No database, no request."""

	def refusal(self, tool: str, args: Any = None, roles: tuple[str, ...] = (SUPERVISOR,)) -> str | None:
		return flow_guard.refusal_for(roles, tool, args)

	def test_a_non_nod_user_is_not_restricted_by_the_nod_allowlist(self) -> None:
		self.assertIsNone(self.refusal("execute", {}, roles=("Agent",)))
		self.assertIsNone(self.refusal("call_api", {"method": APPROVE_ACTION}, roles=("System Manager",)))

	def test_call_api_outside_the_targets_is_refused_for_both_nod_roles(self) -> None:
		for roles in ((SUPERVISOR,), (MANAGER,), (SUPERVISOR, MANAGER)):
			with self.subTest(roles=roles):
				self.assertEqual(
					self.refusal("call_api", {"method": APPROVE_ACTION}, roles=roles),
					"flow_target_not_allowed",
				)
				self.assertEqual(
					self.refusal("call_api", {"method": "frappe.client.get_list"}, roles=roles),
					"flow_target_not_allowed",
				)

	def test_a_listed_target_passes_the_allowlist(self) -> None:
		self.assertIsNone(self.refusal("call_api", {"method": TICKET_DETAIL, "args": {"ticket_id": "HD-1"}}))
		self.assertIsNone(self.refusal("call_api", {"method": REQUEST_ACTION, "args": {}}))
		# execute_action is a TARGET, so the allowlist admits it; the method then refuses Flow origins (C3).
		self.assertIsNone(self.refusal("call_api", {"method": EXECUTE_ACTION, "args": {}}))

	def test_run_action_on_a_record_or_outside_the_targets_is_refused(self) -> None:
		self.assertEqual(
			self.refusal("run_action", {"doctype": "HD Ticket", "names": ["HD-1"], "action": "reassign"}),
			"flow_target_not_allowed",
		)
		self.assertEqual(self.refusal("run_action", {"action": APPROVE_ACTION}), "flow_target_not_allowed")
		self.assertIsNone(self.refusal("run_action", {"action": TICKET_DETAIL, "args": {}}))

	def test_execute_is_refused_for_nod_roles(self) -> None:
		self.assertEqual(self.refusal("execute", {"code": "frappe.call('x')"}), "flow_tool_not_allowed")

	def test_writes_and_unlisted_tools_are_refused_default_deny(self) -> None:
		for tool in (
			"create",
			"update",
			"delete",
			"search_knowledge",
			"read_screen",
			"request_secret",
			"subagent",
			"web_fetch",
			"read",
			"grep",
			"some_custom_tool",
		):
			with self.subTest(tool=tool):
				self.assertEqual(self.refusal(tool, {}), "flow_tool_not_allowed")

	def test_reads_pass_for_nod_roles(self) -> None:
		for tool in ("read_records", "describe", "find_doctypes", "find_apis", "describe_api"):
			with self.subTest(tool=tool):
				self.assertIsNone(self.refusal(tool, {"doctype": "HD Ticket"}))

	def test_run_report_follows_the_mcp_report_rules(self) -> None:
		self.assertIsNone(
			self.refusal("run_report", {"report_name": "AI Team Queue", "filters": {"team": "A"}})
		)
		self.assertEqual(self.refusal("run_report", {"report_name": "Sales Register"}), "report_not_allowed")
		self.assertEqual(
			self.refusal("run_report", {"report_name": "AI Team Queue", "filters": {"raised_by": "x"}}),
			"report_filter_not_allowed",
		)
		self.assertEqual(self.refusal("run_report", "not-a-dict"), "flow_arguments_invalid")

	def test_query_report_through_call_api_follows_the_mcp_report_rules(self) -> None:
		ok = {
			"method": QUERY_REPORT,
			"args": {"report_name": "AI Operations KPIs", "filters": {"from_date": "2026-12-01"}},
		}
		self.assertIsNone(self.refusal("call_api", ok))
		bad_report = {"method": QUERY_REPORT, "args": {"report_name": "Sales Register"}}
		self.assertEqual(self.refusal("call_api", bad_report), "report_not_allowed")
		extra_key = {"method": QUERY_REPORT, "args": {"report_name": "AI Team Queue", "limit": 5000}}
		self.assertEqual(self.refusal("call_api", extra_key), "report_argument_not_allowed")
		self.assertEqual(
			self.refusal("call_api", {"method": QUERY_REPORT, "args": "x"}), "flow_arguments_invalid"
		)

	def test_malformed_calls_are_refused(self) -> None:
		self.assertEqual(self.refusal(None, {}), "flow_tool_not_allowed")
		self.assertEqual(self.refusal("call_api", "string"), "flow_arguments_invalid")
		self.assertEqual(self.refusal("call_api", {"method": 7}), "flow_target_not_allowed")
		self.assertEqual(
			self.refusal("call_api", {"method": TICKET_DETAIL, "args": []}), "flow_arguments_invalid"
		)


class TestC1GateOnTheCallback(BoundaryTestCase):
	"""C1 end to end at the gate: a simulated Flow callback is refused before dispatch, and the refusal is audited."""

	def setUp(self) -> None:
		super().setUp()
		audit = patch.object(flow_guard.boundary, "log_action")
		self.log_action = audit.start()
		self.addCleanup(audit.stop)
		commit = patch.object(
			flow_guard.boundary, "_commit_audit", side_effect=lambda write: (write(), True)[1]
		)
		self.commit_audit = commit.start()
		self.addCleanup(commit.stop)
		owner = patch.object(flow_guard, "_session_owner", return_value=OWNER)
		self.session_owner = owner.start()
		self.addCleanup(owner.stop)
		roles = patch.object(frappe, "get_roles", return_value=[SUPERVISOR])
		roles.start()
		self.addCleanup(roles.stop)

	def callback(self, tool: str, args: Any = None) -> None:
		form = {"callback_type": "tool", "session_id": "FS-TEST", "tool": tool, "args": args or {}}
		with flow_origin(form):
			flow_guard.gate()

	def test_a_refused_tool_raises_and_writes_one_audit_row_with_names_only(self) -> None:
		with self.assertRaises(flow_guard.FlowToolRefused) as caught:
			self.callback(
				"call_api", {"method": APPROVE_ACTION, "args": {"proposal_id": "P-1", "approve": True}}
			)
		self.assertEqual(caught.exception.code, "flow_tool_refused")
		self.assertEqual(self.commit_audit.call_count, 1)
		self.log_action.assert_called_once()
		kwargs = self.log_action.call_args.kwargs
		self.assertEqual(kwargs["action"], "flow.tool_refused")
		self.assertEqual(kwargs["actor"], OWNER)
		self.assertEqual(kwargs["result_code"], "flow_target_not_allowed")
		self.assertEqual(
			kwargs["details"], {"tool": "call_api", "method": None, "refusal": "flow_target_not_allowed"}
		)
		self.assertNotIn("P-1", str(kwargs["details"]))  # the arguments never reach the audit row

	def test_an_allowed_target_passes_the_gate_without_an_audit_row(self) -> None:
		self.callback("call_api", {"method": TICKET_DETAIL, "args": {"ticket_id": "HD-1"}})
		self.log_action.assert_not_called()

	def test_a_native_request_is_not_gated(self) -> None:
		with request_at(NATIVE_PATH, {"tool": "execute"}):
			flow_guard.gate()
		self.session_owner.assert_not_called()
		self.log_action.assert_not_called()

	def test_run_ended_and_unknown_sessions_are_left_to_flow(self) -> None:
		with flow_origin({"callback_type": "run_ended", "session_id": "FS-TEST", "terminal_seq": 3}):
			flow_guard.gate()
		self.log_action.assert_not_called()
		self.session_owner.return_value = None  # unknown session: Flow refuses it itself
		self.callback("execute", {"code": "x"})
		self.log_action.assert_not_called()

	def test_a_non_nod_owner_is_not_gated(self) -> None:
		with patch.object(frappe, "get_roles", return_value=["System Manager"]):
			self.callback("execute", {"code": "x"})
		self.log_action.assert_not_called()
