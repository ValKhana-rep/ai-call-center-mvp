"""I10 (Gate A G-49 / R16 parity, R11): Flow tool results leave with contacts masked, and an ACC principal's Flow tool
runs are rate limited with a names-only audit row.

* A Flow harness callback response is masked by ``flow_guard.mask_callback_response`` (run from ``boundary.after_request``);
  other responses are left alone; a body that cannot be masked becomes the fixed error body; a version and the subject key
  follow their exact rules (B-1, C-2).
* B-2: a Flow callback error of any kind leaves as the code-only body (``TestB2CodeOnlyErrors``).
* ``flow_guard.gate`` counts each Flow tool callback of an ACC principal (refused ones and ``confirm`` included, once, at the
  entry) against a per-user budget (``ai_call_center_flow_rate_limit``, default 30 a minute); a refusal raises
  ``FlowRateLimited`` and writes ``flow.tool_refused`` with names only (SEC-22, SEC-33).
* The three ACC reports run synchronously (``prepared_report`` 0), so no Flow result leaves through the background job path.

Pure masking cases with adversarial formats live in ``tests/test_flow_masking.py`` (root suite). Contact values here are
synthetic (``+1 876 555 01xx``, ``@mail-leak.test``); nothing is sent.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from werkzeug.wrappers import Response

from ai_call_center import boundary, flow_guard, flow_mask, nod_mcp
from ai_call_center.tests.support import unique
from ai_call_center.tests.test_flow_guard import (
	AGENT,
	APPROVE_ACTION,
	GENUINE_TOOLS,
	MANAGER,
	NATIVE_PATH,
	REQUEST_ACTION,
	TICKET_DETAIL,
	_Audited,
	flow_origin,
	mask_available,
	request_at,
)

PHONE = "+1 876 555 0199"
EMAIL = "jo.contact@mail-leak.test"
FAILED_MARK = "flow_output_masking_failed"


def _callback_response(message: dict) -> Response:
	return Response(json.dumps({"message": message}), status=200, mimetype="application/json")


class TestI10ResponseMasking(FrappeTestCase):
	def setUp(self) -> None:
		super().setUp()
		current = patch.object(boundary, "current_request", return_value=None)  # no classified request: no error signal
		current.start()
		self.addCleanup(current.stop)

	def test_a_flow_callback_tool_result_is_masked_as_data(self) -> None:
		content = json.dumps({"ticket": {"phone": PHONE, "email": EMAIL, "name": "HD Ticket 0032"}})
		response = _callback_response({"content": content, "is_error": False})
		with flow_origin():
			flow_guard.mask_callback_response(response)
		message = json.loads(response.get_data(as_text=True))["message"]
		self.assertIs(message["is_error"], False)  # non-text values keep their type
		ticket = json.loads(message["content"])["ticket"]
		self.assertEqual(ticket["phone"], "[redacted:phone]")
		self.assertEqual(ticket["email"], "[redacted:email]")
		self.assertEqual(ticket["name"], "HD Ticket 0032")  # ticket IDs stay legible
		self.assertNotIn("555", response.get_data(as_text=True))
		self.assertNotIn("mail-leak", response.get_data(as_text=True))

	def test_a_refused_callback_error_leaves_as_the_code_only_body(self) -> None:
		# B-2 replaces the earlier "mask the error text": no raw error text leaves the Flow route at all.
		response = Response(
			json.dumps({"exc_type": "Forbidden", "exception": f"caller {PHONE} refused"}),
			status=403,
			mimetype="application/json",
		)
		with flow_origin():
			flow_guard.mask_callback_response(response)
		self.assertEqual(response.status_code, 403)
		body = json.loads(response.get_data(as_text=True))
		self.assertEqual(set(body), {"message"})
		self.assertEqual(set(body["message"]), {"content", "is_error"})
		self.assertEqual(json.loads(body["message"]["content"])["code"], "tool_error")
		self.assertNotIn("caller", response.get_data(as_text=True))

	def test_a_native_response_is_not_touched(self) -> None:
		body = json.dumps({"message": {"phone": PHONE}})
		response = Response(body, status=200, mimetype="application/json")
		with request_at(NATIVE_PATH):
			flow_guard.mask_callback_response(response)
		self.assertEqual(response.get_data(as_text=True), body)

	def test_a_body_that_cannot_be_masked_is_replaced_by_the_fixed_error(self) -> None:
		response = Response(f"not json {PHONE}", status=200, mimetype="text/plain")
		with flow_origin():
			flow_guard.mask_callback_response(response)
		out = response.get_data(as_text=True)
		self.assertNotIn("555", out)
		self.assertIn(FAILED_MARK, json.loads(out)["message"]["content"])
		self.assertTrue(json.loads(out)["message"]["is_error"])

	def test_the_three_acc_reports_run_synchronously_so_the_job_path_carries_no_report_result(self) -> None:
		# frappe.flow.daemon.callback runs a prepared report in a background job, whose result is posted by the daemon,
		# not in the callback response. None of the three ACC reports is prepared, so all their results are masked above.
		for report in nod_mcp.REPORT_FILTERS:  # every ACC report a Flow principal can reach, the assistant's two included
			with self.subTest(report=report):
				self.assertEqual(frappe.db.get_value("Report", report, "prepared_report"), 0)


class TestB2CodeOnlyErrors(FrappeTestCase):
	"""B-2 / SEC-24: every Flow callback error leaves as the one code-only body (a code and a correlation id), whatever the HTTP
	status and whatever the exception said. A name, a phone and an e-mail planted in the exception never leave."""

	CORRELATION = "corr-0123456789ab"
	CANARIES = ("Marjorie Quillfeather", "876 555 0142", "mq.canary@mail-leak.test", "Duplicate entry", "Traceback")

	def request(self, error: Exception | None = None, extra: dict | None = None) -> SimpleNamespace:
		return SimpleNamespace(error=error, extra=extra or {}, correlation_id=self.CORRELATION)

	def leave(self, response: Response, req: SimpleNamespace | None = None) -> bytes:
		with (
			flow_origin(),
			patch.object(boundary, "current_request", return_value=req),
			patch.object(boundary, "_correlation_id", return_value=self.CORRELATION),  # when no request was classified
		):
			flow_guard.mask_callback_response(response)
		return response.get_data()

	def assert_code_only(self, response: Response, req: SimpleNamespace | None, code: str) -> None:
		out = self.leave(response, req)
		self.assertEqual(out, flow_mask.error_body(code, self.CORRELATION))
		body = json.loads(out)
		self.assertEqual(set(body), {"message"})
		self.assertEqual(set(body["message"]), {"content", "is_error"})
		self.assertIs(body["message"]["is_error"], True)
		self.assertEqual(
			json.loads(body["message"]["content"]), {"code": code, "correlation_id": self.CORRELATION}
		)
		for canary in self.CANARIES:
			self.assertNotIn(canary, out.decode())

	def leaky(self, **fields: object) -> str:
		text = f"{self.CANARIES[0]} {self.CANARIES[1]} {self.CANARIES[2]} {self.CANARIES[3]} {self.CANARIES[4]}"
		return json.dumps({**{"exception": text, "exc_type": "ValidationError"}, **fields})

	def test_i_a_framework_4xx_keeps_its_status_and_loses_its_text(self) -> None:
		response = Response(self.leaky(), status=417, mimetype="application/json")
		self.assert_code_only(response, self.request(), "tool_error")
		self.assertEqual(response.status_code, 417)

	def test_ii_a_duplicate_entry_error_is_code_only(self) -> None:
		response = Response(self.leaky(exc_type="IntegrityError"), status=409, mimetype="application/json")
		self.assert_code_only(response, self.request(), "tool_error")

	def test_iii_an_unexpected_500_is_code_only(self) -> None:
		response = Response("Traceback (most recent call last): Marjorie Quillfeather", status=500)
		self.assert_code_only(response, self.request(), "tool_error")
		self.assertEqual(response.status_code, 500)

	def test_iv_a_boundary_error_uses_its_own_code(self) -> None:
		error = boundary.Forbidden("flow_tool_refused")
		error.args = (f"{self.CANARIES[0]} {self.CANARIES[1]}",)
		response = Response(self.leaky(), status=403, mimetype="application/json")
		self.assert_code_only(response, self.request(error), error.code)

	def test_v_http_200_with_a_caught_exception_and_req_error_is_code_only(self) -> None:
		content = json.dumps({"error": self.leaky()})
		response = _callback_response({"content": content, "is_error": False})
		self.assert_code_only(response, self.request(boundary.InvalidRequest("x")), "invalid_request")
		self.assertEqual(response.status_code, 200)

	def test_v_http_200_with_is_error_true_is_code_only(self) -> None:
		response = _callback_response({"content": self.leaky(), "is_error": True})
		self.assert_code_only(response, self.request(), "tool_error")

	def test_vi_a_framework_field_with_no_ai_request_is_code_only(self) -> None:
		for marker in ("exc", "exc_type", "_exc_source", "_server_messages", "_error_message", "_debug_messages"):
			with self.subTest(marker=marker):
				for body in (
					{marker: self.leaky(), "message": {"content": "{}"}},
					{"message": {"content": "{}", marker: self.leaky()}},
				):
					response = Response(json.dumps(body), status=200, mimetype="application/json")
					self.assert_code_only(response, None, "tool_error")

	def test_vii_a_request_dispatched_and_never_completed_is_code_only(self) -> None:
		response = _callback_response({"content": json.dumps({"rows": [self.leaky()]}), "is_error": False})
		self.assert_code_only(response, self.request(extra={"dispatched": True}), "tool_error")

	def test_a_completed_request_is_not_an_error(self) -> None:
		response = _callback_response({"content": json.dumps({"rows": [1]}), "is_error": False})
		out = self.leave(response, self.request(extra={"dispatched": True, "completed": True}))
		self.assertEqual(json.loads(json.loads(out)["message"]["content"]), {"rows": [1]})

	def test_an_error_code_that_is_not_a_plain_token_falls_back(self) -> None:
		error = boundary.Forbidden("x")
		error.code = f"{self.CANARIES[0]} {self.CANARIES[1]}"  # type: ignore[misc]
		response = Response(self.leaky(), status=403, mimetype="application/json")
		self.assert_code_only(response, self.request(error), "tool_error")

	def test_viii_a_failure_while_classifying_or_building_the_error_never_lets_the_body_leave(self) -> None:
		# MSK-11 at the hook (Opus review of PR #55, N-4): the body is replaced whatever step raises.
		plain = json.dumps({"message": {"content": self.CANARIES[0], "ok": True}})
		cases = (
			(patch.object(flow_guard, "_callback_error_code", side_effect=RuntimeError("boom")), self.leaky(), 500),
			(patch.object(boundary, "_correlation_id", side_effect=RuntimeError("boom")), self.leaky(), 500),
			(patch.object(flow_mask, "mask_callback_body", side_effect=RuntimeError("boom")), plain, 200),
		)
		for patched, body, status in cases:
			# AUD-04: the id is made once per request and kept on ``frappe.local``; this test stands for three separate
			# requests, so no id made by an earlier case or test may stand in for the one that fails to be made.
			frappe.local.flow_correlation_id = None
			response = Response(body, status=status, mimetype="application/json")
			with flow_origin(), patch.object(boundary, "current_request", return_value=None), patched:
				flow_guard.mask_callback_response(response)
			self.assertEqual(response.get_data(), flow_mask.FAILED_BODY)
			for canary in self.CANARIES:
				self.assertNotIn(canary, response.get_data().decode())

	def test_a_native_error_is_not_touched(self) -> None:
		body = self.leaky()
		response = Response(body, status=500, mimetype="application/json")
		with request_at(NATIVE_PATH), patch.object(boundary, "current_request", return_value=None):
			flow_guard.mask_callback_response(response)
		self.assertEqual(response.get_data(as_text=True), body)

	def test_a_version_survives_the_callback_end_to_end(self) -> None:
		version = "2026-12-10 10:04:05.123456"
		content = json.dumps({"ticket": {"version": version, "expected_version": version, "subject": "Bob Ray"}})
		response = _callback_response({"content": content, "is_error": False})
		out = self.leave(response, None)
		ticket = json.loads(json.loads(out)["message"]["content"])["ticket"]
		self.assertEqual(ticket["version"], version)
		self.assertEqual(ticket["expected_version"], version)
		self.assertEqual(ticket["subject"], "[subject withheld]")
		self.assertNotIn("Bob Ray", out.decode())


class TestI10FlowRateLimit(_Audited):
	"""SEC-22 (rewritten) and SEC-33 (M-3): one counting point, at the entry of ``gate``. Every callback of an ACC principal
	is one charge: an allowed one, a refused one (allowlist, pilot, execution or Trigger) and a ``confirm``. Nothing else
	counts."""

	def setUp(self) -> None:
		super().setUp()
		self.owner = self.new_owner()
		self.source = "Manual"
		patches = [
			patch.object(flow_guard, "_session", side_effect=lambda _sid: (self.owner, self.source, AGENT)),
			patch.object(frappe, "get_roles", side_effect=lambda _user=None: [MANAGER]),
			patch.object(flow_guard, "admission_refusal", return_value=None),
			patch.object(flow_guard, "_agent_tool_rows", return_value=GENUINE_TOOLS),
		]
		for item in patches:
			item.start()
			self.addCleanup(item.stop)
		mask_available(self)
		self.addCleanup(setattr, frappe.local, "flow_report_read", None)

	def new_owner(self) -> str:
		return f"flow-{unique('rl')}@example.test"

	def report(self) -> tuple[str, dict]:
		return "run_report", {"report_name": "AI Team Queue"}

	def run_as(self, owner: str, tool: str | None = None, args: dict | None = None, **extra: object) -> None:
		"""One Flow tool callback as ``owner``: the gate, as Frappe runs it for the callback request."""
		default_tool, default_args = self.report()
		form = {
			"callback_type": "tool",
			"session_id": "FS-TEST",
			"tool": tool or default_tool,
			"args": args if args is not None else default_args,
			**extra,
		}
		self.owner = owner
		with flow_origin(form), patch.object(frappe, "session", SimpleNamespace(user=owner)):
			flow_guard.gate()

	def refused(self, code: str, *a: object, **k: object) -> None:
		with self.assertRaises(flow_guard.FlowToolRefused) as caught:
			self.run_as(*a, **k)  # type: ignore[arg-type]
		self.assertEqual(caught.exception.code, "flow_tool_refused")
		self.assertEqual(self.log_action.call_args.kwargs["result_code"], code)

	def exhausted(self, owner: str) -> None:
		self.log_action.reset_mock()
		with self.assertRaises(flow_guard.FlowRateLimited) as caught:
			self.run_as(owner)
		self.assertEqual(caught.exception.code, "flow_rate_limited")
		kwargs = self.log_action.call_args.kwargs
		self.assertEqual(kwargs["action"], "flow.tool_refused")
		self.assertEqual(kwargs["result_code"], "flow_rate_limited")
		self.assertEqual(kwargs["details"], {"tool": "run_report", "method": None, "refusal": "flow_rate_limited"})

	def test_n_attempts_are_counted_whatever_refuses_them_and_the_next_is_rate_limited(self) -> None:
		owner = self.new_owner()
		with patch.dict(frappe.conf, {"ai_call_center_flow_rate_limit": 5}):
			self.run_as(owner)  # 1: allowed
			self.refused(  # 2: refused by the allowlist (refusal_for)
				"flow_target_not_allowed", owner, "call_api", {"method": APPROVE_ACTION, "args": {}}
			)
			with patch.object(flow_guard, "_pilot_refusal", return_value="flow_pilot_refused"):
				self.refused("flow_pilot_refused", owner)  # 3: refused by the pilot policy
			with patch.object(flow_guard, "execution_refusal", return_value="flow_tool_identity_refused"):
				self.refused("flow_tool_identity_refused", owner)  # 4: refused by execution_refusal
			self.run_as(owner, mode="confirm")  # 5: a confirm is a callback like any other
			self.exhausted(owner)  # 6: the budget is spent

	def test_a_trigger_session_and_a_refused_admission_are_counted_before_they_refuse(self) -> None:
		owner = self.new_owner()
		with patch.dict(frappe.conf, {"ai_call_center_flow_rate_limit": 2}):
			self.source = "Trigger"
			self.refused("flow_trigger_refused", owner)  # 1
			self.source = "Manual"
			with patch.object(flow_guard, "admission_refusal", return_value=("flow_session_refused", 0)):
				self.refused("flow_session_refused", owner)  # 2
			self.exhausted(owner)

	def test_a_refused_callback_is_counted_even_when_it_is_the_last_one(self) -> None:
		owner = self.new_owner()
		with patch.dict(frappe.conf, {"ai_call_center_flow_rate_limit": 1}):
			self.refused("flow_tool_not_allowed", owner, "read_records", {})
			self.exhausted(owner)

	def test_a_confirm_and_execute_pair_costs_exactly_two(self) -> None:
		owner = self.new_owner()
		with patch.dict(frappe.conf, {"ai_call_center_flow_rate_limit": 2}):
			self.run_as(owner, mode="confirm")
			self.run_as(owner, mode="execute")
			self.exhausted(owner)

	def test_a_report_a_detail_and_a_proposal_each_cost_one(self) -> None:
		owner = self.new_owner()
		with patch.dict(frappe.conf, {"ai_call_center_flow_rate_limit": 3}):
			self.run_as(owner)  # a report: 1
			# T5: both are Flow targets now, with Nod's supervisor row, so this manager-only owner is refused ``role_missing``
			# (after the count): each is still one charge.
			self.refused(  # a ticket detail (refused on the role): 1
				"role_missing", owner, "call_api", {"method": TICKET_DETAIL, "args": {}}
			)
			self.refused(  # a proposal (refused on the role): 1
				"role_missing", owner, "call_api", {"method": REQUEST_ACTION, "args": {}}
			)
			self.exhausted(owner)

	def test_the_count_happens_once_per_callback(self) -> None:
		owner = self.new_owner()
		with (
			patch.dict(frappe.conf, {"ai_call_center_flow_rate_limit": 50}),
			patch.object(flow_guard, "_count_flow_tool_run", wraps=flow_guard._count_flow_tool_run) as counter,
		):
			self.run_as(owner)
			self.assertEqual(counter.call_count, 1)
			self.refused("flow_target_not_allowed", owner, "call_api", {"method": APPROVE_ACTION, "args": {}})
			self.assertEqual(counter.call_count, 2)
			self.run_as(owner, mode="confirm")
			self.assertEqual(counter.call_count, 3)

	def test_no_count_before_the_route_token_shape_and_session_checks(self) -> None:
		owner = self.new_owner()
		with (
			patch.dict(frappe.conf, {"ai_call_center_flow_rate_limit": 1}),
			patch.object(flow_guard, "_count_flow_tool_run") as counter,
		):
			with self.assertRaises(flow_guard.FlowCallbackRefused):  # a wrong token
				with flow_origin(token="wrong"), patch.object(frappe, "session", SimpleNamespace(user=owner)):
					flow_guard.gate()
			with flow_origin({"callback_type": "run_ended", "session_id": "FS-TEST"}):  # not a tool callback
				flow_guard.gate()
			counter.assert_not_called()

	def test_owners_are_isolated_and_the_nod_mcp_budget_is_untouched(self) -> None:
		first, second = self.new_owner(), self.new_owner()
		with (
			patch.dict(frappe.conf, {"ai_call_center_flow_rate_limit": 1}),
			patch.object(nod_mcp, "_count_nod_mcp_request") as nod_counter,
		):
			self.run_as(first)
			self.exhausted(first)
			self.run_as(second)  # a fresh budget: no refusal
			nod_counter.assert_not_called()

	def test_a_principal_without_an_acc_role_is_not_counted(self) -> None:
		owner = self.new_owner()
		with (
			patch.dict(frappe.conf, {"ai_call_center_flow_rate_limit": 1}),
			patch.object(frappe, "get_roles", side_effect=lambda _user=None: ["System Manager"]),
			patch.object(flow_guard, "_count_flow_tool_run") as counter,
		):
			for _ in range(3):
				# Not restricted by the ACC allowlist, so no budget is spent. T5(a): the Nod principal rules run for every ACC
				# tool call, so this System Manager (a protected-field reader) is refused after the allowlist, never counted.
				self.refused("nod_principal_reads_protected_fields", owner)
			counter.assert_not_called()

	def test_the_previous_user_is_restored_after_the_count(self) -> None:
		owner = self.new_owner()
		previous = f"prev-{unique('rl')}@example.test"
		seen: list[str] = []
		session = SimpleNamespace(user=previous)
		with (
			patch.object(frappe, "session", session),
			patch.object(
				flow_guard, "_count_flow_tool_run", side_effect=lambda: seen.append(session.user)
			),
		):
			self.assertTrue(flow_guard._within_flow_rate_limit(owner))
		self.assertEqual(seen, [owner])  # the counter sees the owner
		self.assertEqual(session.user, previous)  # and the user is back, also when the budget is spent
		with (
			patch.object(frappe, "session", session),
			patch.object(flow_guard, "_count_flow_tool_run", side_effect=frappe.RateLimitExceededError),
		):
			self.assertFalse(flow_guard._within_flow_rate_limit(owner))
		self.assertEqual(session.user, previous)

	def test_the_default_budget_is_conservative_and_site_config_overrides_it(self) -> None:
		with patch.dict(frappe.conf):
			frappe.conf.pop("ai_call_center_flow_rate_limit", None)
			self.assertEqual(flow_guard.flow_rate_limit(), flow_guard.DEFAULT_FLOW_RATE_LIMIT)
			self.assertEqual(flow_guard.DEFAULT_FLOW_RATE_LIMIT, 30)
			frappe.conf["ai_call_center_flow_rate_limit"] = 7
			self.assertEqual(flow_guard.flow_rate_limit(), 7)


class TestTheRateCountKeepsTheRequest(_Audited):
	"""Opus review of PR #55, F-2. The gate runs as an auth hook, before Frappe's handler. ``frappe.set_user`` (Frappe 16.65)
	replaces ``frappe.local.form_dict`` with an empty dict and resets ``session.sid``, so a count made through it left Flow's
	``callback()`` with no arguments and lost the report clamp and the live-only flag. Nothing here patches ``set_user`` or the
	counter: the real native rate limiter counts, for a fresh owner."""

	def setUp(self) -> None:
		super().setUp()
		self.owner = f"flow-{unique('keep')}@example.test"
		patches = [
			patch.object(flow_guard, "_session", side_effect=lambda _sid: (self.owner, "Manual", AGENT)),
			patch.object(frappe, "get_roles", side_effect=lambda _user=None: [MANAGER]),
			patch.object(flow_guard, "admission_refusal", return_value=None),
			patch.object(flow_guard, "_agent_tool_rows", return_value=GENUINE_TOOLS),
		]
		for item in patches:
			item.start()
			self.addCleanup(item.stop)
		mask_available(self)
		self.addCleanup(setattr, frappe.local, "flow_report_read", None)

	def form(self, tool: str, args: dict) -> dict:
		return {"callback_type": "tool", "session_id": "FS-TEST", "tool": tool, "args": args}

	def test_the_count_leaves_the_form_the_session_and_the_gates_own_changes_alone(self) -> None:
		report = {"report_name": "AI Team Queue", "filters": {}}
		for form, check in (
			(
				self.form("call_api", {"method": "frappe.desk.query_report.run", "args": dict(report)}),
				lambda args: self.assertIs(args["args"]["ignore_prepared_report"], True),  # the live-only flag
			),
			(
				self.form("run_report", {**report, "limit": 100000}),
				lambda args: self.assertEqual(args["limit"], flow_guard.FLOW_REPORT_MAX_LIMIT),  # the clamp
			),
		):
			with flow_origin(form), patch.object(frappe, "set_user", wraps=frappe.set_user) as set_user:
				form_dict, user, sid = frappe.local.form_dict, frappe.session.user, frappe.local.session.sid
				flow_guard.gate()
				set_user.assert_not_called()
				self.assertIs(frappe.local.form_dict, form_dict)  # the same dict, not an empty one
				self.assertEqual(frappe.local.form_dict["callback_type"], "tool")
				self.assertEqual(frappe.local.form_dict["session_id"], "FS-TEST")
				self.assertEqual(frappe.local.form_dict["tool"], form["tool"])
				check(frappe.local.form_dict["args"])  # what Flow will dispatch
				self.assertEqual(frappe.session.user, user)
				self.assertEqual(frappe.local.session.sid, sid)

	def test_the_real_counter_counts_and_the_state_survives_the_refusal_too(self) -> None:
		args = {"report_name": "AI Team Queue"}
		with (
			patch.dict(frappe.conf, {"ai_call_center_flow_rate_limit": 2}),
			flow_origin(self.form("run_report", args)),
			patch.object(frappe, "set_user", wraps=frappe.set_user) as set_user,
		):
			form_dict, user, sid = frappe.local.form_dict, frappe.session.user, frappe.local.session.sid
			flow_guard.gate()
			flow_guard.gate()
			with self.assertRaises(flow_guard.FlowRateLimited):  # the real limiter: the third callback is refused
				flow_guard.gate()
			set_user.assert_not_called()
			self.assertIs(frappe.local.form_dict, form_dict)
			self.assertEqual(frappe.local.form_dict["args"], args)
			self.assertEqual(frappe.session.user, user)
			self.assertEqual(frappe.local.session.sid, sid)
