"""I2 + I2b / R4 C1-C3, C10-C14: Frappe Flow origin guards, tested on Frappe 16.56 with no Flow app installed.

Flow's two run paths are simulated, never run: the harness callback request (``/api/method/frappe.flow.daemon.callback.
callback``), and the background job Flow enqueues for a background tool (``frappe.flow.daemon.callback.run_background_tool``,
with the ``before_job`` mark set as Frappe sets it). Nothing here imports Flow. Negative tests come first in each group:
the guard must refuse, and the refusal code is asserted.
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import frappe
from frappe.installer import update_site_config

from ai_call_center import boundary, flow_guard, management, nod_access, nod_mcp
from ai_call_center.api import management as api_management
from ai_call_center.tests.test_boundary import BoundaryTestCase

FLOW_PATH = "/api/method/frappe.flow.daemon.callback.callback"
GUEST_PATH = "/api/method/frappe.flow.api.guest."
NATIVE_PATH = "/api/method/ai_call_center.api.management.approve_action"
SUPERVISOR = nod_access.SUPERVISOR_ROLE
MANAGER = nod_access.MANAGER_ROLE
OWNER = "flow.owner@example.test"
REQUEST_ACTION = "ai_call_center.api.management.request_action"
EXECUTE_ACTION = "ai_call_center.api.management.execute_action"
APPROVE_ACTION = "ai_call_center.api.management.approve_action"
TICKET_DETAIL = "ai_call_center.api.management_read.ticket_detail"
QUERY_REPORT = "frappe.desk.query_report.run"
POLICY_FLAG = management.EXECUTE_POLICY_FLAG
MCP_FLAG = nod_mcp.EXECUTE_FLAG
ACC_ROLE_NAMES = (SUPERVISOR, MANAGER, "AI Receptionist", "AI Trusted Runtime", "AI Automation")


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


@contextmanager
def flow_background_job(method: str = flow_guard.FLOW_BACKGROUND_METHOD) -> Iterator[None]:
	"""A background job as Frappe runs it: ``frappe.local.job`` set, then the ``before_job`` hooks (the Flow mark)."""
	job = frappe._dict(method=method, site="test", kwargs={}, user=None)
	with patch.object(frappe.local, "job", job, create=True), patch.object(frappe.local, "request", None, create=True):
		flow_guard.mark_flow_background_job(method=method, kwargs={}, transaction_type="job")
		yield


def set_site_flag(test: Any, key: str, value: Any) -> None:
	"""A site-config switch, restored after the test. ``"None"`` removes it."""
	update_site_config(key, value)
	frappe.local.conf[key] = value

	def restore() -> None:
		update_site_config(key, "None")
		frappe.local.conf.pop(key, None)

	test.addCleanup(restore)


def set_execute_policy(test: Any, value: Any) -> None:
	"""I2b: the site-wide execute policy (``ai_call_center_allow_execute``)."""
	set_site_flag(test, POLICY_FLAG, value)


class _Audited(BoundaryTestCase):
	"""Audit writes are captured instead of written, so refusals can be asserted without a committed row."""

	def setUp(self) -> None:
		super().setUp()
		audit = patch.object(boundary, "log_action")
		self.log_action = audit.start()
		self.addCleanup(audit.stop)
		commit = patch.object(boundary, "_commit_audit", side_effect=lambda write: (write(), True)[1])
		self.commit_audit = commit.start()
		self.addCleanup(commit.stop)


class TestDetection(BoundaryTestCase):
	"""C3 detection: the marker is the harness callback request, or the Flow background job, and nothing else."""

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

	def test_no_request_and_no_job_is_not_a_flow_origin(self) -> None:
		with patch.object(frappe.local, "request", None, create=True), patch.object(frappe.local, "job", None, create=True):
			self.assertFalse(flow_guard.is_flow_origin())

	def test_a_flow_background_job_is_a_flow_origin_without_a_request(self) -> None:
		with flow_background_job():
			self.assertTrue(flow_guard.is_flow_origin())

	def test_an_unrelated_background_job_is_not_a_flow_origin(self) -> None:
		with flow_background_job(method="ai_call_center.delivery.run_scheduled"):
			self.assertFalse(flow_guard.is_flow_origin())


class TestBackgroundJobMarker(BoundaryTestCase):
	"""I2b C3: the before_job hook marks exactly the Flow background tool job, and nothing else."""

	def test_the_hook_is_registered_for_every_job(self) -> None:
		self.assertIn("ai_call_center.flow_guard.mark_flow_background_job", frappe.get_hooks("before_job"))

	def test_the_flow_method_is_marked(self) -> None:
		job = frappe._dict(method=flow_guard.FLOW_BACKGROUND_METHOD)
		with patch.object(frappe.local, "job", job, create=True):
			flow_guard.mark_flow_background_job(method=flow_guard.FLOW_BACKGROUND_METHOD, kwargs={})
			self.assertTrue(job.flow_origin)
			self.assertTrue(flow_guard.flow_job_origin())

	def test_any_other_job_is_not_marked(self) -> None:
		for method in ("frappe.utils.some_job", "ai_call_center.api.management.execute_action", "", None):
			with self.subTest(method=method):
				job = frappe._dict(method=method)
				with patch.object(frappe.local, "job", job, create=True):
					flow_guard.mark_flow_background_job(method=method, kwargs={})
					self.assertFalse(job.get("flow_origin"))
					self.assertFalse(flow_guard.flow_job_origin())

	def test_the_mark_ends_with_its_job(self) -> None:
		"""The mark lives on the job record: a later job, with no hook call, is not a Flow job."""
		with flow_background_job():
			self.assertTrue(flow_guard.flow_job_origin())
		with patch.object(frappe.local, "job", frappe._dict(method="x"), create=True):
			self.assertFalse(flow_guard.flow_job_origin())


class TestInProcessPathRefusesFlowJobs(_Audited):
	"""I2b C3: the in-process ACC path (no request) refuses a Flow background job, before the method's own checks."""

	def test_an_ai_method_in_a_flow_job_is_refused_before_any_read(self) -> None:
		set_execute_policy(self, 1)
		with flow_background_job(), patch.object(boundary, "authenticate") as authenticate:
			with self.assertRaises(boundary.BoundaryError) as caught:
				api_management.approve_action(proposal_id="PROP-HD-1", approve=True)
			self.assertEqual(caught.exception.reason, "flow_origin_refused")
			authenticate.assert_not_called()  # refused before authentication, like the request path
		self.assertEqual(self.log_action.call_args.kwargs["action"], "flow.job_refused")
		self.assertEqual(self.log_action.call_args.kwargs["result_code"], "flow_origin_refused")
		self.assertNotIn("PROP-HD-1", str(self.log_action.call_args.kwargs["details"]))  # names only, no arguments

	def test_approve_and_execute_are_refused_in_a_flow_job_even_with_the_policy_on(self) -> None:
		set_execute_policy(self, 1)
		with flow_background_job():
			with self.assertRaises(boundary.BoundaryError) as approve:
				api_management.approve_action(proposal_id="PROP-NOT-READ", approve=True)
			with self.assertRaises(boundary.BoundaryError) as execute:
				api_management.execute_action(proposal_id="PROP-NOT-READ", approval_id="apv_not_read")
		self.assertEqual(approve.exception.reason, "flow_origin_refused")
		self.assertEqual(execute.exception.reason, "flow_origin_refused")

	def test_an_ordinary_in_process_call_is_not_refused(self) -> None:
		"""Positive control: with no Flow mark, the in-process path behaves as before (here: it reaches authentication)."""
		with patch.object(frappe.local, "job", frappe._dict(method="other"), create=True):
			with patch.object(boundary, "authenticate", side_effect=RuntimeError("reached")) as authenticate:
				with self.assertRaises(RuntimeError):
					api_management.execute_action(proposal_id="PROP-NOT-READ", approval_id="apv_not_read")
		authenticate.assert_called_once()


class TestC3ApproveAndExecuteRefusedForFlow(BoundaryTestCase):
	"""C3: approval and execution are refused for a Flow callback, before any read, whatever the policy says."""

	def test_approve_action_refused_for_a_flow_origin_before_the_session_check(self) -> None:
		with flow_origin(), self.assertRaises(flow_guard.FlowOriginRefused) as caught:
			management.approve_action(proposal_id="PROP-NOT-READ", approve=True)
		# The refusal comes first: without it the interactive-session check would raise a different code.
		self.assertEqual(caught.exception.code, "flow_origin_refused")

	def test_execute_action_refused_for_a_flow_origin_even_with_the_policy_on(self) -> None:
		set_execute_policy(self, 1)
		with flow_origin(), self.assertRaises(flow_guard.FlowOriginRefused) as caught:
			management.execute_action(proposal_id="PROP-NOT-READ", approval_id="apv_not_read")
		self.assertEqual(caught.exception.code, "flow_origin_refused")

	def test_native_request_is_not_refused_by_the_flow_guard(self) -> None:
		"""Positive control: outside a Flow origin the guard does nothing (the native refusal is a different one)."""
		with request_at(NATIVE_PATH), self.assertRaises(Exception) as caught:
			management.approve_action(proposal_id="PROP-NOT-READ", approve=True)
		self.assertNotIsInstance(caught.exception, flow_guard.FlowOriginRefused)


class TestExecutePolicy(BoundaryTestCase):
	"""I2b D2: one site-wide execute policy, default OFF, checked for every caller. Strict parse."""

	def test_the_policy_flag_is_a_new_key_distinct_from_the_mcp_flag(self) -> None:
		self.assertEqual(POLICY_FLAG, "ai_call_center_allow_execute")
		self.assertEqual(MCP_FLAG, "ai_call_center_nod_mcp_allow_execute")
		self.assertEqual(management.EXECUTE_POLICY_DISABLED, "execute_disabled")
		self.assertEqual(management.ExecuteDisabled.code, "execute_disabled")

	def test_execute_action_refused_when_the_policy_is_unset(self) -> None:
		set_execute_policy(self, "None")  # the key removed: the default on every site
		set_site_flag(self, MCP_FLAG, 1)  # the MCP flag does not enable native execution
		with self.assertRaises(management.ExecuteDisabled) as caught:
			management.execute_action(proposal_id="PROP-NOT-READ", approval_id="apv_not_read")
		self.assertEqual(caught.exception.code, "execute_disabled")

	def test_execute_action_refuses_every_value_that_is_not_strictly_true(self) -> None:
		"""The same strict parse as the MCP flag: only True, 1, "1", "true" enable it."""
		for value in (0, "0", "false", "no", "", "yes", 2, False, "None "):
			with self.subTest(value=value):
				set_execute_policy(self, value)
				self.assertFalse(management.execute_policy_allowed())
				with self.assertRaises(management.ExecuteDisabled):
					management.execute_action(proposal_id="PROP-NOT-READ", approval_id="apv_not_read")

	def test_execute_action_passes_the_policy_when_the_flag_is_on(self) -> None:
		"""Positive control: with the policy on, the policy no longer refuses. The method then fails on the unknown
		proposal, which is a different refusal. The full execution path is covered by test_nod02c_management."""
		for value in (1, "1", "true", True):
			with self.subTest(value=value):
				set_execute_policy(self, value)
				self.assertTrue(management.execute_policy_allowed())
				try:
					management.execute_action(proposal_id="PROP-NOT-READ", approval_id="apv_not_read")
				except management.ExecuteDisabled:
					self.fail("execute_action refused by the policy while the flag is on")
				except Exception:
					pass  # not found / no idempotency key: anything past the policy is fine for this check

	def test_the_mcp_flag_parser_is_the_shared_strict_parser(self) -> None:
		set_site_flag(self, MCP_FLAG, "0")
		self.assertFalse(nod_mcp.execute_over_mcp_allowed())
		set_site_flag(self, MCP_FLAG, "true")
		self.assertTrue(nod_mcp.execute_over_mcp_allowed())
		self.assertTrue(nod_mcp.flag_enabled(MCP_FLAG))
		self.assertFalse(nod_mcp.flag_enabled("ai_call_center_no_such_flag"))


class TestC1PureAllowlist(BoundaryTestCase):
	"""C1 and C14: for an ACC principal, a Flow tool run may use only the fixed ACC tools. No database, no request."""

	def refusal(self, tool: str, args: Any = None, roles: tuple[str, ...] = (SUPERVISOR,)) -> str | None:
		return flow_guard.refusal_for(roles, tool, args)

	def test_a_non_acc_user_is_not_restricted_by_the_acc_allowlist(self) -> None:
		self.assertIsNone(self.refusal("execute", {}, roles=("Agent",)))
		self.assertIsNone(self.refusal("call_api", {"method": APPROVE_ACTION}, roles=("System Manager",)))
		self.assertIsNone(self.refusal("read_records", {"doctype": "Contact"}, roles=("Sales User",)))

	def test_every_acc_role_is_restricted(self) -> None:
		for role in ACC_ROLE_NAMES:
			with self.subTest(role=role):
				self.assertEqual(self.refusal("read_records", {"doctype": "HD Ticket"}, roles=(role,)), "flow_tool_not_allowed")

	def test_call_api_outside_the_fixed_acc_targets_is_refused(self) -> None:
		for roles in ((SUPERVISOR,), (MANAGER,), (SUPERVISOR, MANAGER)):
			with self.subTest(roles=roles):
				for method in (APPROVE_ACTION, EXECUTE_ACTION, "frappe.client.get_list", "frappe.client.delete"):
					self.assertEqual(
						self.refusal("call_api", {"method": method, "args": {}}, roles=roles),
						"flow_target_not_allowed",
					)

	def test_execute_action_is_refused_even_though_it_is_an_mcp_target(self) -> None:
		"""C14: execute_action is in nod_mcp.TARGETS for MCP only. From Flow it is refused, whatever the policy."""
		self.assertIn(EXECUTE_ACTION, nod_mcp.TARGETS)
		self.assertNotIn(EXECUTE_ACTION, flow_guard.FLOW_ACC_TARGETS)
		self.assertEqual(self.refusal("call_api", {"method": EXECUTE_ACTION, "args": {}}), "flow_target_not_allowed")

	def test_the_fixed_acc_targets_pass_the_allowlist(self) -> None:
		self.assertEqual(
			flow_guard.FLOW_ACC_TARGETS, frozenset({TICKET_DETAIL, REQUEST_ACTION, QUERY_REPORT})
		)
		self.assertIsNone(self.refusal("call_api", {"method": TICKET_DETAIL, "args": {"ticket_id": "HD-1"}}))
		self.assertIsNone(self.refusal("call_api", {"method": REQUEST_ACTION, "args": {}}))

	def test_run_action_is_refused_for_acc_principals(self) -> None:
		"""C14: run_action (on a record, or naming a method) is not a fixed ACC tool, so it is refused."""
		self.assertEqual(
			self.refusal("run_action", {"doctype": "HD Ticket", "names": ["HD-1"], "action": "reassign"}),
			"flow_tool_not_allowed",
		)
		self.assertEqual(self.refusal("run_action", {"action": TICKET_DETAIL, "args": {}}), "flow_tool_not_allowed")
		self.assertEqual(self.refusal("run_action", {"action": APPROVE_ACTION}), "flow_tool_not_allowed")

	def test_execute_is_refused_for_acc_principals(self) -> None:
		self.assertEqual(self.refusal("execute", {"code": "frappe.call('x')"}), "flow_tool_not_allowed")

	def test_generic_reads_are_refused_for_acc_principals(self) -> None:
		"""C14 replaces the earlier 'reads allowed' scope: the generic read tools are not ACC tools."""
		for tool in ("read_records", "describe", "find_doctypes", "find_apis", "describe_api", "read"):
			with self.subTest(tool=tool):
				self.assertEqual(self.refusal(tool, {"doctype": "HD Ticket"}), "flow_tool_not_allowed")

	def test_writes_and_other_tools_are_refused_default_deny(self) -> None:
		for tool in (
			"create",
			"update",
			"delete",
			"dispatch",
			"script",
			"attachment",
			"subagent",
			"search_knowledge",
			"read_screen",
			"request_secret",
			"web_fetch",
			"grep",
			"update_memory",
			"some_custom_tool",
		):
			with self.subTest(tool=tool):
				self.assertEqual(self.refusal(tool, {}), "flow_tool_not_allowed")

	def test_run_report_passes_only_for_the_acc_reports(self) -> None:
		self.assertIsNone(self.refusal("run_report", {"report_name": "AI Team Queue", "filters": {"team": "A"}}))
		self.assertEqual(self.refusal("run_report", {"report_name": "Sales Register"}), "report_not_allowed")
		self.assertEqual(
			self.refusal("run_report", {"report_name": "AI Team Queue", "filters": {"raised_by": "x"}}),
			"report_filter_not_allowed",
		)
		self.assertEqual(self.refusal("run_report", "not-a-dict"), "flow_arguments_invalid")

	def test_run_report_rejects_extra_arguments(self) -> None:
		for extra in ({"limit": 5}, {"background": True}, {"user": "x"}):
			args = {"report_name": "AI Team Queue", "filters": {"team": "A"}, **extra}
			self.assertEqual(self.refusal("run_report", args), "report_argument_not_allowed")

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
		self.assertEqual(self.refusal("call_api", {"method": QUERY_REPORT, "args": "x"}), "flow_arguments_invalid")

	def test_malformed_calls_are_refused(self) -> None:
		self.assertEqual(self.refusal(None, {}), "flow_tool_not_allowed")
		self.assertEqual(self.refusal("call_api", "string"), "flow_arguments_invalid")
		self.assertEqual(self.refusal("call_api", {"method": 7}), "flow_target_not_allowed")
		self.assertEqual(self.refusal("call_api", {"method": TICKET_DETAIL, "args": []}), "flow_arguments_invalid")

	def test_the_acc_role_set_covers_every_role_the_seed_defines(self) -> None:
		"""C14 completeness: every Role ACC ships is in ACC_ROLES, so no ACC principal escapes the gate."""
		seed = Path(flow_guard.__file__).parent / "seed"
		shipped = set()
		for name in ("01_role.json", "07_ai_automation.json"):
			rows = json.loads((seed / name).read_text(encoding="utf-8"))
			shipped.update(row["role_name"] for row in rows if row.get("doctype") == "Role")
		self.assertIn("AI Automation", shipped)
		self.assertLessEqual(shipped, flow_guard.ACC_ROLES)
		self.assertTrue(set(nod_access.NOD_RECORD_ROLES) <= flow_guard.ACC_ROLES)


class TestC1GateOnTheCallback(_Audited):
	"""C1, C13, C14 end to end at the gate: a simulated Flow callback is refused before dispatch, and audited."""

	def setUp(self) -> None:
		super().setUp()
		session = patch.object(flow_guard, "_session", return_value=(OWNER, "Manual"))
		self.session = session.start()
		self.addCleanup(session.stop)
		roles = patch.object(frappe, "get_roles", return_value=[SUPERVISOR])
		roles.start()
		self.addCleanup(roles.stop)

	def callback(self, tool: str, args: Any = None) -> None:
		form = {"callback_type": "tool", "session_id": "FS-TEST", "tool": tool, "args": args or {}}
		with flow_origin(form):
			flow_guard.gate()

	def test_a_refused_tool_raises_and_writes_one_audit_row_with_names_only(self) -> None:
		with self.assertRaises(flow_guard.FlowToolRefused) as caught:
			self.callback("call_api", {"method": APPROVE_ACTION, "args": {"proposal_id": "P-1", "approve": True}})
		self.assertEqual(caught.exception.code, "flow_tool_refused")
		self.assertEqual(self.commit_audit.call_count, 1)
		self.log_action.assert_called_once()
		kwargs = self.log_action.call_args.kwargs
		self.assertEqual(kwargs["action"], "flow.tool_refused")
		self.assertEqual(kwargs["actor"], OWNER)
		self.assertEqual(kwargs["result_code"], "flow_target_not_allowed")
		self.assertEqual(kwargs["details"], {"tool": "call_api", "method": None, "refusal": "flow_target_not_allowed"})
		self.assertNotIn("P-1", str(kwargs["details"]))  # the arguments never reach the audit row

	def test_execute_action_through_call_api_is_refused_and_named_in_the_audit(self) -> None:
		with self.assertRaises(flow_guard.FlowToolRefused):
			self.callback("call_api", {"method": EXECUTE_ACTION, "args": {"proposal_id": "P-1"}})
		self.assertEqual(self.log_action.call_args.kwargs["details"]["method"], EXECUTE_ACTION)

	def test_an_allowed_target_passes_the_gate_without_an_audit_row(self) -> None:
		self.callback("call_api", {"method": TICKET_DETAIL, "args": {"ticket_id": "HD-1"}})
		self.log_action.assert_not_called()

	def test_a_native_request_is_not_gated(self) -> None:
		with request_at(NATIVE_PATH, {"tool": "execute"}):
			flow_guard.gate()
		self.session.assert_not_called()
		self.log_action.assert_not_called()

	def test_run_ended_and_unknown_sessions_are_left_to_flow(self) -> None:
		with flow_origin({"callback_type": "run_ended", "session_id": "FS-TEST", "terminal_seq": 3}):
			flow_guard.gate()
		self.log_action.assert_not_called()
		self.session.return_value = None  # unknown session: Flow refuses it itself
		self.callback("execute", {"code": "x"})
		self.log_action.assert_not_called()

	def test_a_non_acc_owner_is_not_gated(self) -> None:
		with patch.object(frappe, "get_roles", return_value=["System Manager"]):
			self.callback("execute", {"code": "x"})
		self.log_action.assert_not_called()

	def test_a_flow_trigger_run_is_refused_whatever_the_owner_holds(self) -> None:
		"""C13 at run time: Flow Triggers are not used while ACC is installed, with or without ACC roles."""
		self.session.return_value = (OWNER, "Trigger")
		with patch.object(frappe, "get_roles", return_value=["System Manager"]):
			with self.assertRaises(flow_guard.FlowToolRefused):
				self.callback("call_api", {"method": TICKET_DETAIL, "args": {"ticket_id": "HD-1"}})
		self.assertEqual(self.log_action.call_args.kwargs["result_code"], "flow_trigger_refused")


class TestC11GuestFlowApi(_Audited):
	"""C11: the guest Flow API (start, send, entries, can_stream) is refused at the boundary, for every caller."""

	def test_every_guest_method_is_refused_by_path(self) -> None:
		for name in ("start", "send", "entries", "can_stream"):
			with self.subTest(method=name), request_at(GUEST_PATH + name):
				with self.assertRaises(flow_guard.FlowGuestApiRefused) as caught:
					flow_guard.refuse_guest_flow_api()
				self.assertEqual(caught.exception.code, "flow_guest_api_refused")
		self.assertEqual(self.log_action.call_args.kwargs["action"], "flow.guest_api_refused")
		self.assertEqual(self.log_action.call_args.kwargs["details"], {"method": "can_stream"})

	def test_the_cmd_alias_of_a_guest_method_is_refused(self) -> None:
		with patch.object(frappe.local, "request", SimpleNamespace(path="/", method="POST"), create=True):
			with patch.object(frappe.local, "form_dict", frappe._dict(cmd=flow_guard.FLOW_GUEST_PREFIX + "start"), create=True):
				with self.assertRaises(flow_guard.FlowGuestApiRefused):
					flow_guard.refuse_guest_flow_api()

	def test_a_signed_in_caller_is_refused_too(self) -> None:
		with patch.dict(frappe.session, {"user": OWNER}), request_at(GUEST_PATH + "send"):
			with self.assertRaises(flow_guard.FlowGuestApiRefused):
				flow_guard.refuse_guest_flow_api()

	def test_other_requests_are_not_the_guest_api(self) -> None:
		for path in (
			NATIVE_PATH,
			FLOW_PATH,
			"/api/method/frappe.flow.api.api.list_sessions",
			"/api/method/frappe.flow.api.guest",
			GUEST_PATH + "start/extra",
		):
			with self.subTest(path=path), request_at(path):
				flow_guard.refuse_guest_flow_api()  # no raise
		self.log_action.assert_not_called()

	def test_the_boundary_enforce_calls_the_guest_refusal(self) -> None:
		"""Wiring: enforce runs the guest refusal before the callback gate, on every request."""
		source = inspect.getsource(boundary.enforce)
		self.assertLess(source.index("refuse_guest_flow_api"), source.index("flow_guard.gate"))


class TestC12C13ConfigurationChecks(BoundaryTestCase):
	"""C11-C13: the after_migrate checks. Pure rules are tested directly; the site reads are checked for shape."""

	def test_enabled_triggers_are_flagged(self) -> None:
		self.assertEqual(flow_guard.flow_trigger_violations(["TRG-B", "TRG-A", "TRG-A"]), ["TRG-A", "TRG-B"])
		self.assertEqual(flow_guard.flow_trigger_violations([]), [])

	def test_public_agents_are_flagged(self) -> None:
		self.assertEqual(flow_guard.public_agent_violations(["Guest Helper"]), ["Guest Helper"])
		self.assertEqual(flow_guard.public_agent_violations([]), [])

	def test_a_role_profile_with_the_flow_user_role_is_flagged(self) -> None:
		profiles = {
			"AI Supervisor": ["AI Team Supervisor", "Flow User"],
			"Ops": ["AI Operations Manager"],
		}
		self.assertEqual(flow_guard.flow_user_profile_violations(profiles), ["AI Supervisor"])
		self.assertEqual(flow_guard.flow_user_profile_violations({"Ops": ["AI Operations Manager"]}), [])

	def test_no_acc_shipped_file_grants_the_flow_user_role(self) -> None:
		"""C12: ACC ships no role profile, user or fixture that includes Flow User. Only a named OMEN pilot account may."""
		root = Path(flow_guard.__file__).parent
		offenders = [
			str(path.relative_to(root))
			for path in root.rglob("*.json")
			if flow_guard.FLOW_USER_ROLE in path.read_text(encoding="utf-8")
		]
		self.assertEqual(offenders, [])

	def test_the_site_check_reports_nothing_when_flow_is_absent(self) -> None:
		if frappe.db.exists("DocType", "Flow Trigger"):
			self.skipTest("Flow is installed on this site: the site check is covered by the OMEN acceptance")
		self.assertEqual(flow_guard.assert_flow_controls(), {})

	def test_the_site_check_reports_every_violation_when_flow_is_present(self) -> None:
		def get_all(doctype: str, filters: dict[str, Any] | None = None, pluck: str | None = None) -> list[str]:
			if doctype == "Flow Trigger":
				return ["TRG-B", "TRG-A"]
			if doctype == "Flow Agent":
				return ["Guest Helper"]
			if doctype == "Has Role" and filters and filters.get("parenttype") == "User":
				return ["b@example.test", "a@example.test", "a@example.test"]
			if doctype == "Has Role":
				return ["AI Supervisor"]
			return []

		with (
			patch.object(frappe.db, "exists", return_value=True),
			patch.object(frappe, "get_all", side_effect=get_all),
			patch.object(frappe, "log_error") as log_error,
		):
			findings = flow_guard.assert_flow_controls()
		self.assertEqual(
			findings,
			{
				"enabled_flow_triggers": ["TRG-A", "TRG-B"],
				"public_flow_agents": ["Guest Helper"],
				"flow_user_holders": ["a@example.test", "b@example.test"],
				"role_profiles_with_flow_user": ["AI Supervisor"],
			},
		)
		log_error.assert_called_once()
		message = log_error.call_args.kwargs["message"]
		self.assertIn("enabled_flow_triggers: TRG-A, TRG-B", message)
		self.assertIn("public_flow_agents: Guest Helper", message)
		self.assertIn("flow_user_holders: a@example.test, b@example.test", message)
		self.assertIn("role_profiles_with_flow_user: AI Supervisor", message)

	def test_the_site_check_logs_nothing_when_flow_is_present_and_clean(self) -> None:
		with (
			patch.object(frappe.db, "exists", return_value=True),
			patch.object(frappe, "get_all", return_value=[]),
			patch.object(frappe, "log_error") as log_error,
		):
			findings = flow_guard.assert_flow_controls()
		self.assertTrue(all(not names for names in findings.values()))
		log_error.assert_not_called()

	def test_the_site_check_is_registered_after_migrate(self) -> None:
		self.assertIn("ai_call_center.flow_guard.assert_flow_controls", frappe.get_hooks("after_migrate"))

