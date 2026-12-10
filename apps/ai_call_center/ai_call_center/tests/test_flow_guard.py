"""I2 + I2b / R4 C1-C3, C10-C14: Frappe Flow origin guards, tested on Frappe 16.56 with no Flow app installed.

Flow's two run paths are simulated, never run: the harness callback request (``/api/method/frappe.flow.daemon.callback.
callback``), and the background job Flow enqueues for a background tool (``frappe.flow.daemon.callback.run_background_tool``,
with the ``before_job`` mark set as Frappe sets it). Nothing here imports Flow. Negative tests come first in each group:
the guard must refuse, and the refusal code is asserted.
"""

from __future__ import annotations

import inspect
import json
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import patch

import frappe
from frappe.installer import update_site_config

from ai_call_center import boundary, flow_guard, flow_pilot_policy, management, nod_access, nod_mcp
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
TICKET_CONTEXT = "ai_call_center.api.management_read.ticket_context"
QUERY_REPORT = "frappe.desk.query_report.run"
POLICY_FLAG = management.EXECUTE_POLICY_FLAG
MCP_FLAG = nod_mcp.EXECUTE_FLAG
ACC_ROLE_NAMES = (SUPERVISOR, MANAGER, "AI Receptionist", "AI Trusted Runtime", "AI Automation")
HARNESS_SECRET = "test-harness-secret"
AGENT = "Pilot Assistant"
MISSING = object()


@contextmanager
def request_at(
	path: str, form: dict[str, Any] | None = None, headers: dict[str, str] | None = None
) -> Iterator[None]:
	"""Simulate the HTTP request a Frappe method runs in (path, the parsed body as ``form_dict``, and the headers)."""
	request = SimpleNamespace(path=path, method="POST", headers=headers or {})
	with (
		patch.object(frappe.local, "request", request, create=True),
		patch.object(frappe.local, "form_dict", frappe._dict(form or {}), create=True),
	):
		yield


@contextmanager
def flow_origin(
	form: dict[str, Any] | None = None, token: str | None = HARNESS_SECRET, path: str = FLOW_PATH
) -> Iterator[None]:
	"""The harness callback request: the canonical route with the harness token (``token=None`` sends no header)."""
	headers = {} if token is None else {"X-Harness-Token": token}
	with (
		patch.dict(frappe.local.conf, {"flow_server_secret": HARNESS_SECRET}),
		request_at(path, form, headers),
	):
		yield


@contextmanager
def flow_background_job(method: str = flow_guard.FLOW_BACKGROUND_METHOD) -> Iterator[None]:
	"""A background job as Frappe runs it: ``frappe.local.job`` set, then the ``before_job`` hooks (the Flow mark)."""
	job = frappe._dict(method=method, site="test", kwargs={}, user=None)
	with (
		patch.object(frappe.local, "job", job, create=True),
		patch.object(frappe.local, "request", None, create=True),
	):
		flow_guard.mark_flow_background_job(method=method, kwargs={}, transaction_type="job")
		yield


def set_site_flag(test: Any, key: str, value: Any) -> None:
	"""A site-config switch, restored exactly after the test: the persisted value and the in-memory one, including the
	case where the key was absent. ``"None"`` removes it."""
	persisted = frappe.get_site_config().get(key, MISSING)
	in_memory = frappe.local.conf.get(key, MISSING)
	update_site_config(key, value)
	frappe.local.conf[key] = value

	def restore() -> None:
		update_site_config(key, "None" if persisted is MISSING else persisted)
		if in_memory is MISSING:
			frappe.local.conf.pop(key, None)
		else:
			frappe.local.conf[key] = in_memory

	test.addCleanup(restore)


def set_execute_policy(test: Any, value: Any) -> None:
	"""I2b: the site-wide execute policy (``ai_call_center_allow_execute``)."""
	set_site_flag(test, POLICY_FLAG, value)


GENUINE_TOOLS = [
	{
		"name": f"frappe/{name}",
		"type": "Imported",
		"import_path": path,
		"is_system_generated": 1,
	}
	for name, path in flow_guard.FLOW_BUILTIN_IMPORTS.items()
]


def mask_available(test: Any) -> None:
	"""Simulate PR #55's masking hook being present (``flow_guard.flow_masking_hook`` resolves it), restored after."""
	patcher = patch.object(flow_guard, "flow_masking_hook", return_value=lambda body: (body, 0))
	patcher.start()
	test.addCleanup(patcher.stop)


def pilot_allowed(
	test: Any, agents: tuple[str, ...] = (AGENT,), accounts: tuple[str, ...] | None = (OWNER,)
) -> None:
	"""Simulate PR #52 adding the pilot agent to ``flow_guard.FLOW_ALLOWED_AGENTS`` (empty in PR #45), restored after.

	Also names ``accounts`` on the pilot-account allowlist (site config, round 3 self-grant control): ``OWNER`` by default,
	``None`` leaves the list unset."""
	patcher = patch.object(flow_guard, "FLOW_ALLOWED_AGENTS", frozenset(agents))
	patcher.start()
	test.addCleanup(patcher.stop)
	if accounts is not None:
		conf = patch.dict(frappe.conf, {flow_pilot_policy.PILOT_ACCOUNTS_KEY: list(accounts)})
		conf.start()
		test.addCleanup(conf.stop)


TEST_FLOW_RATE_BUDGET = 100_000  # callbacks per window: a budget no gate test comes near (see ``_Audited``)


class _Audited(BoundaryTestCase):
	"""Audit writes are captured instead of written, so refusals can be asserted without a committed row.

	Test isolation for the Flow rate limit (PR #55, M-3): the budget is Frappe's native counter in the site cache, keyed by user
	and window (60 s), and it outlives a test. Since M-3 every callback of an ACC principal is a charge, refused ones and
	``confirm`` included, and these tests send hundreds of callbacks as the one constant ``OWNER`` within a minute, so the real
	budget (30) is spent by the earlier tests and a later one meets ``FlowRateLimited``. The limiter itself stays on and the
	product budget is untouched: each test only runs with a site-config budget (``ai_call_center_flow_rate_limit``) it cannot
	reach. The tests that exercise the budget (``TestI10FlowRateLimit``) set their own value and use a fresh owner each."""

	def setUp(self) -> None:
		super().setUp()
		budget = patch.dict(frappe.conf, {"ai_call_center_flow_rate_limit": TEST_FLOW_RATE_BUDGET})
		budget.start()
		self.addCleanup(budget.stop)
		audit = patch.object(boundary, "log_action")
		self.log_action = audit.start()
		self.addCleanup(audit.stop)
		commit = patch.object(boundary, "_commit_audit", side_effect=lambda write: (write(), True)[1])
		self.commit_audit = commit.start()
		self.addCleanup(commit.stop)
		# T11: admission runs the Nod principal rules, which read the owner's enabled flag. The synthetic owners of these
		# tests are not User rows, so the state is the (patched) roles with an enabled account; tests that exercise a
		# disabled owner patch this again.
		state = patch.object(
			boundary, "_user_state", side_effect=lambda user, fresh=False: (True, set(frappe.get_roles(user)))
		)
		state.start()
		self.addCleanup(state.stop)


class TestDetection(BoundaryTestCase):
	"""C3 detection: the marker is a request that dispatches the harness callback (by any route), or the Flow background
	job, and nothing else."""

	def test_flow_callback_path_is_a_flow_origin(self) -> None:
		with request_at(FLOW_PATH):
			self.assertTrue(flow_guard.is_flow_origin())
		with request_at("/api/method/" + flow_guard.FLOW_CALLBACK_METHOD + "/"):
			self.assertTrue(flow_guard.is_flow_origin())
		with request_at("/api/v1/method/" + flow_guard.FLOW_CALLBACK_METHOD):
			self.assertTrue(flow_guard.is_flow_origin())

	def test_every_alias_route_of_the_callback_is_a_flow_origin(self) -> None:
		"""Frappe v16.65 dispatches the first path segment of ``/api/method/<path:method>`` (v1, also mounted at
		``/api/v1``) and ``/api/v2/method/<method>``; a ``cmd`` value dispatches on any path (frappe/app.py:121)."""
		for path in (
			FLOW_PATH + "/anything",
			FLOW_PATH + "/../approve",
			"/api/v1/method/" + flow_guard.FLOW_CALLBACK_METHOD + "/x/y",
			"/api/v2/method/" + flow_guard.FLOW_CALLBACK_METHOD,
			"/api/v2/method/" + flow_guard.FLOW_CALLBACK_METHOD + "/",
		):
			with self.subTest(path=path), request_at(path):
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
			"/api/method/frappe.flow.daemon.callback.callback.extra",
			"/api/method/frappe.flow.daemon.callback.callback2",
			"/api/method/xfrappe.flow.daemon.callback.callback",
			"/x" + FLOW_PATH,
			"/api/v3/method/" + flow_guard.FLOW_CALLBACK_METHOD,
		):
			with self.subTest(path=path), request_at(path):
				self.assertFalse(flow_guard.is_flow_origin())

	def test_the_cmd_alias_of_the_callback_is_a_flow_origin(self) -> None:
		with request_at("/", {"cmd": flow_guard.FLOW_CALLBACK_METHOD}):
			self.assertTrue(flow_guard.is_flow_origin())

	def test_the_cmd_alias_wins_over_the_path_so_both_are_seen(self) -> None:
		with request_at("/api/method/frappe.auth.get_logged_user", {"cmd": flow_guard.FLOW_CALLBACK_METHOD}):
			self.assertTrue(flow_guard.is_flow_origin())

	def test_the_callback_through_mcp_call_method_is_a_flow_origin(self) -> None:
		body = {
			"jsonrpc": "2.0",
			"id": 1,
			"method": "tools/call",
			"params": {"name": "call_method", "arguments": {"method": flow_guard.FLOW_CALLBACK_METHOD}},
		}
		with request_at("/api/v2/mcp", body):
			self.assertTrue(flow_guard.is_flow_origin())

	def test_an_override_of_the_callback_is_a_flow_origin(self) -> None:
		"""A hook that replaces a name with the callback dispatches the callback."""
		with (
			patch.object(
				frappe, "override_whitelisted_method", side_effect=lambda n: flow_guard.FLOW_CALLBACK_METHOD
			),
			request_at("/api/method/some.other.name"),
		):
			self.assertTrue(flow_guard.is_flow_origin())

	def test_a_reexport_of_the_callback_is_a_flow_origin(self) -> None:
		"""A Flow-namespaced name that resolves to the callback function is the callback, whatever its module path."""
		reexport = SimpleNamespace(__module__=flow_guard.FLOW_CALLBACK_MODULE, __name__="callback")
		with (
			patch.object(frappe, "get_attr", return_value=reexport),
			request_at("/api/method/frappe.flow.daemon.alias.callback"),
		):
			self.assertTrue(flow_guard.is_flow_origin())

	def test_no_request_and_no_job_is_not_a_flow_origin(self) -> None:
		with (
			patch.object(frappe.local, "request", None, create=True),
			patch.object(frappe.local, "job", None, create=True),
		):
			self.assertFalse(flow_guard.is_flow_origin())
			self.assertEqual(flow_guard.dispatched_names(), frozenset())

	def test_a_flow_background_job_is_a_flow_origin_without_a_request(self) -> None:
		with flow_background_job():
			self.assertTrue(flow_guard.is_flow_origin())

	def test_an_unrelated_background_job_is_not_a_flow_origin(self) -> None:
		with flow_background_job(method="ai_call_center.delivery.run_scheduled"):
			self.assertFalse(flow_guard.is_flow_origin())

	def test_the_dispatched_names_follow_frappes_routes(self) -> None:
		cases = {
			"/api/method/a.b.c": {"a.b.c"},
			"/api/method/a.b.c/extra": {"a.b.c"},
			"/api/v1/method/a.b.c/": {"a.b.c"},
			"/api/v2/method/a.b.c": {"a.b.c"},
			"/api/resource/HD Ticket": set(),
			"/app/home": set(),
		}
		for path, expected in cases.items():
			with self.subTest(path=path), request_at(path):
				self.assertEqual(flow_guard.dispatched_names(), frozenset(expected))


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
		self.assertNotIn(
			"PROP-HD-1", str(self.log_action.call_args.kwargs["details"])
		)  # names only, no arguments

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


class TestExecutePolicy(_Audited):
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

	def test_an_in_process_refusal_writes_its_own_audit_row(self) -> None:
		"""Opus N6: with no HTTP request nothing runs ``after_request``, so the in-process refusal is audited here."""
		set_execute_policy(self, "None")
		with patch.object(frappe.local, "request", None, create=True):
			with self.assertRaises(management.ExecuteDisabled):
				management.execute_action(proposal_id="PROP-NOT-READ", approval_id="apv_not_read")
		self.log_action.assert_called_once()
		kwargs = self.log_action.call_args.kwargs
		self.assertEqual(kwargs["action"], EXECUTE_ACTION)
		self.assertEqual(kwargs["result_code"], "execute_disabled")
		self.assertEqual(kwargs["outcome"], "denied")
		self.assertNotIn(
			"PROP-NOT-READ", str(kwargs["details"])
		)  # names only, never the proposal or approval
		self.assertNotIn("apv_not_read", str(kwargs["details"]))

	def test_an_http_refusal_writes_no_second_row(self) -> None:
		"""``boundary.after_request`` audits an HTTP refusal; the in-process audit must not duplicate it."""
		set_execute_policy(self, "None")
		with request_at(NATIVE_PATH), self.assertRaises(management.ExecuteDisabled):
			management.execute_action(proposal_id="PROP-NOT-READ", approval_id="apv_not_read")
		self.log_action.assert_not_called()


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
				self.assertEqual(
					self.refusal("read_records", {"doctype": "HD Ticket"}, roles=(role,)),
					"flow_tool_not_allowed",
				)

	def test_call_api_outside_the_fixed_acc_targets_is_refused(self) -> None:
		for roles in ((SUPERVISOR,), (MANAGER,), (SUPERVISOR, MANAGER)):
			with self.subTest(roles=roles):
				for method in (
					APPROVE_ACTION,
					EXECUTE_ACTION,
					"frappe.client.get_list",
					"frappe.client.delete",
				):
					self.assertEqual(
						self.refusal("call_api", {"method": method, "args": {}}, roles=roles),
						"flow_target_not_allowed",
					)

	def test_execute_action_is_refused_even_though_it_is_an_mcp_target(self) -> None:
		"""C14: execute_action is in nod_mcp.TARGETS for MCP only. From Flow it is refused, whatever the policy."""
		self.assertIn(EXECUTE_ACTION, nod_mcp.TARGETS)
		self.assertNotIn(EXECUTE_ACTION, flow_guard.FLOW_ACC_TARGETS)
		self.assertEqual(
			self.refusal("call_api", {"method": EXECUTE_ACTION, "args": {}}), "flow_target_not_allowed"
		)

	def test_the_flow_targets_are_the_report_runner_ticket_detail_ticket_context_and_request_action(self) -> None:
		"""T2/T3: Flow's own target table (``FLOW_TARGETS``) holds Nod's rows for three targets and the Flow-only
		``ticket_context`` row (the supervisor read row, not in ``nod_mcp.TARGETS``); ``execute_action`` and ``approve_action``
		are not in it. The shape of each call is checked here (the roles at the gate, T5)."""
		self.assertEqual(
			flow_guard.FLOW_ACC_TARGETS,
			frozenset({QUERY_REPORT, TICKET_DETAIL, TICKET_CONTEXT, REQUEST_ACTION}),
		)
		for target, row in flow_guard.FLOW_TARGETS.items():
			if target == TICKET_CONTEXT:
				self.assertNotIn(target, nod_mcp.TARGETS)  # SEC-40: Nod MCP can neither list nor call it
				self.assertEqual(row, nod_mcp.TARGETS[TICKET_DETAIL])
			else:
				self.assertEqual(row, nod_mcp.TARGETS[target], target)
		self.assertIsNone(self.refusal("call_api", {"method": TICKET_DETAIL, "args": {"ticket_id": "0001"}}))
		self.assertIsNone(self.refusal("call_api", {"method": TICKET_CONTEXT, "args": {"ticket_id": "0001"}}))
		self.assertEqual(
			self.refusal("call_api", {"method": TICKET_CONTEXT, "args": {"ticket_id": "0001", "customer": "C"}}),
			"flow_arguments_invalid",
		)
		self.assertEqual(
			self.refusal(
				"call_api", {"method": TICKET_CONTEXT, "args": {"ticket_id": "0001", "idempotency_key": "k"}}
			),
			"flow_arguments_invalid",
		)
		self.assertIsNone(
			self.refusal(
				"call_api",
				{"method": REQUEST_ACTION, "args": {"action": "request_callback", "idempotency_key": "k-1"}},
			)
		)
		for method in (EXECUTE_ACTION, APPROVE_ACTION):
			self.assertEqual(
				self.refusal("call_api", {"method": method, "args": {}}), "flow_target_not_allowed"
			)

	def test_run_action_is_refused_for_acc_principals(self) -> None:
		"""C14: run_action (on a record, or naming a method) is not a fixed ACC tool, so it is refused."""
		self.assertEqual(
			self.refusal("run_action", {"doctype": "HD Ticket", "names": ["HD-1"], "action": "reassign"}),
			"flow_tool_not_allowed",
		)
		self.assertEqual(
			self.refusal("run_action", {"action": TICKET_DETAIL, "args": {}}), "flow_tool_not_allowed"
		)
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
		self.assertIsNone(
			self.refusal("run_report", {"report_name": "AI Team Queue", "filters": {"team": "A"}})
		)
		self.assertEqual(self.refusal("run_report", {"report_name": "Sales Register"}), "report_not_allowed")
		self.assertEqual(
			self.refusal("run_report", {"report_name": "AI Team Queue", "filters": {"raised_by": "x"}}),
			"report_filter_not_allowed",
		)
		self.assertEqual(self.refusal("run_report", "not-a-dict"), "flow_arguments_invalid")

	def test_run_report_rejects_extra_arguments(self) -> None:
		for extra in ({"background": True}, {"user": "x"}, {"custom_columns": []}):
			args = {"report_name": "AI Team Queue", "filters": {"team": "A"}, **extra}
			self.assertEqual(self.refusal("run_report", args), "report_argument_not_allowed")

	def test_run_report_accepts_flows_integer_limit(self) -> None:
		"""Opus N6: Flow's ``run_report`` has a ``limit`` argument models pass routinely; an integer is accepted (the gate
		clamps it)."""
		for limit in (1, 20, 500, 100000):
			with self.subTest(limit=limit):
				args = {"report_name": "AI Team Queue", "filters": {"team": "A"}, "limit": limit}
				self.assertIsNone(self.refusal("run_report", args))

	def test_run_report_refuses_a_limit_that_is_not_a_positive_integer(self) -> None:
		for limit in (0, -1, "20", 1.5, True, None, [5], {"n": 5}):
			with self.subTest(limit=limit):
				args = {"report_name": "AI Team Queue", "limit": limit}
				self.assertEqual(self.refusal("run_report", args), "report_limit_invalid")

	def test_the_report_limit_ceiling_is_the_existing_report_maximum(self) -> None:
		from ai_call_center.ai_call_center.report.ai_team_queue import ai_team_queue

		self.assertEqual(flow_guard.FLOW_REPORT_MAX_LIMIT, ai_team_queue.MAX_ROWS)

	def test_the_limit_is_clamped_never_raised(self) -> None:
		for given, expected in ((100000, 500), (501, 500), (500, 500), (20, 20), (1, 1)):
			with self.subTest(limit=given):
				args = {"report_name": "AI Team Queue", "limit": given}
				flow_guard._clamp_report_limit("run_report", args)
				self.assertEqual(args["limit"], expected)
		without = {"report_name": "AI Team Queue"}
		flow_guard._clamp_report_limit("run_report", without)
		self.assertNotIn("limit", without)
		other = {"limit": 100000}
		flow_guard._clamp_report_limit("call_api", other)  # only run_report carries a limit
		self.assertEqual(other["limit"], 100000)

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
			self.refusal("call_api", {"method": QUERY_REPORT, "args": []}), "flow_arguments_invalid"
		)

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


class TestToolIdentityAndTarget(BoundaryTestCase):
	"""PR #45 review R1 (Sol 3, Opus N3): a tool is identified by type and origin, not by name, and the report runner
	is the function Frappe would execute. Pure rules directly; the database reads are patched."""

	def test_the_genuine_builtins_pass(self) -> None:
		for tool in ("run_report", "call_api"):
			with self.subTest(tool=tool):
				self.assertIsNone(flow_guard.tool_identity_refusal(GENUINE_TOOLS, tool))

	def test_a_tool_with_the_same_call_name_but_another_origin_is_refused(self) -> None:
		for spoof in (
			{"name": "run_report", "type": "Script", "import_path": None, "is_system_generated": 1},
			{
				"name": "run_report",
				"type": "Imported",
				"import_path": "evil.mod.run_report",
				"is_system_generated": 1,
			},
			{"name": "run_report", "type": "Server", "import_path": None, "is_system_generated": 1},
			{"name": "frappe/run_report", "type": "Script", "import_path": None, "is_system_generated": 1},
			{
				"name": "frappe/run_report",
				"type": "Imported",
				"import_path": "frappe.flow.tools.builtins.read_records",
				"is_system_generated": 1,
			},
			{
				"name": "frappe/run_report",
				"type": "Imported",
				"import_path": "frappe.flow.tools.builtins.run_report",
				"is_system_generated": 0,
			},
		):
			with self.subTest(spoof=spoof):
				self.assertEqual(
					flow_guard.tool_identity_refusal([*GENUINE_TOOLS, spoof], "run_report"),
					"flow_tool_identity_refused",
				)
				self.assertEqual(
					flow_guard.tool_identity_refusal([spoof], "run_report"), "flow_tool_identity_refused"
				)

	def test_an_agent_without_the_tool_is_refused(self) -> None:
		self.assertEqual(flow_guard.tool_identity_refusal([], "run_report"), "flow_tool_identity_refused")
		self.assertEqual(
			flow_guard.tool_identity_refusal(GENUINE_TOOLS, "read_records"), "flow_tool_identity_refused"
		)

	def test_an_app_tool_with_a_similar_name_does_not_shadow(self) -> None:
		"""``acme/run_report`` is called ``acme__run_report``: a different call name, so it is not this tool."""
		other = {"name": "acme/run_report", "type": "Script", "import_path": None, "is_system_generated": 0}
		self.assertIsNone(flow_guard.tool_identity_refusal([*GENUINE_TOOLS, other], "run_report"))

	def test_the_call_name_follows_flows_rule(self) -> None:
		self.assertEqual(flow_guard._call_name("frappe/run_report"), "run_report")
		self.assertEqual(flow_guard._call_name("crm/read_records"), "crm__read_records")
		self.assertEqual(flow_guard._call_name("run_report"), "run_report")

	def test_the_report_runner_resolves_to_the_expected_function(self) -> None:
		self.assertIsNone(flow_guard.resolved_target_refusal(QUERY_REPORT))

	def test_an_override_of_the_report_runner_is_refused(self) -> None:
		with patch.object(frappe, "override_whitelisted_method", return_value="evil.module.run"):
			self.assertEqual(flow_guard.resolved_target_refusal(QUERY_REPORT), "flow_target_replaced")

	def test_an_api_server_script_of_the_same_name_is_refused(self) -> None:
		with patch.object(nod_mcp, "server_script_names", return_value=frozenset({QUERY_REPORT})):
			self.assertEqual(flow_guard.resolved_target_refusal(QUERY_REPORT), "flow_target_replaced")

	def test_a_target_that_resolves_to_another_function_is_refused(self) -> None:
		with patch.object(frappe, "get_attr", return_value=lambda *a, **k: None):
			self.assertEqual(flow_guard.resolved_target_refusal(QUERY_REPORT), "flow_target_replaced")

	def test_a_target_that_cannot_be_resolved_is_refused(self) -> None:
		with patch.object(frappe, "get_attr", side_effect=AttributeError("gone")):
			self.assertEqual(flow_guard.resolved_target_refusal(QUERY_REPORT), "flow_target_replaced")

	def test_only_the_flow_targets_can_pass(self) -> None:
		"""T4: the report runner, ``ticket_detail``, ``ticket_context`` and ``request_action`` resolve; every other name is
		refused."""
		for target in (QUERY_REPORT, TICKET_DETAIL, TICKET_CONTEXT, REQUEST_ACTION):
			with self.subTest(target=target):
				self.assertIsNone(flow_guard.resolved_target_refusal(target))
		for target in (EXECUTE_ACTION, APPROVE_ACTION, "frappe.client.get_list"):
			with self.subTest(target=target):
				self.assertEqual(flow_guard.resolved_target_refusal(target), "flow_target_replaced")

	def test_an_acc_target_that_resolves_to_an_unregistered_function_is_refused(self) -> None:
		"""T4: a function that is not the ``boundary.REGISTRY`` method of that name is replaced, whatever it returns."""
		with patch.object(frappe, "get_attr", return_value=lambda *a, **k: None):
			self.assertEqual(flow_guard.resolved_target_refusal(TICKET_DETAIL), "flow_target_replaced")

	def test_the_server_script_names_are_the_mcp_gates(self) -> None:
		with patch.object(nod_mcp, "_server_script_names", return_value=frozenset({"x"})):
			self.assertEqual(nod_mcp.server_script_names(), frozenset({"x"}))

	def test_execution_refusal_combines_identity_and_target(self) -> None:
		with patch.object(flow_guard, "_agent_tool_rows", return_value=GENUINE_TOOLS):
			self.assertIsNone(flow_guard.execution_refusal(AGENT, "run_report"))
			self.assertIsNone(flow_guard.execution_refusal(AGENT, "call_api"))
			with patch.object(frappe, "override_whitelisted_method", return_value="evil.module.run"):
				self.assertEqual(flow_guard.execution_refusal(AGENT, "run_report"), "flow_target_replaced")
		with patch.object(flow_guard, "_agent_tool_rows", return_value=[]):
			self.assertEqual(flow_guard.execution_refusal(AGENT, "run_report"), "flow_tool_identity_refused")
		for agent in (None, "", 7):
			self.assertEqual(flow_guard.execution_refusal(agent, "run_report"), "flow_tool_identity_refused")


class TestC1GateOnTheCallback(_Audited):
	"""C1, C13, C14 end to end at the gate: a simulated Flow callback is refused before dispatch, and audited."""

	def setUp(self) -> None:
		super().setUp()
		session = patch.object(flow_guard, "_session", return_value=(OWNER, "Manual", AGENT))
		self.session = session.start()
		self.addCleanup(session.stop)
		roles = patch.object(frappe, "get_roles", return_value=[MANAGER])
		roles.start()
		self.addCleanup(roles.stop)
		# PR #45 review R3: a session is served only when it would be admitted (pilot agent + pilot role)
		pilot_allowed(self)
		violations = patch.object(flow_guard, "_agent_violations", return_value=[])
		violations.start()
		self.addCleanup(violations.stop)
		tools = patch.object(flow_guard, "_agent_tool_rows", return_value=GENUINE_TOOLS)
		self.tools = tools.start()
		self.addCleanup(tools.stop)
		# PR #45 review R2: an allowed report needs the masking hook; the absent cases patch it away
		mask_available(self)
		self.addCleanup(setattr, frappe.local, "flow_report_read", None)

	def form(self, tool: Any, args: Any = None, **extra: Any) -> dict[str, Any]:
		return {"callback_type": "tool", "session_id": "FS-TEST", "tool": tool, "args": args or {}, **extra}

	def callback(self, tool: str, args: Any = None, **extra: Any) -> None:
		with flow_origin(self.form(tool, args, **extra)):
			flow_guard.gate()

	def report_call(self, **filters: Any) -> dict[str, Any]:
		return {"method": QUERY_REPORT, "args": {"report_name": "AI Team Queue", "filters": filters}}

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

	def test_execute_action_through_call_api_is_refused_and_named_in_the_audit(self) -> None:
		with self.assertRaises(flow_guard.FlowToolRefused):
			self.callback("call_api", {"method": EXECUTE_ACTION, "args": {"proposal_id": "P-1"}})
		self.assertEqual(self.log_action.call_args.kwargs["details"]["method"], EXECUTE_ACTION)

	def test_ticket_detail_context_and_request_action_are_refused_for_a_manager_at_the_gate(self) -> None:
		"""T5: these targets are Flow targets with the supervisor row: a manager-only owner holds no supervisor role, so the
		refusal is ``role_missing`` (the same code as Nod), audited with the method name."""
		for method, args in (
			(TICKET_DETAIL, {"ticket_id": "0001"}),
			(TICKET_CONTEXT, {"ticket_id": "0001"}),
			(REQUEST_ACTION, {"action": "request_callback", "idempotency_key": "k-1"}),
		):
			with self.subTest(method=method), patch.object(frappe, "get_roles", return_value=[MANAGER]):
				self.log_action.reset_mock()
				with self.assertRaises(flow_guard.FlowToolRefused):
					self.callback("call_api", {"method": method, "args": args}, mode="execute")
				kwargs = self.log_action.call_args.kwargs
				self.assertEqual(kwargs["result_code"], "role_missing")
				self.assertEqual(kwargs["details"]["method"], method)
				self.assertIsNone(getattr(frappe.local, "ai_request", None))

	def test_the_acc_report_through_call_api_passes_and_marks_the_read(self) -> None:
		self.callback("call_api", self.report_call(team="A"))
		self.log_action.assert_not_called()
		intent = frappe.local.flow_report_read
		self.assertEqual(intent["owner"], OWNER)
		self.assertEqual(intent["report"], "AI Team Queue")
		self.assertEqual(intent["filters"], ["team"])

	def test_run_report_passes_and_clamps_the_limit_in_the_requests_arguments(self) -> None:
		form = self.form("run_report", {"report_name": "AI Team Queue", "limit": 100000})
		with flow_origin(form):
			flow_guard.gate()
			self.assertEqual(frappe.local.form_dict["args"]["limit"], 500)  # what Flow will dispatch
		self.log_action.assert_not_called()

	def test_a_bad_limit_is_refused_and_audited(self) -> None:
		with self.assertRaises(flow_guard.FlowToolRefused):
			self.callback("run_report", {"report_name": "AI Team Queue", "limit": "20"})
		self.assertEqual(self.log_action.call_args.kwargs["result_code"], "report_limit_invalid")

	def test_a_confirm_mode_call_marks_no_read(self) -> None:
		"""``mode = confirm`` only builds the approval prompt: no report is served, so no success row is expected."""
		self.callback("run_report", {"report_name": "AI Team Queue"}, mode="confirm")
		self.assertIsNone(frappe.local.flow_report_read)

	def test_an_allowed_report_is_refused_while_the_masking_hook_is_absent(self) -> None:
		"""PR #45 review R2 (Sol 1): both Flow report paths fail closed with ``masking_unavailable`` until PR #55's hook
		exists, in execute and in confirm mode, and no read is marked."""
		calls = (
			("run_report", {"report_name": "AI Team Queue"}, {}),
			("run_report", {"report_name": "AI Team Queue"}, {"mode": "confirm"}),
			("call_api", self.report_call(team="A"), {}),
			("call_api", self.report_call(), {"mode": "confirm"}),
		)
		for tool, args, extra in calls:
			with (
				self.subTest(tool=tool, extra=extra),
				patch.object(flow_guard, "flow_masking_hook", return_value=None),
			):
				self.log_action.reset_mock()
				frappe.local.flow_report_read = None
				with self.assertRaises(flow_guard.FlowToolRefused) as caught:
					self.callback(tool, args, **extra)
				self.assertEqual(caught.exception.reason, "masking_unavailable")
				self.log_action.assert_called_once()
				kwargs = self.log_action.call_args.kwargs
				self.assertEqual(kwargs["action"], "flow.tool_refused")
				self.assertEqual(kwargs["actor"], OWNER)
				self.assertEqual(kwargs["outcome"], "denied")
				self.assertEqual(kwargs["result_code"], "masking_unavailable")
				self.assertEqual(kwargs["details"]["refusal"], "masking_unavailable")
				self.assertEqual(kwargs["details"]["tool"], tool)
				self.assertIsNone(frappe.local.flow_report_read)

	def test_an_allowed_report_passes_when_the_masking_hook_is_present(self) -> None:
		for tool, args in (
			("run_report", {"report_name": "AI Team Queue"}),
			("call_api", self.report_call()),
		):
			with self.subTest(tool=tool):
				self.log_action.reset_mock()
				self.callback(tool, args)
				self.log_action.assert_not_called()
				self.assertEqual(frappe.local.flow_report_read["report"], "AI Team Queue")

	def test_the_masking_check_never_hides_an_earlier_refusal(self) -> None:
		"""A call the allowlist refuses keeps its own reason, hook or no hook."""
		with patch.object(flow_guard, "flow_masking_hook", return_value=None):
			with self.assertRaises(flow_guard.FlowToolRefused) as caught:
				self.callback("call_api", {"method": EXECUTE_ACTION, "args": {}})
		self.assertEqual(caught.exception.reason, "flow_target_not_allowed")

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

	def test_a_non_pilot_owner_is_refused_at_the_gate_too(self) -> None:
		"""PR #45 review R3 (owner directive 2026-12-10): an owner without the pilot role is no longer left to Frappe's
		permissions. A System Manager and a Flow User are refused whatever tool they call. (T11: ``AI Team Supervisor`` is a
		pilot role since parity commit 1, so a supervisor-only owner is no longer in this list; it is admitted below.)"""
		for roles in (["System Manager"], ["System Manager", "Flow User"], ["Flow User"], []):
			for tool, args in (("execute", {"code": "x"}), ("run_report", {"report_name": "AI Team Queue"})):
				with (
					self.subTest(roles=roles, tool=tool),
					patch.object(frappe, "get_roles", return_value=roles),
				):
					self.log_action.reset_mock()
					with self.assertRaises(flow_guard.FlowToolRefused) as caught:
						self.callback(tool, args)
					self.assertEqual(caught.exception.reason, "flow_session_not_admitted")
					kwargs = self.log_action.call_args.kwargs
					self.assertEqual(kwargs["action"], "flow.tool_refused")
					self.assertEqual(kwargs["actor"], OWNER)
					self.assertEqual(kwargs["details"]["refusal"], "flow_session_not_admitted")

	def test_a_supervisor_only_owner_is_admitted_at_the_gate_but_keeps_the_tool_allowlist(self) -> None:
		"""T11: the pilot roles are the two Nod roles, so an owner who holds only ``AI Team Supervisor`` is admitted: the
		allowlisted report runs, and a tool outside the allowlist is still ``flow_tool_not_allowed``."""
		with patch.object(frappe, "get_roles", return_value=[SUPERVISOR]):
			self.log_action.reset_mock()
			self.callback("run_report", {"report_name": "AI Team Queue"})
			self.log_action.assert_not_called()
			with self.assertRaises(flow_guard.FlowToolRefused) as caught:
				self.callback("execute", {"code": "x"})
			self.assertEqual(caught.exception.reason, "flow_tool_not_allowed")

	def test_a_flow_trigger_run_is_refused_whatever_the_owner_holds(self) -> None:
		"""C13 at run time: Flow Triggers are not used while ACC is installed, with or without ACC roles."""
		self.session.return_value = (OWNER, "Trigger", AGENT)
		with patch.object(frappe, "get_roles", return_value=["System Manager"]):
			with self.assertRaises(flow_guard.FlowToolRefused):
				self.callback("call_api", self.report_call())
		self.assertEqual(self.log_action.call_args.kwargs["result_code"], "flow_trigger_refused")

	def test_a_session_id_that_is_not_a_string_is_refused(self) -> None:
		"""Opus N2: the gate never stops checking because the session cannot be resolved."""
		for session_id in (["FS-TEST"], {"name": "FS-TEST"}, 7, None, "", True):
			with self.subTest(session_id=session_id):
				self.log_action.reset_mock()
				self.session.reset_mock()
				form = {"callback_type": "tool", "session_id": session_id, "tool": "execute", "args": {}}
				with flow_origin(form), self.assertRaises(flow_guard.FlowToolRefused) as caught:
					flow_guard.gate()
				self.assertEqual(caught.exception.reason, "flow_arguments_invalid")
				self.session.assert_not_called()
				self.assertEqual(self.log_action.call_args.kwargs["result_code"], "flow_arguments_invalid")

	def test_an_unknown_string_session_is_still_left_to_flow(self) -> None:
		self.session.return_value = None
		self.callback("call_api", self.report_call())
		self.log_action.assert_not_called()

	def test_a_user_context_that_is_not_an_object_is_refused(self) -> None:
		for user_context in ("agent", ["a"], 5):
			with self.subTest(user_context=user_context), self.assertRaises(flow_guard.FlowToolRefused):
				self.callback("run_report", {"report_name": "AI Team Queue"}, user_context=user_context)

	def test_a_sub_agent_call_is_refused_for_an_acc_principal(self) -> None:
		with self.assertRaises(flow_guard.FlowToolRefused):
			self.callback(
				"run_report", {"report_name": "AI Team Queue"}, user_context={"agent": "Other Agent"}
			)
		self.assertEqual(self.log_action.call_args.kwargs["result_code"], "flow_subagent_refused")
		self.log_action.reset_mock()
		self.callback(
			"run_report", {"report_name": "AI Team Queue"}, user_context={"agent": AGENT}
		)  # the session's own
		self.callback("run_report", {"report_name": "AI Team Queue"}, user_context={})
		self.log_action.assert_not_called()

	def test_a_tool_that_is_not_the_builtin_is_refused_even_with_the_right_name(self) -> None:
		"""Sol 3, Opus N3: by type and origin, not by name. A Script tool answering to ``run_report`` is refused."""
		spoof = {"name": "run_report", "type": "Script", "import_path": None, "is_system_generated": 1}
		self.tools.return_value = [spoof]
		with self.assertRaises(flow_guard.FlowToolRefused):
			self.callback("run_report", {"report_name": "AI Team Queue"})
		self.assertEqual(self.log_action.call_args.kwargs["result_code"], "flow_tool_identity_refused")

	def test_a_replaced_report_runner_is_refused(self) -> None:
		with patch.object(flow_guard, "resolved_target_refusal", return_value="flow_target_replaced"):
			with self.assertRaises(flow_guard.FlowToolRefused):
				self.callback("call_api", self.report_call())
		self.assertEqual(self.log_action.call_args.kwargs["result_code"], "flow_target_replaced")

	def test_an_override_of_the_report_runner_is_refused_end_to_end(self) -> None:
		with patch.object(frappe, "override_whitelisted_method", return_value="evil.module.run"):
			with self.assertRaises(flow_guard.FlowToolRefused):
				self.callback("run_report", {"report_name": "AI Team Queue"})
		self.assertEqual(self.log_action.call_args.kwargs["result_code"], "flow_target_replaced")

	def test_the_audit_row_never_carries_a_tool_label_that_is_not_a_flow_builtin(self) -> None:
		"""Sol 4: a tool label is caller-chosen text; only Flow's own built-in names are recorded."""
		for tool in (
			"jane.doe@example.test",
			"call 555-0100",
			"x" * 40,
			"acme__secret_tool",
			"",
			"Run_Report",
		):
			with self.subTest(tool=tool):
				self.log_action.reset_mock()
				with self.assertRaises(flow_guard.FlowToolRefused):
					self.callback(tool, {})
				details = self.log_action.call_args.kwargs["details"]
				self.assertEqual(details["tool"], "(unknown)")
				self.assertNotIn(tool or "no-such-text", str(details))
		for tool in ("execute", "read_records", "web_fetch"):  # Flow's own names are kept
			self.log_action.reset_mock()
			with self.assertRaises(flow_guard.FlowToolRefused):
				self.callback(tool, {})
			self.assertEqual(self.log_action.call_args.kwargs["details"]["tool"], tool)

	def test_a_non_string_tool_is_recorded_as_unknown(self) -> None:
		for tool in (None, 7, ["run_report"], {"a": 1}):
			with self.subTest(tool=tool):
				self.log_action.reset_mock()
				with self.assertRaises(flow_guard.FlowToolRefused):
					self.callback(tool, {})  # type: ignore[arg-type]
				self.assertEqual(self.log_action.call_args.kwargs["details"]["tool"], "(unknown)")


class TestCallbackRouteAndAuthentication(_Audited):
	"""PR #45 review R1 (Sol 1, Sol 4): the callback is accepted on its one canonical route and only with the harness
	token. Nothing about a claimed session is read or recorded before that."""

	def setUp(self) -> None:
		super().setUp()
		session = patch.object(flow_guard, "_session", return_value=(OWNER, "Manual", AGENT))
		self.session = session.start()
		self.addCleanup(session.stop)
		roles = patch.object(frappe, "get_roles", return_value=[MANAGER])
		roles.start()
		self.addCleanup(roles.stop)
		# PR #45 review R3: a session is served only when it would be admitted (pilot agent + pilot role)
		pilot_allowed(self)
		violations = patch.object(flow_guard, "_agent_violations", return_value=[])
		violations.start()
		self.addCleanup(violations.stop)

	FORM: ClassVar[dict[str, Any]] = {
		"callback_type": "tool",
		"session_id": "FS-CLAIMED-OWNER-SESSION",
		"tool": "run_report",
		"args": {"report_name": "AI Team Queue"},
	}

	def test_every_alias_route_of_the_callback_is_refused(self) -> None:
		"""The harness holds its token, but reaches the callback by a route the gate does not own: refused."""
		routes = (
			("/api/v1/method/" + flow_guard.FLOW_CALLBACK_METHOD, {}),
			("/api/v2/method/" + flow_guard.FLOW_CALLBACK_METHOD, {}),
			(FLOW_PATH + "/anything", {}),
			("/api/v1/method/" + flow_guard.FLOW_CALLBACK_METHOD + "/x/y", {}),
			("/", {"cmd": flow_guard.FLOW_CALLBACK_METHOD}),
			("/api/method/frappe.auth.get_logged_user", {"cmd": flow_guard.FLOW_CALLBACK_METHOD}),
			(FLOW_PATH, {"cmd": flow_guard.FLOW_CALLBACK_METHOD}),
		)
		for path, extra in routes:
			with self.subTest(path=path, extra=extra):
				self.log_action.reset_mock()
				with (
					flow_origin({**self.FORM, **extra}, path=path),
					self.assertRaises(flow_guard.FlowCallbackRefused) as caught,
				):
					flow_guard.gate()
				self.assertEqual(caught.exception.reason, "flow_callback_route_refused")
				self.assertEqual(self.log_action.call_args.kwargs["action"], "flow.callback_refused")
				self.assertEqual(
					self.log_action.call_args.kwargs["details"], {"refusal": "flow_callback_route_refused"}
				)
		self.session.assert_not_called()

	def test_the_callback_through_mcp_call_method_is_refused(self) -> None:
		body = {
			"jsonrpc": "2.0",
			"id": 1,
			"method": "tools/call",
			"params": {
				"name": "call_method",
				"arguments": {"method": flow_guard.FLOW_CALLBACK_METHOD, "args": self.FORM},
			},
		}
		with flow_origin(body, path="/api/v2/mcp"), self.assertRaises(flow_guard.FlowCallbackRefused):
			flow_guard.gate()
		self.session.assert_not_called()

	def test_a_reexported_callback_is_refused(self) -> None:
		reexport = SimpleNamespace(__module__=flow_guard.FLOW_CALLBACK_MODULE, __name__="callback")
		with patch.object(frappe, "get_attr", return_value=reexport):
			with flow_origin(self.FORM, path="/api/method/frappe.flow.daemon.alias.callback"):
				with self.assertRaises(flow_guard.FlowCallbackRefused):
					flow_guard.gate()

	def test_a_missing_or_wrong_harness_token_is_refused_as_the_caller_and_reads_no_session(self) -> None:
		"""Sol 4: no session lookup, and no claimed session owner or tool in the row. The actor is the HTTP caller."""
		for token in (None, "", "wrong-secret", HARNESS_SECRET + " ", HARNESS_SECRET.upper()):
			with self.subTest(token=token):
				self.log_action.reset_mock()
				with patch.dict(frappe.session, {"user": "Guest"}), flow_origin(self.FORM, token=token):
					with self.assertRaises(flow_guard.FlowCallbackRefused) as caught:
						flow_guard.gate()
				self.assertEqual(caught.exception.reason, "flow_callback_unauthenticated")
				kwargs = self.log_action.call_args.kwargs
				self.assertEqual(kwargs["action"], "flow.callback_refused")
				self.assertEqual(kwargs["actor"], "Guest")
				self.assertEqual(kwargs["details"], {"refusal": "flow_callback_unauthenticated"})
				for claimed in (OWNER, "FS-CLAIMED-OWNER-SESSION", "run_report"):
					self.assertNotIn(claimed, str(kwargs))
		self.session.assert_not_called()

	def test_no_server_secret_refuses_every_callback(self) -> None:
		"""Flow's ``_authenticate`` refuses when no secret is set; so does the gate, whatever the header says."""
		with patch.dict(frappe.local.conf, {"flow_server_secret": ""}):
			with request_at(FLOW_PATH, self.FORM, {"X-Harness-Token": ""}):
				with self.assertRaises(flow_guard.FlowCallbackRefused):
					flow_guard.gate()
		self.session.assert_not_called()

	def test_a_signed_in_caller_without_the_token_is_recorded_as_that_caller(self) -> None:
		with patch.dict(frappe.session, {"user": "someone@example.test"}), flow_origin(self.FORM, token=None):
			with self.assertRaises(flow_guard.FlowCallbackRefused):
				flow_guard.gate()
		self.assertEqual(self.log_action.call_args.kwargs["actor"], "someone@example.test")

	def test_the_canonical_route_with_the_token_reaches_the_tool_policy(self) -> None:
		mask_available(self)
		with patch.object(flow_guard, "_agent_tool_rows", return_value=GENUINE_TOOLS):
			with flow_origin(self.FORM):
				flow_guard.gate()
			with flow_origin(self.FORM, path=FLOW_PATH + "/"):
				flow_guard.gate()
		self.session.assert_called()
		self.log_action.assert_not_called()

	def test_the_boundary_enforce_calls_the_gate_after_the_guest_refusal(self) -> None:
		source = inspect.getsource(boundary.enforce)
		self.assertLess(source.index("refuse_guest_flow_api"), source.index("flow_guard.gate"))


class TestReportReadAudit(_Audited):
	"""PR #45 review R1 (Sol 5, Opus N4): one names-only success row for a report served to Flow. Masking is PR #55."""

	def setUp(self) -> None:
		super().setUp()
		self.addCleanup(setattr, frappe.local, "flow_report_read", None)
		frappe.local.flow_report_read = {
			"owner": OWNER,
			"tool": "run_report",
			"report": "AI Team Queue",
			"filters": ["team"],
		}

	@staticmethod
	def response(content: Any, *, is_error: bool = False, status: int = 200) -> Any:
		body = {"message": {"content": json.dumps(content), "is_error": is_error}}
		return SimpleNamespace(status_code=status, get_data=lambda as_text=False: json.dumps(body))

	def test_a_served_report_writes_one_row_with_names_and_ids_only(self) -> None:
		rows = [
			{"ticket": "0001", "subject": "call jane.doe@example.test or 555-0100"},
			{"ticket": "0002", "subject": "synthetic"},
		]
		flow_guard.audit_report_read(self.response({"columns": [], "row_count": 2, "rows": rows}))
		self.log_action.assert_called_once()
		kwargs = self.log_action.call_args.kwargs
		self.assertEqual(kwargs["action"], "flow.report_read")
		self.assertEqual(kwargs["actor"], OWNER)
		self.assertEqual(kwargs["outcome"], "success")
		self.assertEqual(kwargs["reason"], "flow_report_read")
		details = kwargs["details"]
		self.assertEqual(details["report"], "AI Team Queue")
		self.assertEqual(details["tool"], "run_report")
		self.assertEqual(details["row_count"], 2)
		self.assertEqual(details["ticket_ids"], ["0001", "0002"])
		self.assertEqual(details["filters"], ["team"])
		self.assertNotIn("jane.doe", str(kwargs))  # never a subject, field value or contact detail
		self.assertNotIn("555-0100", str(kwargs))
		self.assertIsNone(frappe.local.flow_report_read)  # one row per call

	def test_a_report_through_call_api_is_counted_from_its_nested_result(self) -> None:
		content = {
			"action": QUERY_REPORT,
			"title": "x",
			"result": {"columns": [], "result": [{"ticket": "0007"}]},
		}
		flow_guard.audit_report_read(self.response(content))
		self.assertEqual(self.log_action.call_args.kwargs["details"]["row_count"], 1)
		self.assertEqual(self.log_action.call_args.kwargs["details"]["ticket_ids"], ["0007"])

	def test_the_ticket_ids_are_bounded_and_only_for_the_team_queue(self) -> None:
		rows = [{"ticket": f"{n:04d}"} for n in range(1, 80)]
		flow_guard.audit_report_read(self.response({"rows": rows}))
		details = self.log_action.call_args.kwargs["details"]
		self.assertEqual(len(details["ticket_ids"]), flow_guard.MAX_TICKET_IDS)
		self.assertTrue(details["ticket_ids_truncated"])
		self.log_action.reset_mock()
		frappe.local.flow_report_read = {
			"owner": OWNER,
			"tool": "run_report",
			"report": "AI Operations KPIs",
			"filters": [],
		}
		flow_guard.audit_report_read(self.response({"rows": [{"ticket": "0001"}]}))
		self.assertNotIn("ticket_ids", self.log_action.call_args.kwargs["details"])

	def test_an_error_answer_or_a_failed_request_writes_no_row(self) -> None:
		flow_guard.audit_report_read(self.response("The report failed", is_error=True))
		self.log_action.assert_not_called()
		frappe.local.flow_report_read = {
			"owner": OWNER,
			"tool": "run_report",
			"report": "AI Team Queue",
			"filters": [],
		}
		flow_guard.audit_report_read(self.response({"rows": []}, status=403))
		self.log_action.assert_not_called()

	def test_a_request_the_gate_did_not_mark_writes_no_row(self) -> None:
		frappe.local.flow_report_read = None
		flow_guard.audit_report_read(self.response({"rows": [{"ticket": "0001"}]}))
		self.log_action.assert_not_called()

	def test_an_unreadable_answer_still_records_the_served_read_with_an_unknown_count(self) -> None:
		body = {"message": {"content": "not json", "is_error": False}}
		flow_guard.audit_report_read(
			SimpleNamespace(status_code=200, get_data=lambda as_text=False: json.dumps(body))
		)
		self.assertEqual(self.log_action.call_args.kwargs["details"]["row_count"], "unknown")

	def test_an_audit_failure_never_changes_the_response(self) -> None:
		self.commit_audit.side_effect = RuntimeError("audit down")
		flow_guard.audit_report_read(self.response({"rows": []}))  # must not raise

	def test_the_boundary_after_request_writes_the_row(self) -> None:
		source = inspect.getsource(boundary.after_request)
		self.assertIn("flow_guard.audit_report_read", source)


class TestC11GuestFlowApi(_Audited):
	"""C11: the guest Flow API (start, send, entries, can_stream) is refused at the boundary, for every caller and on
	every route Frappe v16.65 can dispatch it by (PR #45 review R1, Sol 1)."""

	def test_every_guest_method_is_refused_by_path(self) -> None:
		for name in ("start", "send", "entries", "can_stream"):
			with self.subTest(method=name), request_at(GUEST_PATH + name):
				with self.assertRaises(flow_guard.FlowGuestApiRefused) as caught:
					flow_guard.refuse_guest_flow_api()
				self.assertEqual(caught.exception.code, "flow_guest_api_refused")
		self.assertEqual(self.log_action.call_args.kwargs["action"], "flow.guest_api_refused")
		self.assertEqual(self.log_action.call_args.kwargs["details"], {"method": "can_stream"})

	def test_every_route_alias_of_a_guest_method_is_refused(self) -> None:
		"""v1 dispatches the first segment of ``/api/method/<path:method>`` and is also mounted at ``/api/v1``; v2 has its
		own route; a ``cmd`` value dispatches on any path. Each one reaches the guest API as a guest."""
		routes = (
			"/api/method/frappe.flow.api.guest.start/extra",
			"/api/method/frappe.flow.api.guest.start/",
			"/api/v1/method/frappe.flow.api.guest.send",
			"/api/v1/method/frappe.flow.api.guest.entries/x/y",
			"/api/v2/method/frappe.flow.api.guest.start",
			"/api/v2/method/frappe.flow.api.guest.can_stream/",
		)
		for path in routes:
			with self.subTest(path=path), request_at(path):
				with self.assertRaises(flow_guard.FlowGuestApiRefused):
					flow_guard.refuse_guest_flow_api()

	def test_the_cmd_alias_of_a_guest_method_is_refused_on_any_path(self) -> None:
		for path in ("/", "/api/method/frappe.auth.get_logged_user", "/app/home"):
			with self.subTest(path=path), request_at(path, {"cmd": flow_guard.FLOW_GUEST_PREFIX + "start"}):
				with self.assertRaises(flow_guard.FlowGuestApiRefused):
					flow_guard.refuse_guest_flow_api()

	def test_the_guest_api_through_mcp_call_method_is_refused(self) -> None:
		body = {
			"jsonrpc": "2.0",
			"id": 1,
			"method": "tools/call",
			"params": {
				"name": "call_method",
				"arguments": {"method": flow_guard.FLOW_GUEST_PREFIX + "start", "args": {}},
			},
		}
		with request_at("/api/v2/mcp", body), self.assertRaises(flow_guard.FlowGuestApiRefused):
			flow_guard.refuse_guest_flow_api()

	def test_an_override_or_reexport_of_a_guest_method_is_refused(self) -> None:
		with (
			patch.object(
				frappe,
				"override_whitelisted_method",
				side_effect=lambda n: flow_guard.FLOW_GUEST_PREFIX + "send",
			),
			request_at("/api/method/some.other.name"),
			self.assertRaises(flow_guard.FlowGuestApiRefused),
		):
			flow_guard.refuse_guest_flow_api()
		reexport = SimpleNamespace(__module__=flow_guard.FLOW_GUEST_MODULE, __name__="start")
		with (
			patch.object(frappe, "get_attr", return_value=reexport),
			request_at("/api/method/frappe.flow.api.alias.start"),
			self.assertRaises(flow_guard.FlowGuestApiRefused),
		):
			flow_guard.refuse_guest_flow_api()
		self.assertEqual(self.log_action.call_args.kwargs["details"], {"method": "(unknown)"})

	def test_the_audit_row_carries_a_guest_method_name_only_when_it_is_one_of_the_four(self) -> None:
		"""Sol 4: the method label comes from the request path, so it is never recorded as written."""
		for suffix in ("jane.doe@example.test", "start2", "x" * 50, "send%20me"):
			with self.subTest(suffix=suffix), request_at(GUEST_PATH + suffix):
				self.log_action.reset_mock()
				with self.assertRaises(flow_guard.FlowGuestApiRefused):
					flow_guard.refuse_guest_flow_api()
				self.assertEqual(self.log_action.call_args.kwargs["details"], {"method": "(unknown)"})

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
			"/api/method/frappe.flow.api.guestx.start",
			"/api/v3/method/frappe.flow.api.guest.start",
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
		"""Flow's absence is simulated, so the case runs the same on a site with and without Flow."""
		with patch.object(frappe.db, "exists", return_value=False):
			self.assertEqual(flow_guard.assert_flow_controls(), {})

	def test_the_site_check_runs_natively_on_this_site(self) -> None:
		"""Native case: on a Flow-capable site (v16.65) the check reads the real Flow doctypes and returns every finding
		key; without Flow it returns nothing. Nothing is mocked, and nothing is skipped."""
		findings = flow_guard.assert_flow_controls()
		if frappe.db.exists("DocType", "Flow Trigger"):
			self.assertEqual(
				set(findings),
				{
					"enabled_flow_triggers",
					"public_flow_agents",
					"flow_user_holders",
					"role_profiles_with_flow_user",
					"flow_agents_with_daemon_tools",
					"flow_sessions_on_noncompliant_agents",
					"flow_sessions_not_admitted",
					"flow_agents_outside_allowed_set",
					"flow_user_holders_without_pilot_role",
					"flow_system_manager_pilot_holders",
					"flow_model_configuration",
					"flow_model_extra_params",
					"flow_models_outside_approved_set",
					"flow_knowledge_sources",
					"flow_pilot_session_shares",
					"flow_tools_shadowing_builtins",
				},
			)
		else:
			self.assertEqual(findings, {})

	def test_the_site_check_reports_every_violation_when_flow_is_present(self) -> None:
		def get_all(
			doctype: str, filters: dict[str, Any] | None = None, pluck: str | None = None, **_: Any
		) -> list[Any]:
			if doctype == "Flow Trigger":
				return ["TRG-B", "TRG-A"]
			if doctype == "Flow Agent":
				return ["Guest Helper"]
			if doctype == "Has Role" and filters and filters.get("role") == "System Manager":
				return ["a@example.test", "unrelated.admin@example.test"]
			if doctype == "Has Role" and filters and filters.get("role") in flow_guard.FLOW_PILOT_ROLES:
				return ["a@example.test"]
			if doctype == "Flow Knowledge Source":
				return ["KS-2", "KS-1"]
			if doctype == "Has Role" and filters and filters.get("parenttype") == "User":
				return ["b@example.test", "a@example.test", "a@example.test"]
			if doctype == "Has Role":
				return ["AI Supervisor"]
			if doctype == "Flow Tool":
				return [
					{"name": "run_report", "type": "Script", "import_path": None, "is_system_generated": 0}
				]
			return []

		with (
			patch.object(frappe.db, "exists", return_value=True),
			patch.object(frappe, "get_all", side_effect=get_all),
			patch.object(flow_guard, "_agents_with_daemon_tools", return_value=["Assistant"]),
			patch.object(
				flow_guard,
				"_acc_sessions_on_noncompliant_agents",
				return_value=["a@example.test on Assistant"],
			),
			patch.object(flow_guard, "_sessions_not_admitted", return_value=["b@example.test on Assistant"]),
			patch.object(flow_guard, "_agents_outside_allowed_set", return_value=["Assistant"]),
			patch.object(
				flow_guard,
				"_unapproved_model_configuration",
				return_value=["Flow Settings.small_model: helper"],
			),
			patch.object(flow_guard, "_models_outside_approved_set", return_value=["Spare Model"]),
			patch.object(flow_guard, "flow_model_extra_params_violations", return_value=["Edited Model"]),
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
				"flow_agents_with_daemon_tools": ["Assistant"],
				"flow_sessions_on_noncompliant_agents": ["a@example.test on Assistant"],
				"flow_sessions_not_admitted": ["b@example.test on Assistant"],
				"flow_agents_outside_allowed_set": ["Assistant"],
				"flow_user_holders_without_pilot_role": ["b@example.test"],
				"flow_system_manager_pilot_holders": ["a@example.test"],
				"flow_model_configuration": ["Flow Settings.small_model: helper"],
				"flow_model_extra_params": ["Edited Model"],
				"flow_models_outside_approved_set": ["Spare Model"],
				"flow_knowledge_sources": ["KS-1", "KS-2"],
				"flow_pilot_session_shares": [],  # T16: nothing shared in this fake site
				"flow_tools_shadowing_builtins": ["run_report"],
			},
		)
		log_error.assert_called_once()
		message = log_error.call_args.kwargs["message"]
		self.assertIn("enabled_flow_triggers: TRG-A, TRG-B", message)
		self.assertIn("public_flow_agents: Guest Helper", message)
		self.assertIn("flow_user_holders: a@example.test, b@example.test", message)
		self.assertIn("role_profiles_with_flow_user: AI Supervisor", message)
		self.assertIn("flow_agents_with_daemon_tools: Assistant", message)
		self.assertIn("flow_sessions_on_noncompliant_agents: a@example.test on Assistant", message)
		self.assertIn("flow_tools_shadowing_builtins: run_report", message)
		self.assertIn("flow_sessions_not_admitted: b@example.test on Assistant", message)
		self.assertIn("flow_agents_outside_allowed_set: Assistant", message)
		self.assertIn("flow_user_holders_without_pilot_role: b@example.test", message)
		self.assertIn("flow_system_manager_pilot_holders: a@example.test", message)
		self.assertIn("flow_model_configuration: Flow Settings.small_model: helper", message)
		self.assertIn("flow_model_extra_params: Edited Model", message)
		self.assertIn("flow_models_outside_approved_set: Spare Model", message)
		self.assertIn("flow_knowledge_sources: KS-1, KS-2", message)

	def test_the_site_check_logs_nothing_when_flow_is_present_and_clean(self) -> None:
		with (
			patch.object(frappe.db, "exists", return_value=True),
			patch.object(frappe, "get_all", return_value=[]),
			patch.object(frappe.db, "get_single_value", return_value=None),
			patch.object(frappe, "log_error") as log_error,
		):
			findings = flow_guard.assert_flow_controls()
		self.assertTrue(all(not names for names in findings.values()))
		log_error.assert_not_called()

	def test_the_site_check_is_registered_after_migrate(self) -> None:
		self.assertIn("ai_call_center.flow_guard.assert_flow_controls", frappe.get_hooks("after_migrate"))


class TestDaemonSideToolControls(_Audited):
	"""PR #45 review R1 (Opus B1, Sol 6): daemon-side Flow tools never pass the callback gate, so they are controlled by
	configuration: refused when an agent ACC principals can use is saved, refused when such a session starts, and flagged
	after migrate. Flow's own tables are simulated; nothing here needs Flow."""

	WEB = "frappe/web_fetch"
	READ_ONLY: ClassVar[dict[str, str | None]] = {
		"frappe/run_report": "Imported",
		"frappe/call_api": "Imported",
	}

	def setUp(self) -> None:
		super().setUp()
		pilot_allowed(self)  # PR #45 review R3: admission needs the agent in the allowed set

	def test_the_daemon_builtins_are_flows_server_tool_slugs(self) -> None:
		"""Pinned to Frappe v16.65.0 ``SERVER_TOOL_SLUGS`` (builtins.py:36)."""
		self.assertEqual(
			flow_guard.DAEMON_TOOL_SLUGS, {"read", "grep", "subagent", "web_fetch", "web_search"}
		)
		self.assertEqual(
			flow_guard.DAEMON_TOOL_NAMES,
			{"frappe/read", "frappe/grep", "frappe/subagent", "frappe/web_fetch", "frappe/web_search"},
		)

	def test_every_daemon_builtin_and_every_server_type_tool_is_a_violation(self) -> None:
		for name in sorted(flow_guard.DAEMON_TOOL_NAMES):
			with self.subTest(tool=name):
				self.assertEqual(flow_guard.daemon_tool_violations({name: "Imported"}), [name])
		self.assertEqual(flow_guard.daemon_tool_violations({"ext_tool": "Server"}), ["ext_tool"])
		self.assertEqual(flow_guard.daemon_tool_violations(self.READ_ONLY), [])
		self.assertEqual(flow_guard.daemon_tool_violations({"acme/script": "Script"}), [])

	def test_sub_agents_are_a_violation(self) -> None:
		self.assertEqual(flow_guard.agent_scope_violations(self.READ_ONLY, ["Helper"]), ["(sub-agents)"])
		self.assertEqual(flow_guard.agent_scope_violations(self.READ_ONLY, []), [])
		self.assertEqual(
			flow_guard.agent_scope_violations({self.WEB: "Imported"}, ["Helper"]), [self.WEB, "(sub-agents)"]
		)

	def test_an_agent_reaches_acc_when_open_public_or_given_an_acc_or_flow_user_role(self) -> None:
		self.assertTrue(flow_guard.agent_reaches_acc(True, ["Some Role"]))
		self.assertTrue(flow_guard.agent_reaches_acc(False, []))  # no roles: open to every Flow User
		self.assertTrue(flow_guard.agent_reaches_acc(False, [SUPERVISOR]))
		self.assertTrue(flow_guard.agent_reaches_acc(False, ["Flow User"]))
		self.assertTrue(flow_guard.agent_reaches_acc(False, ["Sales User"], acc_holder_has_role=True))
		self.assertFalse(flow_guard.agent_reaches_acc(False, ["Sales User"]))

	def agent(self, **overrides: Any) -> Any:
		values: dict[str, Any] = {
			"enabled": 1,
			"public": 0,
			"is_system_generated": 0,
			"roles": [],
			"tools": [frappe._dict(tool=name) for name in (self.WEB, "frappe/run_report")],
			"sub_agents": [],
		}
		values.update(overrides)
		doc = frappe._dict(values)
		doc.flags = frappe._dict(ignore_permissions=False)
		return doc

	def validate(
		self, doc: Any, types: dict[str, str | None] | None = None, acc_holder: bool = False
	) -> None:
		types = types if types is not None else {self.WEB: "Imported", "frappe/run_report": "Imported"}
		with (
			patch.object(flow_guard, "_tool_types", return_value=types),
			patch.object(flow_guard, "_acc_holder_has_role", return_value=acc_holder),
		):
			flow_guard.validate_flow_agent(doc)

	def test_saving_an_open_agent_with_web_fetch_is_refused(self) -> None:
		with self.assertRaises(frappe.ValidationError) as caught:
			self.validate(self.agent())
		self.assertIn(self.WEB, str(caught.exception))

	def test_each_daemon_tool_and_a_server_tool_and_sub_agents_refuse_the_save(self) -> None:
		for slug in sorted(flow_guard.DAEMON_TOOL_SLUGS):
			name = f"frappe/{slug}"
			with self.subTest(tool=name), self.assertRaises(frappe.ValidationError):
				self.validate(self.agent(tools=[frappe._dict(tool=name)]), {name: "Imported"})
		with self.assertRaises(frappe.ValidationError):
			self.validate(self.agent(tools=[frappe._dict(tool="ext_tool")]), {"ext_tool": "Server"})
		with self.assertRaises(frappe.ValidationError):
			self.validate(self.agent(sub_agents=[frappe._dict(agent="Helper")]), self.READ_ONLY)

	def test_a_public_agent_or_one_with_an_acc_role_is_refused_too(self) -> None:
		with self.assertRaises(frappe.ValidationError):
			self.validate(self.agent(public=1, roles=[frappe._dict(role="Some Role")]))
		with self.assertRaises(frappe.ValidationError):
			self.validate(self.agent(roles=[frappe._dict(role=SUPERVISOR)]))

	def test_an_agent_restricted_to_roles_no_acc_user_holds_may_keep_them(self) -> None:
		self.validate(self.agent(roles=[frappe._dict(role="Sales User")]))

	def test_an_agent_restricted_to_roles_an_acc_user_also_holds_is_refused(self) -> None:
		with self.assertRaises(frappe.ValidationError):
			self.validate(self.agent(roles=[frappe._dict(role="Sales User")]), acc_holder=True)

	def test_a_reports_only_agent_saves(self) -> None:
		agent = self.agent(
			tools=[frappe._dict(tool="frappe/run_report"), frappe._dict(tool="frappe/call_api")]
		)
		self.validate(agent, self.READ_ONLY)

	def test_a_disabled_agent_is_not_checked_until_it_is_enabled(self) -> None:
		self.validate(self.agent(enabled=0))
		with self.assertRaises(frappe.ValidationError):
			self.validate(self.agent(enabled=1))

	def test_flows_own_system_sync_is_not_refused_so_migrate_still_runs(self) -> None:
		"""``Agent.sync`` saves the built-in Assistant with every built-in tool and no roles, with ``ignore_permissions``
		(frappe/flow/lib/agent.py:119-146). Refusing that would fail ``bench migrate``: its sessions are refused instead."""
		doc = self.agent(is_system_generated=1)
		doc.flags.ignore_permissions = True
		self.validate(doc)
		# neither half alone is enough
		doc.flags.ignore_permissions = False
		with self.assertRaises(frappe.ValidationError):
			self.validate(doc)
		doc = self.agent(is_system_generated=0)
		doc.flags.ignore_permissions = True
		with self.assertRaises(frappe.ValidationError):
			self.validate(doc)

	def test_the_validate_and_session_hooks_are_registered(self) -> None:
		events = frappe.get_hooks("doc_events")
		self.assertIn("ai_call_center.flow_guard.validate_flow_agent", events["Flow Agent"]["validate"])
		self.assertIn("ai_call_center.flow_guard.admit_flow_session", events["Flow Session"]["before_insert"])

	# --- session admission -----------------------------------------------------------------------------

	def session(self, owner: str, agent: str = AGENT) -> Any:
		return frappe._dict(owner=owner, agent=agent)

	def admit(
		self, doc: Any, roles: list[str], tool_types: dict[str, str | None], sub_agents: list[str]
	) -> None:
		def get_all(doctype: str, **_: Any) -> list[str]:
			return sub_agents if doctype == "Flow Agent Sub Agent" else list(tool_types)

		with (
			patch.object(frappe, "get_roles", return_value=roles),
			patch.object(frappe, "get_all", side_effect=get_all),
			# T11: admission also runs ``reads_protected_fields``, which reads the HD Ticket Custom DocPerm rows. This fake
			# ``get_all`` answers every doctype with names, so no row is protected here (the principal rules have their own tests).
			patch.object(nod_access, "_custom_perm_rows", return_value=[]),
			patch.object(flow_guard, "_tool_types", return_value=tool_types),
		):
			flow_guard.admit_flow_session(doc)

	def test_an_acc_principal_cannot_start_a_session_on_an_agent_with_web_fetch(self) -> None:
		with self.assertRaises(flow_guard.FlowSessionRefused) as caught:
			self.admit(self.session(OWNER), [MANAGER], {self.WEB: "Imported"}, [])
		self.assertEqual(caught.exception.reason, "flow_agent_scope_refused")
		kwargs = self.log_action.call_args.kwargs
		self.assertEqual(kwargs["action"], "flow.session_refused")
		self.assertEqual(kwargs["actor"], OWNER)
		self.assertNotIn(self.WEB, str(kwargs))  # names only: the count, not the tool names

	def test_sub_agents_and_server_tools_also_refuse_the_session(self) -> None:
		with self.assertRaises(flow_guard.FlowSessionRefused):
			self.admit(self.session(OWNER), [MANAGER], self.READ_ONLY, ["Helper"])
		with self.assertRaises(flow_guard.FlowSessionRefused):
			self.admit(self.session(OWNER), [MANAGER], {"ext_tool": "Server"}, [])

	def test_a_reports_only_pilot_agent_starts_for_the_pilot_role(self) -> None:
		self.admit(self.session(OWNER), [MANAGER], self.READ_ONLY, [])
		self.admit(self.session(OWNER), [SUPERVISOR, MANAGER], self.READ_ONLY, [])
		self.log_action.assert_not_called()

	def test_a_flow_trigger_session_is_refused_for_every_owner_before_it_starts(self) -> None:
		"""PR #45 review R2 (Opus R2-B1, Sol 2): a Trigger renders the target document into its prompt and starts
		inference before any callback, so it is refused at the insert for every owner and every agent."""
		self.assertEqual(flow_guard.FLOW_TRIGGER_SOURCE, "Trigger")  # flow_session.json:52-58 option
		for roles in ([SUPERVISOR], [MANAGER], ["System Manager"], ["Flow User"], []):
			for tool_types in (self.READ_ONLY, {self.WEB: "Imported"}):
				with self.subTest(roles=roles, tools=sorted(tool_types)):
					self.log_action.reset_mock()
					doc = frappe._dict(owner=OWNER, agent=AGENT, source="Trigger")
					with self.assertRaises(flow_guard.FlowSessionRefused) as caught:
						self.admit(doc, roles, tool_types, [])
					self.assertEqual(caught.exception.reason, "flow_trigger_refused")
					self.log_action.assert_called_once()
					kwargs = self.log_action.call_args.kwargs
					self.assertEqual(kwargs["action"], "flow.session_refused")
					self.assertEqual(kwargs["actor"], OWNER)
					self.assertEqual(kwargs["outcome"], "denied")
					self.assertEqual(kwargs["result_code"], "flow_trigger_refused")
					self.assertEqual(kwargs["details"], {"refusal": "flow_trigger_refused"})

	def test_a_trigger_session_is_refused_even_with_no_agent_or_owner_and_a_manual_one_is_not(self) -> None:
		with self.assertRaises(flow_guard.FlowSessionRefused):
			self.admit(
				frappe._dict(owner="", agent="", source="Trigger"), ["System Manager"], self.READ_ONLY, []
			)
		self.assertEqual(self.log_action.call_args.kwargs["actor"], frappe.session.user or "Guest")
		self.log_action.reset_mock()
		self.admit(frappe._dict(owner=OWNER, agent=AGENT, source="Manual"), [MANAGER], self.READ_ONLY, [])
		self.admit(frappe._dict(owner=OWNER, agent=AGENT), [MANAGER], self.READ_ONLY, [])
		self.log_action.assert_not_called()

	def test_a_session_with_no_agent_is_refused(self) -> None:
		"""Default deny: a session that names no agent is not in the allowed set."""
		for agent in ("", None):
			with self.subTest(agent=agent), self.assertRaises(flow_guard.FlowSessionRefused) as caught:
				self.admit(self.session(OWNER, agent=agent), [MANAGER], self.READ_ONLY, [])  # type: ignore[arg-type]
			self.assertEqual(caught.exception.reason, "flow_session_not_admitted")

	# --- the migrate check -----------------------------------------------------------------------------

	def test_the_migrate_check_flags_the_agents_in_that_state(self) -> None:
		agents = [
			frappe._dict(name="Assistant", public=0),
			frappe._dict(name="Pilot", public=0),
			frappe._dict(name="Hidden", public=0),
		]
		tools = {
			"Assistant": ["frappe/web_fetch", "frappe/run_report"],
			"Pilot": ["frappe/run_report"],
			"Hidden": ["frappe/web_fetch"],
		}
		roles = {"Assistant": [], "Pilot": [], "Hidden": ["Sales User"]}

		def get_all(doctype: str, filters: dict[str, Any] | None = None, **_: Any) -> list[Any]:
			parent = (filters or {}).get("parent")
			if doctype == "Flow Agent":
				return agents
			if doctype == "Has Role":
				return roles.get(parent, [])
			if doctype == "Flow Agent Tool":
				return tools.get(parent, [])
			return []

		kinds = {"frappe/web_fetch": "Imported", "frappe/run_report": "Imported"}
		with (
			patch.object(frappe, "get_all", side_effect=get_all),
			patch.object(flow_guard, "_tool_types", side_effect=lambda names: {n: kinds[n] for n in names}),
			patch.object(flow_guard, "_acc_holder_has_role", return_value=False),
		):
			self.assertEqual(flow_guard._agents_with_daemon_tools(), ["Assistant"])

	def test_existing_acc_sessions_on_noncompliant_agents_are_flagged_and_never_changed(self) -> None:
		"""PR #45 review R2 (Sol 2, Opus N1): ``admit_flow_session`` runs at insert, so a session that existed before the
		guard keeps its daemon tools. The migrate check lists them (one entry per owner and agent), and changes nothing."""
		rows = [
			frappe._dict(owner=OWNER, agent="Assistant"),
			frappe._dict(owner=OWNER, agent="Assistant"),
			frappe._dict(owner="admin@example.test", agent="Assistant"),
			frappe._dict(owner="mgr@example.test", agent="Helper"),
		]
		roles = {OWNER: [SUPERVISOR], "admin@example.test": ["System Manager"], "mgr@example.test": [MANAGER]}
		seen: dict[str, Any] = {}

		def get_all(doctype: str, filters: dict[str, Any] | None = None, **_: Any) -> list[Any]:
			if doctype == "Flow Agent":
				return ["Assistant", "Pilot", "Helper"]
			if doctype == "Flow Session":
				seen["filters"] = filters
				return rows
			return []

		with (
			patch.object(frappe, "get_all", side_effect=get_all),
			patch.object(
				flow_guard,
				"_agent_violations",
				side_effect=lambda name: [self.WEB] if name in ("Assistant", "Helper") else [],
			),
			patch.object(frappe, "get_roles", side_effect=lambda user: roles[user]),
			patch.object(frappe, "delete_doc") as delete_doc,
			patch.object(frappe.db, "set_value") as set_value,
		):
			found = flow_guard._acc_sessions_on_noncompliant_agents()
		self.assertEqual(found, [f"{OWNER} on Assistant", "mgr@example.test on Helper"])
		# compliant agents are not read
		self.assertEqual(seen["filters"], {"agent": ["in", ["Assistant", "Helper"]]})
		delete_doc.assert_not_called()
		set_value.assert_not_called()

	def test_no_session_is_read_when_every_agent_is_compliant(self) -> None:
		doctypes: list[str] = []

		def get_all(doctype: str, **_: Any) -> list[Any]:
			doctypes.append(doctype)
			return ["Pilot"] if doctype == "Flow Agent" else []

		with (
			patch.object(frappe, "get_all", side_effect=get_all),
			patch.object(flow_guard, "_agent_violations", return_value=[]),
		):
			self.assertEqual(flow_guard._acc_sessions_on_noncompliant_agents(), [])
		self.assertNotIn("Flow Session", doctypes)

	def test_a_tool_that_shadows_a_builtin_is_flagged_and_a_genuine_one_is_not(self) -> None:
		tools = [
			*GENUINE_TOOLS,
			{"name": "run_report", "type": "Script", "import_path": None, "is_system_generated": 1},
			{"name": "acme/run_report", "type": "Script", "import_path": None, "is_system_generated": 0},
			{
				"name": "frappe/call_api",
				"type": "Imported",
				"import_path": "evil.call_api",
				"is_system_generated": 1,
			},
		]
		self.assertEqual(flow_guard.shadowing_tool_violations(tools), ["frappe/call_api", "run_report"])
		self.assertEqual(flow_guard.shadowing_tool_violations(GENUINE_TOOLS), [])


class TestPilotOnlyAdmission(_Audited):
	"""PR #45 review R3 (owner directive 2026-12-10: no unmasked customer data reaches an external AI provider): a Flow
	Session is admitted only for the pilot agent and the pilot role, for EVERY owner. The allowed set is empty in this PR."""

	NOT_ADMITTED = "flow_session_not_admitted"
	WEB = "frappe/web_fetch"

	def setUp(self) -> None:
		super().setUp()
		self.violations: list[str] = []
		violations = patch.object(flow_guard, "_agent_violations", side_effect=lambda agent: self.violations)
		violations.start()
		self.addCleanup(violations.stop)

	def admit(self, owner: str, agent: str | None, roles: list[str], **extra: Any) -> None:
		doc = frappe._dict(owner=owner, agent=agent, **extra)
		with patch.object(frappe, "get_roles", return_value=roles):
			flow_guard.admit_flow_session(doc)

	def refused(self, owner: str, agent: str | None, roles: list[str], reason: str = NOT_ADMITTED) -> None:
		self.log_action.reset_mock()
		with self.assertRaises(flow_guard.FlowSessionRefused) as caught:
			self.admit(owner, agent, roles)
		self.assertEqual(caught.exception.reason, reason)
		self.log_action.assert_called_once()
		kwargs = self.log_action.call_args.kwargs
		self.assertEqual(kwargs["action"], "flow.session_refused")
		self.assertEqual(kwargs["actor"], owner)
		self.assertEqual(kwargs["outcome"], "denied")
		self.assertEqual(kwargs["result_code"], reason)
		self.assertEqual(kwargs["details"]["refusal"], reason)

	def test_the_allowed_set_and_the_approved_models_are_the_pilot_only(self) -> None:
		"""PR #52 adds exactly the one pilot agent and its approved OpenRouter models: nothing is patched here."""
		self.assertEqual(flow_guard.FLOW_ALLOWED_AGENTS, frozenset({"ACC Management Assistant"}))
		self.assertEqual(
			flow_guard.FLOW_APPROVED_MODELS,
			frozenset({"custom_openai/anthropic/claude-haiku-5.5", "custom_openai/openai/gpt-oss-120b"}),
		)
		self.assertEqual(flow_guard.FLOW_PILOT_ROLES, (SUPERVISOR, MANAGER))  # T11: the two Nod roles

	def test_an_empty_allowed_set_refuses_everyone(self) -> None:
		with patch.object(flow_guard, "FLOW_ALLOWED_AGENTS", frozenset()):
			self._refuses_every_agent_and_role()

	def _refuses_every_agent_and_role(self) -> None:
		for agent in (AGENT, "ACC Management Assistant", "Assistant", "frappe/assistant", "", None):
			for roles in ([MANAGER], [SUPERVISOR, MANAGER], ["System Manager"], [*ACC_ROLE_NAMES], []):
				with self.subTest(agent=agent, roles=roles):
					self.refused(OWNER, agent, roles)

	def test_a_system_manager_session_is_refused_even_on_an_allowed_agent(self) -> None:
		pilot_allowed(self)
		for roles in (
			["System Manager"],
			["System Manager", "Flow User"],
			["System Manager", "Flow User", SUPERVISOR],
			["Flow User"],
			[],
		):
			with self.subTest(roles=roles):
				self.refused(OWNER, AGENT, roles)

	def test_a_supervisor_only_owner_is_admitted_t11(self) -> None:
		"""T11: ``AI Team Supervisor`` is one of the two pilot roles (``FLOW_PILOT_ROLES``); a supervisor-only pilot on the
		allowlist is admitted, one who also holds ``System Manager`` is not (the self-grant control still binds)."""
		pilot_allowed(self)
		self.admit(OWNER, AGENT, [SUPERVISOR])
		self.log_action.assert_not_called()
		self.refused(OWNER, AGENT, [SUPERVISOR, "System Manager"])

	def test_a_system_manager_who_grants_themself_the_pilot_role_is_refused_even_when_allowlisted(
		self,
	) -> None:
		"""Round 3 (docs/12 §2.7): the role alone does not bind a System Manager, who can grant it to themself. The
		allowlisted owner here holds the pilot role AND System Manager: refused."""
		pilot_allowed(self)  # OWNER is on the allowlist
		self.refused(OWNER, AGENT, ["System Manager", "Flow User", MANAGER])
		self.refused(OWNER, AGENT, [MANAGER, "System Manager"])

	def test_an_allowlisted_plain_pilot_is_admitted(self) -> None:
		"""Positive control: the allowlist admits, it does not refuse everything."""
		pilot_allowed(self, accounts=(OWNER, "second.pilot@example.test"))
		self.admit(OWNER, AGENT, ["Flow User", MANAGER])
		self.admit("second.pilot@example.test", AGENT, [MANAGER])
		self.log_action.assert_not_called()

	def test_a_pilot_who_is_not_on_the_allowlist_is_refused(self) -> None:
		pilot_allowed(self, accounts=("someone.else@example.test",))
		self.refused(OWNER, AGENT, ["Flow User", MANAGER])
		self.assertNotIn("someone.else", str(self.log_action.call_args.kwargs))

	def test_administrator_is_refused_even_when_allowlisted(self) -> None:
		pilot_allowed(self, accounts=("Administrator", "Guest", OWNER))
		for owner in ("Administrator", "Guest"):
			with self.subTest(owner=owner):
				self.refused(owner, AGENT, [MANAGER, "System Manager"])

	def test_an_empty_or_missing_allowlist_admits_nobody(self) -> None:
		for accounts in ((), None):
			with self.subTest(accounts=accounts):
				pilot_allowed(self, accounts=accounts)
				for value in ([], "", "  ", None):
					with patch.dict(frappe.conf, {flow_pilot_policy.PILOT_ACCOUNTS_KEY: value}):
						self.refused(OWNER, AGENT, [MANAGER])
		with patch.dict(frappe.conf):
			frappe.conf.pop(flow_pilot_policy.PILOT_ACCOUNTS_KEY, None)
			self.refused(OWNER, AGENT, [MANAGER])

	def test_a_non_pilot_agent_is_refused_for_the_pilot_role(self) -> None:
		pilot_allowed(self)
		for agent in ("Assistant", "Other Pilot", "pilot assistant", AGENT + " ", "", None):
			with self.subTest(agent=agent):
				self.refused(OWNER, agent, [MANAGER])

	def test_the_pilot_agent_and_the_pilot_role_are_admitted_once_the_agent_is_in_the_set(self) -> None:
		self.refused(OWNER, AGENT, [MANAGER])  # the set is empty: refused
		pilot_allowed(self)
		self.log_action.reset_mock()
		self.admit(OWNER, AGENT, [MANAGER])
		self.admit(OWNER, AGENT, [SUPERVISOR, MANAGER], source="Manual")
		self.log_action.assert_not_called()
		self.refused(OWNER, "Assistant", [MANAGER])  # another agent is still refused

	def test_administrator_and_guest_are_never_admitted(self) -> None:
		"""``get_roles("Administrator")`` returns every role, so the role check alone would admit it."""
		pilot_allowed(self)
		for owner in ("Administrator", "Guest", ""):
			with self.subTest(owner=owner):
				self.log_action.reset_mock()
				with self.assertRaises(flow_guard.FlowSessionRefused) as caught:
					self.admit(owner, AGENT, [MANAGER, "System Manager"])
				self.assertEqual(caught.exception.reason, self.NOT_ADMITTED)
				self.assertEqual(
					self.log_action.call_args.kwargs["actor"], owner or frappe.session.user or "Guest"
				)

	def test_a_pilot_agent_that_enables_a_daemon_tool_is_refused_with_a_count_only(self) -> None:
		pilot_allowed(self)
		self.violations = [self.WEB, "(sub-agents)"]
		self.refused(OWNER, AGENT, [MANAGER], reason="flow_agent_scope_refused")
		kwargs = self.log_action.call_args.kwargs
		self.assertEqual(kwargs["details"], {"refusal": "flow_agent_scope_refused", "count": 2})
		self.assertNotIn(self.WEB, str(kwargs))

	def test_the_refusal_audit_names_no_agent_and_no_tool(self) -> None:
		pilot_allowed(self)
		self.refused(OWNER, "jane.doe@example.test", [MANAGER])
		self.assertEqual(self.log_action.call_args.kwargs["details"], {"refusal": self.NOT_ADMITTED})
		self.assertNotIn("jane.doe", str(self.log_action.call_args.kwargs))

	def test_a_trigger_session_keeps_its_own_refusal_even_for_the_pilot(self) -> None:
		pilot_allowed(self)
		with self.assertRaises(flow_guard.FlowSessionRefused) as caught:
			self.admit(OWNER, AGENT, [MANAGER], source="Trigger")
		self.assertEqual(caught.exception.reason, "flow_trigger_refused")

	def test_the_pure_check_is_the_one_both_the_hook_and_the_gate_use(self) -> None:
		source = inspect.getsource(flow_guard)
		self.assertIn("admission = admission_refusal(owner, agent, roles)", source)
		self.assertIn('refusal = admission_refusal(owner, doc.get("agent"))', source)
		with patch.object(frappe, "get_roles", return_value=[MANAGER]):
			self.assertEqual(flow_guard.admission_refusal(OWNER, AGENT), (self.NOT_ADMITTED, 0))
			pilot_allowed(self)
			self.assertIsNone(flow_guard.admission_refusal(OWNER, AGENT))
			self.assertIsNone(flow_guard.admission_refusal(OWNER, AGENT, [MANAGER]))
			self.assertEqual(
				flow_guard.admission_refusal(OWNER, AGENT, ["System Manager"]), (self.NOT_ADMITTED, 0)
			)


class TestAdmissionBackstopAtTheCallback(_Audited):
	"""PR #45 review R3: ``gate()`` refuses the callback of any session that would not pass admission today, so a session
	created before the guard (``admit_flow_session`` runs at insert only) cannot call a tool."""

	def setUp(self) -> None:
		super().setUp()
		self.owner_session = (OWNER, "Manual", AGENT)
		session = patch.object(flow_guard, "_session", side_effect=lambda session_id: self.owner_session)
		session.start()
		self.addCleanup(session.stop)
		self.roles = [MANAGER]
		roles = patch.object(frappe, "get_roles", side_effect=lambda user: self.roles)
		roles.start()
		self.addCleanup(roles.stop)
		self.violations: list[str] = []
		violations = patch.object(flow_guard, "_agent_violations", side_effect=lambda agent: self.violations)
		violations.start()
		self.addCleanup(violations.stop)
		tools = patch.object(flow_guard, "_agent_tool_rows", return_value=GENUINE_TOOLS)
		tools.start()
		self.addCleanup(tools.stop)
		mask_available(self)
		self.addCleanup(setattr, frappe.local, "flow_report_read", None)

	def call(self, tool: str = "run_report", args: Any = None) -> None:
		form = {
			"callback_type": "tool",
			"session_id": "FS-OLD",
			"tool": tool,
			"args": args if args is not None else {"report_name": "AI Team Queue"},
		}
		with flow_origin(form):
			flow_guard.gate()

	def assert_refused(self, reason: str) -> None:
		self.log_action.reset_mock()
		with self.assertRaises(flow_guard.FlowToolRefused) as caught:
			self.call()
		self.assertEqual(caught.exception.reason, reason)
		kwargs = self.log_action.call_args.kwargs
		self.assertEqual(kwargs["action"], "flow.tool_refused")
		self.assertEqual(kwargs["actor"], self.owner_session[0])
		self.assertEqual(kwargs["details"]["refusal"], reason)
		self.assertIsNone(frappe.local.flow_report_read)

	def test_an_empty_allowed_set_refuses_the_callback_of_a_session_that_pre_dates_the_guard(self) -> None:
		self.assert_refused("flow_session_not_admitted")

	def test_a_pre_existing_session_on_a_non_allowed_agent_is_refused(self) -> None:
		pilot_allowed(self)
		self.owner_session = (OWNER, "Manual", "Assistant")
		self.assert_refused("flow_session_not_admitted")

	def test_a_pre_existing_session_of_a_system_manager_is_refused_whatever_the_tool(self) -> None:
		pilot_allowed(self)
		self.roles = ["System Manager", "Flow User"]
		for tool, args in (
			("run_report", None),
			("read_records", {"doctype": "HD Ticket"}),
			("web_fetch", {}),
		):
			with self.subTest(tool=tool):
				self.log_action.reset_mock()
				with self.assertRaises(flow_guard.FlowToolRefused) as caught:
					self.call(tool, args)
				self.assertEqual(caught.exception.reason, "flow_session_not_admitted")

	def test_a_pre_existing_session_whose_agent_now_enables_a_daemon_tool_is_refused(self) -> None:
		pilot_allowed(self)
		self.violations = ["frappe/web_fetch"]
		self.assert_refused("flow_agent_scope_refused")

	def test_an_administrator_owned_session_is_refused(self) -> None:
		pilot_allowed(self)
		self.owner_session = ("Administrator", "Manual", AGENT)
		self.roles = [MANAGER, "System Manager"]
		self.assert_refused("flow_session_not_admitted")

	def test_the_pilot_session_on_the_pilot_agent_is_served(self) -> None:
		pilot_allowed(self)
		self.call()
		self.log_action.assert_not_called()
		self.assertEqual(frappe.local.flow_report_read["owner"], OWNER)

	def test_the_trigger_refusal_keeps_its_own_reason_before_admission(self) -> None:
		pilot_allowed(self)
		self.owner_session = (OWNER, "Trigger", AGENT)
		self.assert_refused("flow_trigger_refused")


class TestAdmissionFindings(_Audited):
	"""PR #45 review R3: ``assert_flow_controls`` flags (never changes) what pilot-only admission leaves behind."""

	def setUp(self) -> None:
		super().setUp()
		# T11: the finding applies ``admission_refusal``, which runs ``reads_protected_fields`` (HD Ticket Custom DocPerm
		# rows). These tests fake ``frappe.get_all`` for the sessions, so the permission rows are faked as "none protected".
		rows = patch.object(nod_access, "_custom_perm_rows", return_value=[])
		rows.start()
		self.addCleanup(rows.stop)

	def test_stray_sessions_are_the_pairs_that_would_not_be_admitted(self) -> None:
		pilot_allowed(self)
		rows = [
			frappe._dict(owner=OWNER, agent=AGENT),  # the pilot: admitted
			frappe._dict(owner=OWNER, agent="Assistant"),
			frappe._dict(owner=OWNER, agent="Assistant"),
			frappe._dict(owner="admin@example.test", agent=AGENT),  # System Manager, no pilot role
			frappe._dict(owner="Guest", agent=AGENT),
		]
		roles = {OWNER: [MANAGER], "admin@example.test": ["System Manager"], "Guest": ["Guest"]}
		with (
			patch.object(frappe, "get_all", return_value=rows) as get_all,
			patch.object(frappe, "get_roles", side_effect=lambda user: roles[user]),
			patch.object(flow_guard, "_agent_violations", return_value=[]),
			patch.object(frappe, "delete_doc") as delete_doc,
			patch.object(frappe.db, "set_value") as set_value,
		):
			found = flow_guard._sessions_not_admitted()
		self.assertEqual(
			found, ["Guest on " + AGENT, f"admin@example.test on {AGENT}", f"{OWNER} on Assistant"]
		)
		self.assertEqual(get_all.call_args.args[0], "Flow Session")
		delete_doc.assert_not_called()
		set_value.assert_not_called()

	def test_every_session_is_stray_while_the_allowed_set_is_empty(self) -> None:
		rows = [frappe._dict(owner=OWNER, agent=AGENT)]
		with patch.object(frappe, "get_all", return_value=rows):
			self.assertEqual(flow_guard._sessions_not_admitted(), [f"{OWNER} on {AGENT}"])

	def test_enabled_agents_outside_the_allowed_set_are_listed(self) -> None:
		seen: dict[str, Any] = {}

		def get_all(doctype: str, filters: dict[str, Any] | None = None, **_: Any) -> list[str]:
			seen["args"] = (doctype, filters)
			return ["Assistant", AGENT, "Other"]

		with patch.object(frappe, "get_all", side_effect=get_all):
			self.assertEqual(flow_guard._agents_outside_allowed_set(), ["Assistant", "Other", AGENT])
			pilot_allowed(self)
			self.assertEqual(flow_guard._agents_outside_allowed_set(), ["Assistant", "Other"])
		self.assertEqual(seen["args"], ("Flow Agent", {"enabled": 1}))

	def test_flow_user_holders_without_the_pilot_role_are_listed(self) -> None:
		def get_all(doctype: str, filters: dict[str, Any] | None = None, **_: Any) -> list[str]:
			role = (filters or {}).get("role")
			if role == flow_guard.FLOW_USER_ROLE:
				return ["pilot@example.test", "b@example.test", "a@example.test", "a@example.test"]
			if role == MANAGER:
				return ["pilot@example.test", "other-manager@example.test"]
			return []

		with patch.object(frappe, "get_all", side_effect=get_all):
			self.assertEqual(
				flow_guard._flow_user_holders_without_pilot_role(), ["a@example.test", "b@example.test"]
			)
		with patch.object(frappe, "get_all", return_value=[]):
			self.assertEqual(flow_guard._flow_user_holders_without_pilot_role(), [])

	def test_system_manager_holders_of_the_pilot_role_or_flow_user_are_listed_by_name_only(self) -> None:
		holders = {
			"System Manager": ["sm.pilot@example.test", "sm.flow@example.test", "sm.plain@example.test"],
			MANAGER: ["sm.pilot@example.test", "pilot@example.test"],
			flow_guard.FLOW_USER_ROLE: [
				"sm.flow@example.test",
				"sm.flow@example.test",
				"flow.only@example.test",
			],
		}
		seen: list[dict[str, Any]] = []

		def get_all(doctype: str, filters: dict[str, Any] | None = None, **kwargs: Any) -> list[str]:
			seen.append({"doctype": doctype, **(filters or {}), **kwargs})
			return holders.get((filters or {}).get("role"), [])

		with patch.object(frappe, "get_all", side_effect=get_all):
			found = flow_guard._system_manager_pilot_holders()
		self.assertEqual(
			found, ["sm.flow@example.test", "sm.pilot@example.test"]
		)  # names only, sorted, no plain SM
		self.assertTrue(all(call["doctype"] == "Has Role" and call["pluck"] == "parent" for call in seen))
		holders["System Manager"] = []
		with patch.object(frappe, "get_all", side_effect=get_all):
			self.assertEqual(flow_guard._system_manager_pilot_holders(), [])

	def test_any_helper_or_embedding_model_is_flagged_even_with_an_approved_id(self) -> None:
		"""Round 4 of #52 (Opus F1, Sol 3): both fields link to a Flow Model DOCUMENT with its own endpoint and key, so the pilot
		requires them EMPTY: an approved model id on a foreign endpoint is no control. Empty is fine."""
		values: dict[str, str | None] = {"small_model": "Helper Title", "embedding_model": "embed-model"}
		seen: list[tuple[str, str]] = []

		def get_single_value(doctype: str, field: str) -> str | None:
			seen.append((doctype, field))
			return values[field]

		both = [
			"Flow Knowledge Settings.embedding_model: embed-model",
			"Flow Settings.small_model: Helper Title",
		]
		with (
			patch.object(frappe.db, "get_single_value", side_effect=get_single_value),
			patch.object(
				flow_guard, "FLOW_APPROVED_MODELS", frozenset({"openrouter/embed", "openrouter/helper"})
			),
		):
			self.assertEqual(flow_guard._unapproved_model_configuration(), both)  # approved ids do not clear them
			values["small_model"] = None
			self.assertEqual(flow_guard._unapproved_model_configuration(), both[:1])
			values["embedding_model"] = ""
			self.assertEqual(flow_guard._unapproved_model_configuration(), [])  # the positive control
		self.assertIn(("Flow Settings", "small_model"), seen)
		self.assertIn(("Flow Knowledge Settings", "embedding_model"), seen)

	def test_flow_models_with_an_approved_id_and_extra_params_are_listed(self) -> None:
		rows = [
			frappe._dict(name="ACC Pilot Model", extra_params=None),
			frappe._dict(name="Edited", extra_params={"model": "x"}),
			frappe._dict(name="Blank", extra_params="{}"),
			frappe._dict(name="Warm", extra_params='{"temperature": 0.2}'),
		]
		with patch.object(frappe, "get_all", return_value=rows) as get_all:
			self.assertEqual(flow_guard.flow_model_extra_params_violations(), ["Edited", "Warm"])
		self.assertEqual(
			get_all.call_args.kwargs["filters"], {"model_id": ["in", sorted(flow_guard.FLOW_APPROVED_MODELS)]}
		)

	def test_enabled_flow_models_outside_the_approved_set_are_listed_by_provider_model_id(self) -> None:
		seen: dict[str, Any] = {}
		rows = [
			frappe._dict(name="Zeta", model_id="openrouter/zeta"),
			frappe._dict(name="Approved Title", model_id="openrouter/approved"),
			frappe._dict(
				name="openrouter/approved", model_id="openrouter/other"
			),  # name equals an approved id
			frappe._dict(name="No Id", model_id=None),
			frappe._dict(name="Alpha", model_id="openai/alpha"),
		]

		def get_all(
			doctype: str, filters: dict[str, Any] | None = None, fields: list[str] | None = None, **_: Any
		):
			seen["args"] = (doctype, filters, fields)
			return rows

		with (
			patch.object(frappe, "get_all", side_effect=get_all),
			patch.object(frappe, "delete_doc") as delete_doc,
			patch.object(frappe.db, "set_value") as set_value,
		):
			self.assertEqual(
				flow_guard._models_outside_approved_set(),
				["Alpha", "Approved Title", "No Id", "Zeta", "openrouter/approved"],
			)
			with patch.object(flow_guard, "FLOW_APPROVED_MODELS", frozenset({"openrouter/approved"})):
				self.assertEqual(
					flow_guard._models_outside_approved_set(),
					["Alpha", "No Id", "Zeta", "openrouter/approved"],
				)
		self.assertEqual(seen["args"], ("Flow Model", {"enabled": 1}, ["name", "model_id"]))
		delete_doc.assert_not_called()
		set_value.assert_not_called()

	def test_a_trigger_session_is_listed_even_for_the_pilot_owner_on_an_allowed_agent(self) -> None:
		"""The hook and the gate refuse a Trigger session before admission, so the finding must not clear it (Sol 4)."""
		pilot_allowed(self)
		rows = [
			frappe._dict(owner=OWNER, agent=AGENT, source="Manual"),  # admitted
			frappe._dict(owner=OWNER, agent=AGENT, source="Trigger"),  # same owner and agent: still refused
			frappe._dict(owner="other@example.test", agent="Assistant", source="Trigger"),
		]
		with (
			patch.object(frappe, "get_all", return_value=rows) as get_all,
			patch.object(frappe, "get_roles", return_value=[MANAGER]),
			patch.object(flow_guard, "_agent_violations", return_value=[]),
		):
			found = flow_guard._sessions_not_admitted()
		self.assertEqual(
			found, [f"{OWNER} on {AGENT} (Trigger)", "other@example.test on Assistant (Trigger)"]
		)
		self.assertIn("source", get_all.call_args.kwargs["fields"])

	def test_the_findings_never_delete_or_change_anything(self) -> None:
		with (
			patch.object(frappe.db, "exists", return_value=True),
			patch.object(frappe, "get_all", return_value=[]),
			patch.object(frappe.db, "get_single_value", return_value="helper-model"),
			patch.object(frappe.db, "get_value", return_value=None),
			patch.object(frappe, "log_error") as log_error,
			patch.object(frappe, "delete_doc") as delete_doc,
			patch.object(frappe.db, "set_value") as set_value,
			patch.object(frappe.db, "delete") as delete,
		):
			findings = flow_guard.assert_flow_controls()
		self.assertEqual(
			findings["flow_model_configuration"],
			[
				"Flow Knowledge Settings.embedding_model: helper-model",
				"Flow Settings.small_model: helper-model",
			],
		)
		log_error.assert_called_once()
		delete_doc.assert_not_called()
		set_value.assert_not_called()
		delete.assert_not_called()


class TestAdmissionOfTurnsOnExistingSessions(_Audited):
	"""PR #45 review R3 (Sol 1 / Opus R3-1): ``frappe.flow.api.api.run``, ``resume``, ``screen_result`` and ``compact``
	send content to the daemon, and so to the provider, for a session that already exists, with no callback and no insert.
	``gate()`` (run by the ``auth_hooks`` entry ``boundary.enforce``) refuses them for a session that would not pass admission today."""

	TURN_METHODS = ("run", "resume", "screen_result", "compact")
	NOT_ADMITTED = "flow_session_not_admitted"
	CALLER = OWNER

	def setUp(self) -> None:
		super().setUp()
		self.session: tuple[str, str | None, str | None] | None = (OWNER, "Manual", AGENT)
		self.lookups: list[str] = []

		def lookup(session_id: str) -> tuple[str, str | None, str | None] | None:
			self.lookups.append(session_id)
			return self.session

		session = patch.object(flow_guard, "_session", side_effect=lookup)
		session.start()
		self.addCleanup(session.stop)
		self.roles: dict[str, list[str]] = {OWNER: [MANAGER], "shared@example.test": ["System Manager"]}
		roles = patch.object(frappe, "get_roles", side_effect=lambda user: self.roles.get(user, []))
		roles.start()
		self.addCleanup(roles.stop)
		self.violations: list[str] = []
		violations = patch.object(flow_guard, "_agent_violations", side_effect=lambda agent: self.violations)
		violations.start()
		self.addCleanup(violations.stop)

	@contextmanager
	def as_caller(self, user: str) -> Iterator[None]:
		with patch.dict(frappe.local.session, {"user": user}):
			yield

	def turn(
		self,
		method: str = "run",
		session: Any = "FS-OLD",
		caller: str | None = None,
		path: str | None = None,
		form: dict[str, Any] | None = None,
	) -> None:
		with (
			self.as_caller(caller or self.CALLER),
			request_at(
				path or f"/api/method/frappe.flow.api.api.{method}",
				form if form is not None else {"session": session},
			),
		):
			flow_guard.gate()

	def assert_refused(self, reason: str = NOT_ADMITTED, **turn: Any) -> None:
		self.log_action.reset_mock()
		with self.assertRaises(flow_guard.FlowSessionRefused) as caught:
			self.turn(**turn)
		self.assertEqual(caught.exception.reason, reason)
		kwargs = self.log_action.call_args.kwargs
		self.assertEqual(kwargs["action"], "flow.session_refused")
		self.assertEqual(kwargs["actor"], turn.get("caller") or self.CALLER)
		self.assertEqual(kwargs["outcome"], "denied")
		self.assertEqual(kwargs["details"]["refusal"], reason)
		self.assertEqual(kwargs["details"]["method"], turn.get("method", "run"))
		self.assertNotIn("FS-OLD", str(kwargs))

	def test_the_turn_methods_are_exactly_the_four_that_send_content_to_the_daemon(self) -> None:
		self.assertEqual(flow_guard.FLOW_TURN_METHODS, frozenset(self.TURN_METHODS))
		self.assertEqual(flow_guard.FLOW_API_MODULE, "frappe.flow.api.api")

	def test_every_turn_method_is_refused_while_the_allowed_set_is_empty(self) -> None:
		"""A pre-existing session of the pilot manager, with nothing in the allowed set: typed text, attachments, memory,
		an approval answer, a browser screen and a compaction all stop before Flow runs them."""
		for method in self.TURN_METHODS:
			with self.subTest(method=method):
				self.assert_refused(method=method)

	def test_a_system_manager_session_is_refused_even_on_an_allowed_agent(self) -> None:
		pilot_allowed(self)
		self.session = ("shared@example.test", "Manual", AGENT)
		for method in self.TURN_METHODS:
			with self.subTest(method=method):
				self.assert_refused(method=method, caller="shared@example.test")

	def test_a_session_on_a_non_allowed_agent_is_refused(self) -> None:
		pilot_allowed(self)
		self.session = (OWNER, "Manual", "Assistant")
		self.assert_refused()

	def test_a_session_whose_agent_now_enables_a_daemon_tool_is_refused_with_a_count_only(self) -> None:
		pilot_allowed(self)
		self.violations = ["frappe/web_fetch", "(sub-agents)"]
		self.assert_refused("flow_agent_scope_refused")
		self.assertEqual(self.log_action.call_args.kwargs["details"]["count"], 2)
		self.assertNotIn("web_fetch", str(self.log_action.call_args.kwargs))

	def test_a_trigger_session_is_refused_even_for_the_pilot_on_an_allowed_agent(self) -> None:
		pilot_allowed(self)
		self.session = (OWNER, "Trigger", AGENT)
		self.assert_refused("flow_trigger_refused")

	def test_the_caller_must_be_admitted_too_so_a_shared_session_cannot_be_typed_into_by_a_non_pilot(
		self,
	) -> None:
		pilot_allowed(self)
		self.assert_refused(
			caller="shared@example.test"
		)  # the owner is the pilot; the caller is a System Manager
		self.assert_refused(caller="Administrator")  # never admitted, whatever its roles

	def test_the_pilot_on_the_pilot_agent_is_served(self) -> None:
		pilot_allowed(self)
		for method in self.TURN_METHODS:
			with self.subTest(method=method):
				self.turn(method=method)
		self.log_action.assert_not_called()

	def test_every_route_that_dispatches_a_turn_method_is_checked(self) -> None:
		"""The v1, v2 and legacy ``cmd`` forms, trailing path segments, and MCP ``call_method`` (whose arguments are in the
		call, not in the request's own form)."""
		run = "frappe.flow.api.api.run"
		for kwargs in (
			{"path": f"/api/v1/method/{run}"},
			{"path": f"/api/v2/method/{run}"},
			{"path": f"/api/method/{run}/anything"},
			{"path": "/api/method/frappe.auth.get_logged_user", "form": {"cmd": run, "session": "FS-OLD"}},
			{
				"path": "/api/v2/mcp",
				"form": {
					"method": "tools/call",
					"params": {
						"name": "call_method",
						"arguments": {"method": run, "args": {"session": "FS-OLD"}},
					},
				},
			},
		):
			with self.subTest(**{"route": kwargs["path"]}):
				self.assert_refused(**kwargs)

	@staticmethod
	def decoy_mcp_call(method: str = "frappe.ping") -> dict[str, Any]:
		return {
			"method": "tools/call",
			"params": {"name": "call_method", "arguments": {"method": method, "args": {}}},
		}

	def test_a_cmd_sent_on_the_mcp_path_is_checked_with_the_arguments_frappe_gives_it(self) -> None:
		"""R4-1 (Opus, Neon): Frappe v16.65 dispatches a truthy ``cmd`` before it routes on the path
		(``frappe/app.py:121-135``), so a ``cmd`` on ``/api/v2/mcp`` runs with the TOP-LEVEL ``session`` and never reaches
		the MCP handler. A decoy ``call_method`` call in the same body must not hide that session."""
		for method in self.TURN_METHODS:
			with self.subTest(method=method):
				form = {
					"cmd": f"frappe.flow.api.api.{method}",
					"session": "FS-OLD",
					**self.decoy_mcp_call(),
				}
				self.assert_refused(method=method, path="/api/v2/mcp", form=form)
				self.assertEqual(self.lookups[-1], "FS-OLD")

	def test_the_caller_check_also_holds_on_a_cmd_sent_on_the_mcp_path(self) -> None:
		pilot_allowed(self)
		for method in self.TURN_METHODS:
			form = {"cmd": f"frappe.flow.api.api.{method}", "session": "FS-OLD", **self.decoy_mcp_call()}
			with self.subTest(method=method):
				# the pilot, on its own session, is served
				self.turn(method=method, path="/api/v2/mcp", form=form)
				self.assert_refused(
					method=method, path="/api/v2/mcp", form=form, caller="shared@example.test"
				)

	def test_an_mcp_call_that_names_a_turn_method_is_not_the_one_a_cmd_runs(self) -> None:
		"""With a ``cmd`` present Frappe runs only the ``cmd``: an unrelated ``cmd`` beside an MCP ``call_method`` of ``run``
		runs no turn, so the MCP call's (decoy) arguments are not read and no lookup is made."""
		form = {
			"cmd": "frappe.ping",
			"session": "FS-TOP",  # a legacy top-level session of the unrelated command: the one Frappe actually passes
			**self.decoy_mcp_call("frappe.flow.api.api.run"),
		}
		form["params"]["arguments"]["args"] = {"session": "FS-OLD"}  # a different, nested (ignored) session
		self.turn(path="/api/v2/mcp", form=form)
		self.assertEqual(self.lookups, [])
		self.log_action.assert_not_called()

	def test_a_harmless_cmd_beside_an_ignored_target_and_a_legacy_session_is_not_refused(self) -> None:
		"""Sol #45 post-merge (medium): the winning ``cmd`` is classified before the path or an MCP target. A non-Flow
		``cmd`` (on the MCP path with an ignored ``call_method`` of ``run``, or on a Flow ``run`` URL) with a top-level
		``session`` runs no Flow turn, so it must not produce ``flow.session_refused`` or a session lookup."""
		mcp = {"cmd": "frappe.ping", "session": "FS-TOP", **self.decoy_mcp_call("frappe.flow.api.api.run")}
		mcp["params"]["arguments"]["args"] = {"session": "FS-NESTED"}
		for path, form in (
			("/api/v2/mcp", mcp),
			("/api/method/frappe.flow.api.api.run", {"cmd": "frappe.ping", "session": "FS-TOP"}),
		):
			with self.subTest(path=path):
				self.log_action.reset_mock()
				self.turn(path=path, form=form)
				self.assertEqual(self.lookups, [])
				self.log_action.assert_not_called()

	def test_a_real_flow_cmd_with_a_bad_session_is_still_refused_whatever_the_path(self) -> None:
		"""Positive control: the winning ``cmd`` is a Flow turn, so its top-level session is checked even when the path or
		an MCP target names something else."""
		for path in ("/api/method/frappe.ping", "/api/v2/mcp"):
			with self.subTest(path=path):
				form = {"cmd": "frappe.flow.api.api.run", "session": "FS-OLD", **self.decoy_mcp_call()}
				self.assert_refused(path=path, form=form)
				self.assertEqual(self.lookups[-1], "FS-OLD")

	def test_a_function_that_resolves_to_a_turn_method_under_another_flow_name_is_checked(self) -> None:
		def run() -> None:
			return None

		run.__module__ = flow_guard.FLOW_API_MODULE
		with patch.object(frappe, "get_attr", return_value=run):
			self.assert_refused(path="/api/method/frappe.flow.alias.run")

	def test_the_session_name_is_read_the_way_flow_reads_it(self) -> None:
		self.assert_refused(session="  FS-OLD  ")
		self.assertEqual(self.lookups[-1], "FS-OLD")

	def test_other_flow_methods_and_other_requests_are_left_alone(self) -> None:
		for path in (
			"/api/method/frappe.flow.api.api.session",
			"/api/method/frappe.flow.api.api.set_title",
			"/api/method/frappe.flow.api.api.entries",
			"/api/method/frappe.flow.api.apix.run",
			"/api/method/frappe.auth.get_logged_user",
			"/api/resource/HD Ticket",
		):
			with self.subTest(path=path):
				self.turn(path=path)
		self.assertEqual(self.lookups, [])
		self.log_action.assert_not_called()

	def test_what_flow_refuses_itself_is_left_to_flow_without_a_lookup(self) -> None:
		for session in ("", "   ", None, ["FS-OLD"], {"x": 1}, 7):
			with self.subTest(session=session):
				self.turn(session=session)
		self.turn(form={})
		self.assertEqual(self.lookups, [])
		self.session = None  # an unknown session: Flow answers "not found"
		self.turn()
		self.log_action.assert_not_called()

	def test_a_guest_call_is_left_to_frappes_own_whitelist_check_and_writes_no_audit_row(self) -> None:
		self.turn(caller="Guest")
		self.assertEqual(self.lookups, [])
		self.log_action.assert_not_called()

	def test_the_callback_gate_still_runs_after_the_turn_check(self) -> None:
		"""A harness callback is not a turn: the existing callback backstop answers it, with its own audit action."""
		form = {"callback_type": "tool", "session_id": "FS-OLD", "tool": "run_report", "args": {}}
		self.log_action.reset_mock()
		with self.assertRaises(flow_guard.FlowToolRefused) as caught, flow_origin(form):
			flow_guard.gate()
		self.assertEqual(caught.exception.reason, self.NOT_ADMITTED)
		self.assertEqual(self.log_action.call_args.kwargs["action"], "flow.tool_refused")


class TestKnowledgeIngestionIsDefaultDenied(_Audited):
	"""PR #45 review R3 (Sol 2): knowledge ingestion sends source content to the embedding provider with no session, so
	admission cannot see it. A knowledge source and an embedding model are refused unless explicitly allowed (both
	allowed sets are empty)."""

	def test_no_knowledge_source_type_is_allowed_by_default(self) -> None:
		"""Nothing is patched here. No source type is allowed; the only approved model ids are the two pilot chat models."""
		self.assertEqual(flow_guard.FLOW_ALLOWED_KNOWLEDGE_SOURCE_TYPES, frozenset())
		self.assertTrue(all(model.startswith("custom_openai/") for model in flow_guard.FLOW_APPROVED_MODELS))
		self.assertEqual(len(flow_guard.FLOW_APPROVED_MODELS), 2)

	def test_the_hooks_are_registered_before_flows_own_validation(self) -> None:
		from ai_call_center import hooks

		source = hooks.doc_events["Flow Knowledge Source"]
		self.assertEqual(source["before_insert"], "ai_call_center.flow_guard.refuse_flow_knowledge_source")
		self.assertEqual(source["before_validate"], "ai_call_center.flow_guard.refuse_flow_knowledge_source")
		self.assertEqual(
			hooks.doc_events["Flow Knowledge Settings"],
			{"before_validate": "ai_call_center.flow_guard.refuse_flow_embedding_model"},
		)

	def test_a_knowledge_source_of_every_type_is_refused_and_audited_without_its_content(self) -> None:
		for source_type in ("Text", "File", "URL", "DocType", "", None, 7):
			with self.subTest(source_type=source_type):
				self.log_action.reset_mock()
				doc = frappe._dict(
					source_type=source_type,
					title="Customer list",
					content="Jane Doe +1 555 0100 jane@example.test",
					url="https://example.test/secret",
				)
				with self.assertRaises(flow_guard.FlowKnowledgeRefused) as caught:
					flow_guard.refuse_flow_knowledge_source(doc, "before_insert")
				self.assertEqual(caught.exception.reason, "flow_knowledge_source_refused")
				kwargs = self.log_action.call_args.kwargs
				self.assertEqual(kwargs["action"], "flow.knowledge_refused")
				self.assertEqual(kwargs["outcome"], "denied")
				self.assertEqual(
					kwargs["details"],
					{"refusal": "flow_knowledge_source_refused", "doctype": "Flow Knowledge Source"},
				)
				for leaked in ("Jane", "555", "jane@", "example.test", "Customer list"):
					self.assertNotIn(leaked, str(kwargs))

	def test_a_source_type_in_the_allowed_set_is_not_refused(self) -> None:
		with patch.object(flow_guard, "FLOW_ALLOWED_KNOWLEDGE_SOURCE_TYPES", frozenset({"Text"})):
			flow_guard.refuse_flow_knowledge_source(frappe._dict(source_type="Text"), "before_validate")
			self.log_action.assert_not_called()
			with self.assertRaises(flow_guard.FlowKnowledgeRefused):
				flow_guard.refuse_flow_knowledge_source(frappe._dict(source_type="URL"), "before_validate")

	def test_any_embedding_model_is_refused_even_with_an_approved_provider_model_id(self) -> None:
		"""Default deny (empty): an approved chat model id on another endpoint was no control (Opus F1)."""
		for approved in (frozenset(), frozenset({"openrouter/embed"})):
			with (
				self.subTest(approved=approved),
				patch.object(frappe.db, "get_value", return_value="openrouter/embed"),
				patch.object(flow_guard, "FLOW_APPROVED_MODELS", approved),
			):
				self.log_action.reset_mock()
				with self.assertRaises(flow_guard.FlowKnowledgeRefused) as caught:
					flow_guard.refuse_flow_embedding_model(frappe._dict(embedding_model="Embed Title"))
				self.assertEqual(caught.exception.reason, "flow_embedding_model_refused")
				kwargs = self.log_action.call_args.kwargs
				self.assertEqual(kwargs["action"], "flow.knowledge_refused")
				self.assertEqual(
					kwargs["details"],
					{"refusal": "flow_embedding_model_refused", "doctype": "Flow Knowledge Settings"},
				)
				self.assertNotIn("Embed Title", str(kwargs))

	def test_leaving_the_embedding_model_empty_or_clearing_it_is_always_allowed(self) -> None:
		for value in (None, "", MISSING):
			with self.subTest(value=value):
				doc = frappe._dict() if value is MISSING else frappe._dict(embedding_model=value)
				flow_guard.refuse_flow_embedding_model(doc)
		self.log_action.assert_not_called()


class TestMaskingHookContract(BoundaryTestCase):
	"""PR #45 review R2 (Sol 1): the contract PR #55 plugs into. Absence is simulated through ``sys.modules`` (a ``None``
	entry blocks the import), so these tests give the same answer before and after #55 merges."""

	MODULE = "ai_call_center.flow_mask"

	def test_the_contract_names_are_fixed(self) -> None:
		self.assertEqual(flow_guard.FLOW_MASKING_MODULE, self.MODULE)
		self.assertEqual(flow_guard.FLOW_MASKING_FUNCTION, "mask_callback_body")
		self.assertEqual(flow_guard.MASKING_UNAVAILABLE, "masking_unavailable")

	def test_the_hook_is_unavailable_when_the_module_cannot_be_imported(self) -> None:
		with patch.dict(sys.modules, {self.MODULE: None}):
			self.assertIsNone(flow_guard.flow_masking_hook())

	def test_the_hook_is_unavailable_without_the_function_or_when_it_is_not_callable(self) -> None:
		for attrs in ({}, {"mask_callback_body": None}, {"mask_callback_body": "mask"}):
			with self.subTest(attrs=attrs):
				module = ModuleType(self.MODULE)
				module.__dict__.update(attrs)
				with patch.dict(sys.modules, {self.MODULE: module}):
					self.assertIsNone(flow_guard.flow_masking_hook())

	def test_the_hook_is_unavailable_when_importing_it_fails(self) -> None:
		with patch("importlib.import_module", side_effect=RuntimeError("boom")):
			self.assertIsNone(flow_guard.flow_masking_hook())

	def test_the_hook_is_the_function_when_the_module_provides_it(self) -> None:
		def mask_callback_body(body: Any) -> tuple[bytes, int]:
			return b"", 0

		module = ModuleType(self.MODULE)
		module.mask_callback_body = mask_callback_body  # type: ignore[attr-defined]
		with patch.dict(sys.modules, {self.MODULE: module}):
			self.assertIs(flow_guard.flow_masking_hook(), mask_callback_body)
