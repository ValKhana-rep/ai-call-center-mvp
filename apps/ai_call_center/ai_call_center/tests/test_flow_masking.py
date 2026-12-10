"""I10 (Gate A G-49 / R16 parity, R11): Flow tool results leave with contacts masked, and an ACC principal's Flow tool
runs are rate limited with a names-only audit row.

* A Flow harness callback response is masked by ``flow_guard.mask_callback_response`` (run from ``boundary.after_request``);
  other responses are left alone; a body that cannot be masked becomes the fixed error body.
* ``flow_guard.gate`` counts each Flow tool run of an ACC principal against a per-user budget (``ai_call_center_flow_rate_limit``,
  default 30 a minute); a refusal raises ``FlowRateLimited`` and writes ``flow.tool_refused`` with names only.
* The three ACC reports run synchronously (``prepared_report`` 0), so no Flow result leaves through the background job path.

Pure masking cases with adversarial formats live in ``tests/test_flow_masking.py`` (root suite). Contact values here are
synthetic (``+1 876 555 01xx``, ``@mail-leak.test``); nothing is sent.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase
from werkzeug.wrappers import Response

from ai_call_center import boundary, flow_guard, flow_pilot_policy
from ai_call_center.tests.support import unique
from ai_call_center.tests.test_flow_guard import (
	NATIVE_PATH,
	SUPERVISOR,
	TICKET_DETAIL,
	flow_origin,
	request_at,
)

PHONE = "+1 876 555 0199"
EMAIL = "jo.contact@mail-leak.test"
FAILED_MARK = "flow_output_masking_failed"


def _callback_response(message: dict) -> Response:
	return Response(json.dumps({"message": message}), status=200, mimetype="application/json")


class TestI10ResponseMasking(FrappeTestCase):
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

	def test_a_refused_callback_error_body_is_masked_too(self) -> None:
		response = Response(
			json.dumps({"exc_type": "Forbidden", "exception": f"caller {PHONE} refused"}),
			status=403,
			mimetype="application/json",
		)
		with flow_origin():
			flow_guard.mask_callback_response(response)
		self.assertEqual(response.status_code, 403)
		body = json.loads(response.get_data(as_text=True))
		self.assertEqual(body["exception"], "caller [redacted:phone] refused")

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
		for report in (flow_pilot_policy.TEAM_QUEUE, flow_pilot_policy.OPERATIONS_KPIS, flow_pilot_policy.STAFFING):
			with self.subTest(report=report):
				self.assertEqual(frappe.db.get_value("Report", report, "prepared_report"), 0)


class TestI10FlowRateLimit(FrappeTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.roles = [SUPERVISOR]
		patches = [
			patch.object(flow_guard, "_session", side_effect=lambda _sid: (self.owner, "Manual")),
			patch.object(frappe, "get_roles", side_effect=lambda _user=None: list(self.roles)),
			patch.object(frappe, "set_user"),
			patch.object(boundary, "_commit_audit", side_effect=lambda write: write()),
		]
		self.log_action = MagicMock(name="log_action")
		patches.append(patch.object(boundary, "log_action", self.log_action))
		for item in patches:
			item.start()
			self.addCleanup(item.stop)
		self.owner = self.new_owner()

	def new_owner(self) -> str:
		return f"flow-{unique('rl')}@example.test"

	def run_as(self, owner: str, tool: str = "call_api", args: dict | None = None) -> None:
		"""One Flow tool run as ``owner``: the gate, as Frappe runs it for the callback request."""
		form = {
			"callback_type": "tool",
			"session_id": "FS-TEST",
			"tool": tool,
			"args": args if args is not None else {"method": TICKET_DETAIL, "args": {"ticket_id": "HD Ticket 0032"}},
		}
		self.owner = owner
		with flow_origin(form), patch.object(frappe, "session", SimpleNamespace(user=owner)):
			flow_guard.gate()

	def test_the_budget_is_counted_per_run_and_a_refused_run_is_audited_with_names_only(self) -> None:
		owner = self.new_owner()
		with patch.dict(frappe.conf, {"ai_call_center_flow_rate_limit": 2}):
			self.run_as(owner)
			self.run_as(owner)
			with self.assertRaises(flow_guard.FlowRateLimited) as caught:
				self.run_as(owner)
		self.assertEqual(caught.exception.code, "flow_rate_limited")
		kwargs = self.log_action.call_args.kwargs
		self.assertEqual(kwargs["action"], "flow.tool_refused")
		self.assertEqual(kwargs["result_code"], "flow_rate_limited")
		self.assertEqual(
			kwargs["details"], {"tool": "call_api", "method": TICKET_DETAIL, "refusal": "flow_rate_limited"}
		)
		self.assertNotIn("HD Ticket 0032", str(kwargs["details"]))  # the arguments never reach the audit row

	def test_another_user_has_a_budget_of_their_own(self) -> None:
		first, second = self.new_owner(), self.new_owner()
		with patch.dict(frappe.conf, {"ai_call_center_flow_rate_limit": 1}):
			self.run_as(first)
			with self.assertRaises(flow_guard.FlowRateLimited):
				self.run_as(first)
			self.run_as(second)  # a fresh budget: no refusal

	def test_a_principal_without_an_acc_role_is_not_counted(self) -> None:
		owner = self.new_owner()
		self.roles = ["System Manager"]
		with patch.dict(frappe.conf, {"ai_call_center_flow_rate_limit": 1}):
			for _ in range(3):
				self.run_as(owner)  # not restricted by the ACC gate, so no budget is spent
		self.log_action.assert_not_called()

	def test_the_default_budget_is_conservative_and_site_config_overrides_it(self) -> None:
		with patch.dict(frappe.conf):
			frappe.conf.pop("ai_call_center_flow_rate_limit", None)
			self.assertEqual(flow_guard.flow_rate_limit(), flow_guard.DEFAULT_FLOW_RATE_LIMIT)
			self.assertEqual(flow_guard.DEFAULT_FLOW_RATE_LIMIT, 30)
			frappe.conf["ai_call_center_flow_rate_limit"] = 7
			self.assertEqual(flow_guard.flow_rate_limit(), 7)
