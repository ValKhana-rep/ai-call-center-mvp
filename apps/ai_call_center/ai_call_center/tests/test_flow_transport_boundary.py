"""FLOW-PARITY commit 1, Part A (T6 to T9, T17), method side: what the boundary does with a ``flow`` authorization, and what
leaves the server.

The gate (``test_flow_transport_gate``) mints the authorization; here it is minted by hand and a throw-away covered method is
called in-process under a simulated Flow callback request, so the single use (T6), the argument binding (T7), the
dispatched/completed marks (T7, T9), the audit rows (AUD-01 to AUD-03), the journal key (T8) and the result-shape check on the
callback response (T17, EGR-06) are each proved on their own. No Flow app is installed on the test site. Negative cases come
first, and nothing is skipped (CI refuses skips).

Design ids (FLOW-PARITY-DESIGN Rev 3.5 §3): SEC-17, SEC-24, SEC-25, SEC-41a to SEC-41c, AUD-01 to AUD-03, EGR-06, FA-15.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import frappe

from ai_call_center import boundary, flow_context, flow_guard, flow_mask, flow_transport, journal
from ai_call_center.ai_call_center.report.ai_operations_kpis import ai_operations_kpis
from ai_call_center.ai_call_center.report.ai_staffing_suggestion import ai_staffing_suggestion
from ai_call_center.ai_call_center.report.ai_team_queue import ai_team_queue
from ai_call_center.api import management_read
from ai_call_center.boundary import AI_RECEPTIONIST, ai_method, text
from ai_call_center.tests.support import unique
from ai_call_center.tests.test_boundary import BoundaryTestCase
from ai_call_center.tests.test_flow_guard import FLOW_PATH, OWNER, flow_origin, request_at

KEY = "flow-key-0001-aaaaaaaa"
TICKET_DETAIL = "ai_call_center.api.management_read.ticket_detail"
REQUEST_ACTION = "ai_call_center.api.management.request_action"
QUERY_REPORT = flow_transport.QUERY_REPORT
TICKET_CONTEXT = flow_transport.TICKET_CONTEXT


class FlowBoundaryCase(BoundaryTestCase):
	"""Two throw-away covered methods (one keyed) registered for the test only, the audit and the commit captured."""

	def setUp(self) -> None:
		super().setUp()
		self.log_action = self.patched(boundary, "log_action")
		self.commit = self.patched(boundary, "_commit_inside_boundary")
		self.patched(boundary, "_commit_audit", side_effect=lambda write: (write(), True)[1])
		self.patched(boundary, "_audit_nod_read")
		self.ran: list[str] = []
		self.raises: BaseException | None = None
		self.plain = self.register(keyed=False)
		self.keyed = self.register(keyed=True)
		user = patch.dict(frappe.local.session, {"user": OWNER})
		user.start()
		self.addCleanup(user.stop)

	def patched(self, target: Any, name: str, **kwargs: Any) -> MagicMock:
		replacement = patch.object(target, name, **kwargs)
		started = replacement.start()
		self.addCleanup(replacement.stop)
		return started

	def register(self, *, keyed: bool) -> Any:
		ran = self.ran
		case = self

		@ai_method(roles=(AI_RECEPTIONIST,), methods=("POST",), fields={"title": text(1, 140)}, keyed=keyed)
		def flow_probe(title: str) -> dict[str, Any]:
			if case.raises is not None:
				raise case.raises
			ran.append(title)
			return {"title": title}

		def unregister() -> None:
			boundary.REGISTRY.pop(flow_probe, None)
			frappe.whitelisted.discard(flow_probe)
			frappe.allowed_http_methods_for_whitelisted_func.pop(flow_probe, None)

		self.addCleanup(unregister)
		return flow_probe

	def mint(
		self,
		method: Any,
		args: dict[str, Any],
		*,
		key: str | None = None,
		principal: str = OWNER,
		authorized: bool = True,
		**extra: Any,
	) -> boundary.AIRequest:
		spec = boundary.REGISTRY[method]
		req = boundary.AIRequest(
			method=spec.name,
			route="flow",
			canonical=True,
			correlation_id=unique("corr"),
			principal=principal,
			role=AI_RECEPTIONIST,
			spec=spec,
			authorized=authorized,
			idempotency_key=key,
			extra={"tool": "call_api", "target": spec.name, "args_fp": boundary.flow_args_fp(args), **extra},
		)
		frappe.local.ai_request = req
		return req

	def call(self, method: Any, **kwargs: Any) -> Any:
		with request_at(FLOW_PATH, {}, {}):
			return method(**kwargs)

	def refuse(self, req: boundary.AIRequest, method: Any, **kwargs: Any) -> None:
		with self.assertRaises(boundary.RouteNotSupported) as caught:
			self.call(method, **kwargs)
		self.assertEqual(caught.exception.reason, "route_not_authorized")
		self.assertIs(req.error, caught.exception)
		self.assertEqual(self.ran, [], "the method body must not have run")


class TestSingleUse(FlowBoundaryCase):
	"""T6 (SEC-25): the authorization is used once, by the principal it was minted for."""

	def test_a_second_call_on_the_same_authorization_is_refused(self) -> None:
		req = self.mint(self.plain, {"title": "a"})
		first = self.call(self.plain, title="a")
		self.assertEqual(first["data"], {"title": "a"})
		self.assertEqual(self.ran, ["a"])
		with self.assertRaises(boundary.RouteNotSupported) as caught:
			self.call(self.plain, title="a")
		self.assertEqual(caught.exception.reason, "route_not_authorized")
		self.assertEqual(self.ran, ["a"], "the second call must not run the body")
		self.assertTrue(req.extra["dispatched"])

	def test_another_session_user_is_refused_and_does_not_consume_it(self) -> None:
		req = self.mint(self.plain, {"title": "a"})
		with patch.dict(frappe.local.session, {"user": "someone.else@example.test"}):
			self.refuse(req, self.plain, title="a")
		self.assertFalse(req.extra.get("dispatched"))

	def test_an_authorization_that_was_not_minted_by_the_gate_is_refused(self) -> None:
		req = self.mint(self.plain, {"title": "a"}, authorized=False)
		self.refuse(req, self.plain, title="a")

	def test_an_authorization_for_another_method_is_refused(self) -> None:
		req = self.mint(self.plain, {"title": "a"})
		self.refuse(req, self.keyed, title="a")

	def test_no_request_state_at_all_is_refused_as_an_unauthorized_route(self) -> None:
		frappe.local.ai_request = None
		with self.assertRaises(boundary.RouteNotSupported):
			self.call(self.plain, title="a")
		self.assertEqual(self.ran, [])
		self.assertEqual(frappe.local.ai_request.route, "other")

	def test_a_use_marks_dispatched_before_the_body_and_completed_after_the_commit(self) -> None:
		req = self.mint(self.plain, {"title": "a"})
		seen: list[Any] = []
		self.commit.side_effect = lambda: seen.append(
			(req.extra.get("dispatched"), req.extra.get("completed"))
		)
		self.call(self.plain, title="a")
		self.assertEqual(seen, [(True, None)])
		self.assertTrue(req.extra["completed"])

	def test_a_failed_commit_leaves_the_call_dispatched_and_not_completed(self) -> None:
		req = self.mint(self.plain, {"title": "a"})
		self.commit.side_effect = RuntimeError("commit failed: needle")
		with self.assertRaises(boundary.InternalError):
			self.call(self.plain, title="a")
		self.assertTrue(req.extra["dispatched"])
		self.assertFalse(req.extra.get("completed"))


class TestArgumentBinding(FlowBoundaryCase):
	"""T7 (SEC-41a to SEC-41c, SEC-24): the authorized arguments are the arguments that run, key included."""

	def test_changed_arguments_are_refused(self) -> None:
		req = self.mint(self.plain, {"title": "a"})
		self.refuse(req, self.plain, title="b")

	def test_an_added_field_is_refused_before_field_validation(self) -> None:
		req = self.mint(self.plain, {"title": "a"})
		self.refuse(req, self.plain, title="a", extra_field="x")

	def test_a_removed_argument_is_refused(self) -> None:
		req = self.mint(self.plain, {"title": "a"})
		self.refuse(req, self.plain)

	def test_an_argument_that_cannot_be_fingerprinted_is_refused(self) -> None:
		req = self.mint(self.plain, {"title": "a"})
		self.refuse(req, self.plain, title=object())

	def test_a_key_on_an_unkeyed_row_is_refused(self) -> None:
		req = self.mint(self.plain, {"title": "a"})
		self.refuse(req, self.plain, title="a", idempotency_key=KEY)

	def test_the_key_must_equal_the_validated_one(self) -> None:
		for given in (None, "", "another-key-1234", KEY + "x", 12345, ["k"]):
			with self.subTest(given=given):
				frappe.local.ai_request = None
				req = self.mint(self.keyed, {"title": "a"}, key=KEY)
				kwargs: dict[str, Any] = {"title": "a"}
				if given is not None:
					kwargs["idempotency_key"] = given
				self.refuse(req, self.keyed, **kwargs)

	def test_the_matching_key_and_arguments_run_once(self) -> None:
		req = self.mint(self.keyed, {"title": "a"}, key=KEY)
		result = self.call(self.keyed, title="a", idempotency_key=KEY)
		self.assertEqual(result["status"], "ok")
		self.assertEqual(result["correlation_id"], req.correlation_id)
		self.assertEqual(result["data"], {"title": "a"})
		self.assertEqual(self.ran, ["a"])

	def test_the_key_is_not_part_of_the_fingerprint_and_the_transport_field_is_ignored(self) -> None:
		req = self.mint(self.keyed, {"title": "a", "idempotency_key": "ignored"}, key=KEY)
		self.call(self.keyed, title="a", idempotency_key=KEY, cmd="ai_call_center.x")
		self.assertTrue(req.extra["completed"])

	def test_a_refused_binding_has_consumed_the_authorization(self) -> None:
		req = self.mint(self.plain, {"title": "a"})
		self.refuse(req, self.plain, title="b")
		with self.assertRaises(boundary.RouteNotSupported):
			self.call(self.plain, title="a")  # the right arguments cannot reuse it
		self.assertEqual(self.ran, [])


class TestBodyFailures(FlowBoundaryCase):
	"""T7 (B-2): a failure of the body is recorded as a code only, whatever the exception said."""

	def test_a_framework_4xx_records_a_code_only_signal_and_keeps_the_exception(self) -> None:
		req = self.mint(self.plain, {"title": "a"})
		self.raises = frappe.PermissionError("secret text: needle")
		with self.assertRaises(frappe.PermissionError):
			self.call(self.plain, title="a")
		self.assertIsInstance(req.error, boundary.BoundaryError)
		self.assertEqual(req.error.reason, "method_error")
		self.assertNotIn("needle", str(req.error))
		self.assertFalse(req.extra.get("completed"))

	def test_a_boundary_refusal_keeps_its_own_code(self) -> None:
		req = self.mint(self.plain, {"title": ""})
		with self.assertRaises(boundary.InvalidRequest):
			self.call(self.plain, title="")
		self.assertEqual(req.error.reason, "missing_field")

	def test_an_unexpected_failure_is_an_internal_error_without_the_message(self) -> None:
		req = self.mint(self.plain, {"title": "a"})
		self.raises = RuntimeError("database detail: needle")
		with self.assertRaises(boundary.InternalError) as caught:
			self.call(self.plain, title="a")
		self.assertNotIn("needle", str(caught.exception))
		self.assertIs(req.error, caught.exception)
		self.assertFalse(req.extra.get("completed"))


class TestAuditRows(FlowBoundaryCase):
	"""T9 (AUD-01 to AUD-03): one names-only row for a refused or incomplete call; no envelope rewrite on the flow route."""

	def after(self, status: int = 200) -> MagicMock:
		response = MagicMock()
		response.status_code = status
		response.headers = {}
		with request_at(FLOW_PATH, {}, {}):
			boundary._after_request(response, frappe.local.request)
		return response

	def test_a_dispatched_call_that_never_completed_is_audited_as_incomplete(self) -> None:
		req = self.mint(self.plain, {"title": "a"})
		req.extra["dispatched"] = True
		response = self.after(200)
		self.assertIsInstance(req.error, boundary.InternalError)
		self.assertEqual(req.error.reason, "flow_call_not_completed")
		self.log_action.assert_called_once()
		kwargs = self.log_action.call_args.kwargs
		self.assertEqual(kwargs["reason"], "flow_call_not_completed")
		self.assertEqual(kwargs["correlation_id"], req.correlation_id)
		self.assertEqual(kwargs["actor"], OWNER)
		response.set_data.assert_not_called()  # the callback framing is kept; the body is the gate layer's

	def test_a_completed_call_writes_no_failure_row(self) -> None:
		req = self.mint(self.plain, {"title": "a"})
		self.call(self.plain, title="a")
		self.after(200)
		self.assertIsNone(req.error)
		self.log_action.assert_not_called()

	def test_a_call_never_dispatched_writes_nothing_on_success(self) -> None:
		req = self.mint(self.plain, {"title": "a"})
		self.after(200)
		self.assertIsNone(req.error)
		self.log_action.assert_not_called()

	def test_the_row_never_carries_the_fingerprint_or_the_marks(self) -> None:
		req = self.mint(self.plain, {"title": "needle"}, tool="call_api")
		req.extra["dispatched"] = True
		self.after(200)
		details = self.log_action.call_args.kwargs["details"]
		self.assertEqual(details["route"], "flow")
		self.assertEqual(details["tool"], "call_api")
		self.assertEqual(details["target"], req.method)
		for private in boundary.FLOW_PRIVATE_EXTRA:
			self.assertNotIn(private, details)
		self.assertNotIn(boundary.flow_args_fp({"title": "needle"}), str(self.log_action.call_args))
		self.assertNotIn("needle", str(self.log_action.call_args))

	def test_a_refused_call_is_audited_without_rewriting_the_flow_body(self) -> None:
		req = self.mint(self.plain, {"title": "a"})
		with self.assertRaises(boundary.RouteNotSupported):
			self.call(self.plain, title="b")
		response = self.after(403)
		self.log_action.assert_called_once()
		self.assertEqual(self.log_action.call_args.kwargs["reason"], "route_not_authorized")
		self.assertIs(boundary.current_request(), req)
		response.set_data.assert_not_called()
		response.get_data.assert_not_called()

	def test_a_result_withheld_by_the_shape_check_is_audited_as_a_refusal(self) -> None:
		"""T17 (S-2): a result the shape check replaces is one refusal row, ``flow_result_shape``, never an X-08 read."""
		req = self.mint(self.plain, {"title": "a"})
		args = {"method": TICKET_DETAIL, "args": {"ticket_id": "1"}}
		form = {
			"callback_type": "tool",
			"session_id": "FS-TEST",
			"tool": "call_api",
			"args": args,
			"mode": "execute",
		}
		response = FakeResponse(wire(call_api_result({**TICKET_DATA, "customer_email": "x"})))
		response.headers = {}
		with flow_origin(form):
			boundary.after_request(response, frappe.local.request)
		self.assertEqual(
			response.data, flow_mask.error_body(flow_transport.ERROR_RESULT_SHAPE, req.correlation_id)
		)
		self.log_action.assert_called_once()
		kwargs = self.log_action.call_args.kwargs
		self.assertEqual(kwargs["result_code"], flow_transport.ERROR_RESULT_SHAPE)
		self.assertEqual(kwargs["outcome"], "denied")
		boundary._audit_nod_read.assert_not_called()

	def test_a_report_result_withheld_by_the_shape_check_is_one_refusal_row(self) -> None:
		"""T17 (S-2, review r1): a report the shape check withholds mints no request, and leaves exactly one
		``flow_result_shape`` refusal row (names only), never the report read row."""
		args = {"report_name": "AI Team Queue", "filters": {"team": "A"}}
		frappe.local.ai_request = None
		frappe.local.flow_report_read = flow_guard._report_read_intent(OWNER, "run_report", args)
		rows = [{"ticket": "0001", "customer": "x"}]
		body = {"columns": QUEUE_REPORT["columns"], "row_count": 1, "rows": rows}
		response = FakeResponse(wire(body))
		response.headers = {}
		form = {
			"callback_type": "tool",
			"session_id": "FS-TEST",
			"tool": "run_report",
			"args": args,
			"mode": "execute",
		}
		with flow_origin(form):
			boundary.after_request(response, frappe.local.request)
		self.log_action.assert_called_once()
		kwargs = self.log_action.call_args.kwargs
		self.assertEqual(kwargs["action"], flow_guard.FLOW_AUDIT_ACTION)
		self.assertEqual(kwargs["result_code"], flow_transport.ERROR_RESULT_SHAPE)
		self.assertEqual(kwargs["outcome"], "denied")
		self.assertEqual(kwargs["actor"], OWNER)
		self.assertEqual(kwargs["details"]["report"], "AI Team Queue")
		self.assertEqual(
			response.data, flow_mask.error_body(flow_transport.ERROR_RESULT_SHAPE, kwargs["correlation_id"])
		)
		self.assertIsNone(frappe.local.flow_report_read)
		boundary._audit_nod_read.assert_not_called()
		# An audit failure changes neither the body nor the status (Sol r1).
		frappe.local.flow_report_read = flow_guard._report_read_intent(OWNER, "run_report", args)
		boundary._commit_audit.side_effect = RuntimeError("audit down")
		failed = FakeResponse(wire(body))
		failed.headers = {}
		with flow_origin(form):
			boundary.after_request(failed, frappe.local.request)
		self.assertEqual((failed.data, failed.status_code), (response.data, 200))
		self.log_action.assert_called_once()

	def test_a_flow_private_name_set_covers_exactly_the_three_transport_keys(self) -> None:
		self.assertEqual(boundary.FLOW_PRIVATE_EXTRA, frozenset({"args_fp", "dispatched", "completed"}))


class TestJournalKey(FlowBoundaryCase):
	"""T8: on the Flow route the journal key is the one the gate validated, never a header."""

	def key(self, req: boundary.AIRequest, headers: dict[str, str] | None = None) -> str:
		frappe.local.ai_request = req
		with request_at(FLOW_PATH, {}, headers or {}):
			return journal.idempotency_key_from_request()

	def test_the_validated_key_is_used(self) -> None:
		req = self.mint(self.keyed, {"title": "a"}, key=KEY)
		self.assertEqual(self.key(req), KEY)
		self.assertEqual(self.key(req, {journal.IDEMPOTENCY_HEADER: KEY}), KEY)

	def test_a_missing_key_is_refused(self) -> None:
		req = self.mint(self.keyed, {"title": "a"}, key=None)
		with self.assertRaises(boundary.InvalidRequest) as caught:
			self.key(req)
		self.assertEqual(caught.exception.reason, "idempotency_key_required")

	def test_a_conflicting_header_is_refused(self) -> None:
		req = self.mint(self.keyed, {"title": "a"}, key=KEY)
		with self.assertRaises(boundary.InvalidRequest):
			self.key(req, {journal.IDEMPOTENCY_HEADER: "another-key-1234"})


class FakeResponse:
	"""A Flow harness callback response: the body and the status, as ``mask_callback_response`` reads and rewrites them."""

	def __init__(self, body: Any, status: int = 200) -> None:
		self.status_code = status
		self.data = body if isinstance(body, bytes) else json.dumps(body).encode()

	def get_data(self, as_text: bool = False) -> Any:
		return self.data.decode() if as_text else self.data

	def set_data(self, data: bytes) -> None:
		self.data = data


def wire(content: Any, *, is_error: bool = False) -> dict[str, Any]:
	"""The callback body Flow answers a successful tool run with: the tool result text in ``message.content``."""
	text_value = content if isinstance(content, str) else json.dumps(content)
	return {"message": {"content": text_value, "is_error": is_error}}


def call_api_result(data: dict[str, Any]) -> dict[str, Any]:
	envelope = {"status": "ok", "correlation_id": "corr-12345678", "data": data}
	return {"action": "call", "title": "call", "result": envelope}


def call_api_result_for_report(report: dict[str, Any]) -> dict[str, Any]:
	return {"action": "call", "title": "call", "result": report}


# ``subject`` and ``version`` carry the values the masker leaves alone, so a passing result compares equal after masking.
TICKET_DATA = {
	**dict.fromkeys(flow_transport.FLOW_RESULT_FIELDS[TICKET_DETAIL], "x"),
	"subject": flow_mask.SUBJECT_WITHHELD,
	"version": "2026-12-10 10:00:00",
	"assigned_to": [],
	"assignable": [],
}
PROPOSAL_DATA = dict.fromkeys(flow_transport.FLOW_RESULT_FIELDS[REQUEST_ACTION], "x")
# A served ``ticket_context`` (FA-16, FA-17): values the masker leaves alone, so a passing result compares equal.
CONTEXT_DATA: dict[str, Any] = {
	"ticket_id": "0001",
	"customer_on_file": True,
	"contact_preference": "Phone",
	"last_ticket_activity_on": "2026-12-09",
	"next_appointment": {"starts_at": "2026-12-12T10:30+00:00", "service_code": "consultation"},
	"as_of": "2026-12-10T10:30:45+00:00",
}
WITHHELD_CONTEXT_DATA = flow_context.withheld("0001", "2026-12-10T10:30:45+00:00")
QUEUE_REPORT = {
	"columns": [{"fieldname": "ticket", "label": "Ticket"}, {"fieldname": "status", "label": "Status"}],
	"result": [{"ticket": "0001", "status": "Open"}],
}


class TestResultShapeOnTheCallback(BoundaryTestCase):
	"""T17 and EGR-06: a successful ACC tool result leaves only in its published shape, through ``mask_callback_response``;
	anything else is replaced by the code-only error body, and nothing is rewritten."""

	def setUp(self) -> None:
		super().setUp()
		self.correlation = unique("corr")
		patcher = patch.object(flow_guard, "flow_correlation_id", return_value=self.correlation)
		patcher.start()
		self.addCleanup(patcher.stop)
		# A shape failure with no request in flight is a withheld report, and its row is committed (T17, S-2).
		# Capture it here, as in ``FlowBoundaryCase``, so that no test leaves an ``AI Action Log`` row behind.
		audit = patch.object(boundary, "log_action")
		self.log_action = audit.start()
		self.addCleanup(audit.stop)
		commit = patch.object(boundary, "_commit_audit", side_effect=lambda write: (write(), True)[1])
		commit.start()
		self.addCleanup(commit.stop)
		frappe.local.ai_request = None

	def serve(
		self, tool: str, args: dict[str, Any], body: Any, *, status: int = 200, **extra: Any
	) -> FakeResponse:
		response = FakeResponse(body, status)
		form = {"callback_type": "tool", "session_id": "FS-TEST", "tool": tool, "args": args, **extra}
		with flow_origin(form):
			flow_guard.mask_callback_response(response)
		return response

	def assert_shape_error(self, response: FakeResponse) -> None:
		self.assertEqual(
			response.data, flow_mask.error_body(flow_transport.ERROR_RESULT_SHAPE, self.correlation)
		)

	def ticket_call(self, data: dict[str, Any], **extra: Any) -> FakeResponse:
		args = {"method": TICKET_DETAIL, "args": {"ticket_id": "1"}}
		return self.serve("call_api", args, wire(call_api_result(data)), **extra)

	def test_a_published_ticket_detail_passes(self) -> None:
		response = self.ticket_call(TICKET_DATA, mode="execute")
		parsed = json.loads(response.data)
		self.assertFalse(parsed["message"]["is_error"])
		self.assertEqual(json.loads(parsed["message"]["content"])["result"]["data"], TICKET_DATA)

	def test_an_extra_missing_or_removed_field_is_replaced_by_the_error_body(self) -> None:
		for label, data in (
			("extra", {**TICKET_DATA, "customer_email": "x"}),
			("open_tickets", {**TICKET_DATA, "open_tickets": []}),
			("missing", {k: v for k, v in TICKET_DATA.items() if k != "version"}),
			("not an object", ["x"]),
		):
			with self.subTest(label=label):
				self.assert_shape_error(self.ticket_call(data))  # an absent mode is Flow's execute

	def context_call(self, data: dict[str, Any], **extra: Any) -> FakeResponse:
		args = {"method": TICKET_CONTEXT, "args": {"ticket_id": "0001"}}
		return self.serve("call_api", args, wire(call_api_result(data)), **extra)

	def test_a_published_ticket_context_passes_served_and_withheld(self) -> None:
		"""FA-16, FA-17: the (b) + (B1) key set, nested ``next_appointment`` included, leaves unchanged by masking; the
		withheld shape (every field present, no context) is a published shape too."""
		for label, data in (("served", CONTEXT_DATA), ("withheld", WITHHELD_CONTEXT_DATA)):
			with self.subTest(label=label):
				parsed = json.loads(self.context_call(data, mode="execute").data)
				self.assertFalse(parsed["message"]["is_error"])
				self.assertEqual(json.loads(parsed["message"]["content"])["result"]["data"], data)

	def test_a_ticket_detail_alias_list_with_a_user_id_is_replaced_by_the_error_body(self) -> None:
		"""Option B, T17: ``assigned_to`` and ``assignable`` hold agent aliases only; a user id or an e-mail address, or a
		value that is not a list, is replaced by the code-only error body."""
		for label, data in (
			("e-mail in assigned_to", {**TICKET_DATA, "assigned_to": ["a@example.test"]}),
			("string instead of list", {**TICKET_DATA, "assignable": "agent-bcdfghjkmn"}),
			("user id in assignable", {**TICKET_DATA, "assignable": ["user-1"]}),
		):
			with self.subTest(label=label):
				self.assert_shape_error(self.ticket_call(data, mode="execute"))

	def test_a_ticket_context_with_another_shape_is_replaced_by_the_error_body(self) -> None:
		"""CTX-11, EGR-06: a producer that adds a list, a presence flag, a name or a nested key (or drops one) gets
		``flow_result_shape`` with no field value."""
		appointment = CONTEXT_DATA["next_appointment"]
		for label, data in (
			("open_tickets", {**CONTEXT_DATA, "open_tickets": []}),
			("presence flag", {**CONTEXT_DATA, "has_upcoming_appointment": True}),
			("customer name", {**CONTEXT_DATA, "customer_name": "x"}),
			("missing", {k: v for k, v in CONTEXT_DATA.items() if k != "as_of"}),
			("nested extra", {**CONTEXT_DATA, "next_appointment": {**appointment, "appointment_id": "A-1"}}),
			("nested missing", {**CONTEXT_DATA, "next_appointment": {"starts_at": "x"}}),
			("nested wrong type", {**CONTEXT_DATA, "next_appointment": ["x"]}),
		):
			with self.subTest(label=label):
				self.assert_shape_error(self.context_call(data, mode="execute"))

	def test_a_confirm_prompt_is_not_a_tool_result(self) -> None:
		response = self.ticket_call({"anything": 1}, mode="confirm")
		self.assertNotEqual(
			response.data, flow_mask.error_body(flow_transport.ERROR_RESULT_SHAPE, self.correlation)
		)

	def test_a_proposal_result_is_checked_the_same_way(self) -> None:
		args = {"method": REQUEST_ACTION, "args": {"idempotency_key": KEY}}
		good = self.serve("call_api", args, wire(call_api_result(PROPOSAL_DATA)), mode="execute")
		self.assertFalse(json.loads(good.data)["message"]["is_error"])
		bad = self.serve(
			"call_api", args, wire(call_api_result({**PROPOSAL_DATA, "approval_id": "A-1"})), mode="execute"
		)
		self.assert_shape_error(bad)

	def test_a_report_through_either_form_is_checked_against_its_columns(self) -> None:
		report_args = {"report_name": "AI Team Queue"}
		run_report = {"columns": QUEUE_REPORT["columns"], "row_count": 1, "rows": QUEUE_REPORT["result"]}
		good = self.serve("run_report", report_args, wire(run_report))
		self.assertFalse(json.loads(good.data)["message"]["is_error"])
		bad_rows = {**run_report, "rows": [{"ticket": "0001", "customer": "x"}]}
		self.assert_shape_error(self.serve("run_report", report_args, wire(bad_rows)))
		runner = {"method": QUERY_REPORT, "args": {"report_name": "AI Team Queue", "filters": {}}}
		wrapped = self.serve("call_api", runner, wire(call_api_result_for_report(QUEUE_REPORT)))
		self.assertFalse(json.loads(wrapped.data)["message"]["is_error"])
		leaked = {**QUEUE_REPORT, "custom_filters": {"x": 1}}
		self.assert_shape_error(self.serve("call_api", runner, wire(call_api_result_for_report(leaked))))

	def test_unparseable_content_and_a_wrong_wire_shape_are_replaced(self) -> None:
		args = {"method": TICKET_DETAIL, "args": {"ticket_id": "1"}}
		for label, body in (
			("plain text", wire("not json at all")),
			("extra message key", {"message": {**wire({})["message"], "debug": 1}}),
			("no message", {"data": 1}),
			("not json", b"<html>"),
		):
			with self.subTest(label=label):
				self.assert_shape_error(self.serve("call_api", args, body))

	def test_a_checking_error_fails_closed(self) -> None:
		with patch.object(flow_transport, "result_shape_refusal", side_effect=RuntimeError("boom")):
			self.assert_shape_error(self.ticket_call(TICKET_DATA))

	def test_an_error_keeps_its_own_code_and_http_status(self) -> None:
		response = self.serve(
			"call_api", {"method": TICKET_DETAIL, "args": {}}, wire({"code": "x"}, is_error=True), status=500
		)
		self.assertEqual(response.data, flow_mask.error_body(flow_mask.DEFAULT_ERROR_CODE, self.correlation))
		self.assertEqual(response.status_code, 500)

	def test_a_call_dispatched_and_never_completed_is_an_error_even_with_a_valid_body(self) -> None:
		frappe.local.ai_request = boundary.AIRequest(
			method=TICKET_DETAIL,
			route="flow",
			canonical=True,
			correlation_id=self.correlation,
			extra={"dispatched": True},
		)
		response = self.ticket_call(TICKET_DATA, mode="execute")
		self.assertEqual(response.data, flow_mask.error_body(flow_mask.DEFAULT_ERROR_CODE, self.correlation))

	def test_a_native_request_is_left_alone(self) -> None:
		response = FakeResponse({"message": {"anything": 1}})
		with request_at("/api/method/ai_call_center.api.ping", {}, {}):
			flow_guard.mask_callback_response(response)
		self.assertEqual(json.loads(response.data), {"message": {"anything": 1}})


class TestPublishedFieldSets(BoundaryTestCase):
	"""§2.2: the published field sets are what the producers return, so a producer that adds a field fails here before it
	reaches Flow."""

	def test_ticket_detail_returns_exactly_the_published_keys(self) -> None:
		returned = {"team" if name == "agent_group" else name for name in management_read.DETAIL_FIELDS}
		returned |= {"ticket_id", "assigned_to", "assignable", "created", "version", "as_of"}
		self.assertEqual(returned, set(flow_transport.FLOW_RESULT_FIELDS[TICKET_DETAIL]))

	def test_ticket_context_publishes_exactly_the_producers_fixed_key_set(self) -> None:
		"""FA-16: the published set (T17) is the (b) + (B1) set of ``flow_context``, nested keys included, and the withheld
		shape has the same keys."""
		self.assertEqual(set(flow_transport.FLOW_RESULT_FIELDS[TICKET_CONTEXT]), set(flow_context.KEYS))
		self.assertEqual(
			flow_transport.FLOW_NESTED_FIELDS[(TICKET_CONTEXT, "next_appointment")],
			frozenset(flow_context.NEXT_APPOINTMENT_KEYS),
		)
		self.assertEqual(set(flow_context.withheld("1", "x")), set(flow_context.KEYS))
		self.assertEqual(set(CONTEXT_DATA), set(flow_context.KEYS))

	def test_the_report_columns_are_the_published_set(self) -> None:
		for report, names in (
			(flow_transport.TEAM_QUEUE, {c["fieldname"] for c in ai_team_queue._all_columns()}),
			(flow_transport.OPERATIONS_KPIS, {c["fieldname"] for c in ai_operations_kpis.columns()}),
			(flow_transport.STAFFING, {c["fieldname"] for c in ai_staffing_suggestion.columns()}),
		):
			with self.subTest(report=report):
				self.assertEqual(names, set(flow_transport.FLOW_REPORT_COLUMNS[report]))

	def test_the_published_sets_never_hold_the_removed_or_the_free_text_fields(self) -> None:
		for fields in flow_transport.FLOW_RESULT_FIELDS.values():
			self.assertFalse(
				{"open_tickets", "open_tickets_truncated", "description", "reason"} & set(fields)
			)
		self.assertIn(
			"subject", flow_transport.FLOW_RESULT_FIELDS[TICKET_DETAIL]
		)  # kept, and replaced at the producer (T13)
