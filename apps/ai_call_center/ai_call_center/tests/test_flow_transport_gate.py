"""FLOW-PARITY commit 1, Part A (T1 to T5, T10 to T12, T16), gate side: what ``flow_guard.gate`` decides and mints.

A Flow ``call_api`` to ``ticket_detail`` or ``request_action`` is a Nod-parity read or proposal. These tests drive the
harness callback gate with a fake Flow (no Flow app is installed on the test site): the Flow session, its agent's tools and
the owner's roles are patched, as in ``test_flow_guard``; the boundary, the Nod target rules and the fingerprint are real.
Negative cases come first in each group, and no test is skipped (CI refuses skips).

Design ids (``E:\\acc-work\\frappe-upgrade\\FLOW-PARITY-DESIGN.md`` Rev 3.5 §3): SEC-15, SEC-16, SEC-18, SEC-19, SEC-20, SEC-22,
SEC-26, SEC-27, SEC-29, SEC-30, SEC-33, SEC-34, SEC-35, SEC-36, SEC-37, SEC-38, SEC-43, FA-15, FA-18 to FA-20, AUD-04.
"""

from __future__ import annotations

from typing import Any, ClassVar
from unittest.mock import patch

import frappe

from ai_call_center import (
	boundary,
	flow_guard,
	flow_pilot_policy,
	flow_transport,
	flow_turn,
	management,
	nod_mcp,
)
from ai_call_center.tests.test_flow_guard import (
	AGENT,
	APPROVE_ACTION,
	EXECUTE_ACTION,
	GENUINE_TOOLS,
	MANAGER,
	OWNER,
	QUERY_REPORT,
	REQUEST_ACTION,
	SUPERVISOR,
	TICKET_CONTEXT,
	TICKET_DETAIL,
	_Audited,
	flow_origin,
	mask_available,
	pilot_allowed,
	request_at,
)

KEY = "flow-key-0001-aaaaaaaa"
PROPOSAL = {
	"action": "request_callback",
	"target_id": "0001",
	"reason": "customer asked",
	"expected_version": "2026-12-10 10:00:00",
}

# The request_callback proposal exactly as the pilot instructions describe it (flow_pilot.AGENTS): every request_action
# field, with an empty args object.
CALLBACK_PROPOSAL = {**PROPOSAL, "args": {}}


class GateCase(_Audited):
	"""A pilot-admitted owner holding the supervisor role, a genuine tool set, masking present: every case below changes
	one thing."""

	def setUp(self) -> None:
		super().setUp()
		self.roles: list[str] = [SUPERVISOR]
		self.session_row: tuple[str, str | None, str | None] = (OWNER, "Manual", AGENT)
		for replacement in (
			patch.object(flow_guard, "_session", side_effect=lambda _id: self.session_row),
			patch.object(frappe, "get_roles", side_effect=lambda user=None: list(self.roles)),
			patch.object(flow_guard, "_agent_violations", return_value=[]),
			patch.object(flow_guard, "_agent_tool_rows", return_value=GENUINE_TOOLS),
		):
			replacement.start()
			self.addCleanup(replacement.stop)
		pilot_allowed(self)
		mask_available(self)
		self.addCleanup(setattr, frappe.local, "flow_report_read", None)

	def form(self, tool: Any, args: Any = None, **extra: Any) -> dict[str, Any]:
		return {"callback_type": "tool", "session_id": "FS-TEST", "tool": tool, "args": args or {}, **extra}

	def callback(self, tool: str, args: Any = None, **extra: Any) -> None:
		frappe.local.ai_request = None
		with flow_origin(self.form(tool, args, **extra)):
			flow_guard.gate()

	def call_api(self, method: str, inner: Any = None, **extra: Any) -> None:
		self.callback("call_api", {"method": method, "args": inner}, **extra)

	def refused(self, reason: str, tool: str, args: Any = None, **extra: Any) -> None:
		self.log_action.reset_mock()
		with self.assertRaises(flow_guard.FlowToolRefused) as caught:
			self.callback(tool, args, **extra)
		self.assertEqual(caught.exception.reason, reason)
		self.assertEqual(self.log_action.call_args.kwargs["result_code"], reason)
		self.assertIsNone(
			getattr(frappe.local, "ai_request", None), "a refused call never leaves an authorization"
		)

	def minted(self) -> boundary.AIRequest:
		req = boundary.current_request()
		self.assertIsNotNone(req)
		assert req is not None
		return req


class TestTargetTable(GateCase):
	"""T2: the Flow target table is Nod's rows for three methods plus the Flow-only ``ticket_context``; execute/approve are
	not in it."""

	def test_the_table_is_exactly_the_runner_ticket_detail_ticket_context_and_request_action(self) -> None:
		self.assertEqual(
			set(flow_guard.FLOW_TARGETS), {QUERY_REPORT, TICKET_DETAIL, TICKET_CONTEXT, REQUEST_ACTION}
		)
		for target, row in flow_guard.FLOW_TARGETS.items():
			with self.subTest(target=target):
				if target == TICKET_CONTEXT:
					self.assertNotIn(target, nod_mcp.TARGETS)  # SEC-40 / FA-23
					self.assertEqual(row, nod_mcp.TARGETS[TICKET_DETAIL])
				else:
					self.assertEqual(row, nod_mcp.TARGETS[target])  # the same row, so the two cannot drift
		self.assertNotIn(EXECUTE_ACTION, flow_guard.FLOW_TARGETS)
		self.assertNotIn(APPROVE_ACTION, flow_guard.FLOW_TARGETS)
		self.assertEqual(flow_guard.FLOW_ACC_TARGETS, frozenset(flow_guard.FLOW_TARGETS))

	def test_every_non_report_row_matches_its_registered_method(self) -> None:
		"""SEC-33 (static drift): the row's verb, key flag and role set agree with the ``@ai_method`` spec, the spec is not
		session-bound and its name is the target."""
		for target, row in flow_guard.FLOW_TARGETS.items():
			if row.report:
				continue
			with self.subTest(target=target):
				spec = boundary.REGISTRY[frappe.get_attr(target)]
				self.assertEqual(spec.name, target)
				self.assertIn(row.verb, spec.http_methods)
				self.assertEqual(row.keyed, spec.keyed)
				self.assertIsNone(spec.session)
				self.assertTrue(set(row.roles) <= set(spec.roles))

	def test_execute_and_approve_are_refused_with_both_execute_flags_on(self) -> None:
		"""SEC-27: no setting of the two execute flags makes ``execute_action`` or ``approve_action`` a Flow target."""
		with patch.dict(frappe.conf, {management.EXECUTE_POLICY_FLAG: True, nod_mcp.EXECUTE_FLAG: True}):
			for method in (EXECUTE_ACTION, APPROVE_ACTION):
				for mode in (None, "execute", "confirm"):
					with self.subTest(method=method, mode=mode):
						self.refused(
							"flow_target_not_allowed",
							"call_api",
							{"method": method, "args": {"proposal_id": "P-1", "idempotency_key": KEY}},
							**({} if mode is None else {"mode": mode}),
						)


class TestMintedAuthorization(GateCase):
	"""T5: the gate mints one ``flow`` authorization for an allowed non-report call, and only then."""

	def test_ticket_detail_in_execute_mode_mints_one_bound_authorization(self) -> None:
		self.call_api(TICKET_DETAIL, {"ticket_id": "0001"}, mode="execute")
		req = self.minted()
		self.assertEqual(req.route, "flow")
		self.assertTrue(req.authorized)
		self.assertTrue(req.canonical)
		self.assertEqual(req.method, TICKET_DETAIL)
		self.assertEqual(req.principal, OWNER)
		self.assertEqual(req.role, SUPERVISOR)
		self.assertIs(req.spec, boundary.REGISTRY[frappe.get_attr(TICKET_DETAIL)])
		self.assertIsNone(req.idempotency_key)
		self.assertEqual(req.extra["tool"], "call_api")
		self.assertEqual(req.extra["target"], TICKET_DETAIL)
		self.assertEqual(req.extra["args_fp"], boundary.flow_args_fp({"ticket_id": "0001"}))
		self.assertEqual(req.correlation_id, flow_guard.flow_correlation_id())
		self.log_action.assert_not_called()

	def test_ticket_context_mints_one_bound_authorization_and_needs_the_supervisor_role(self) -> None:
		"""T2, T5: ``ticket_context`` is an unkeyed supervisor read, minted exactly like ``ticket_detail``; a manager-only
		owner is refused ``role_missing``; an argument outside its one field is refused before any lookup."""
		self.call_api(TICKET_CONTEXT, {"ticket_id": "0001"}, mode="execute")
		req = self.minted()
		self.assertEqual((req.route, req.method, req.role), ("flow", TICKET_CONTEXT, SUPERVISOR))
		self.assertTrue(req.authorized)
		self.assertIs(req.spec, boundary.REGISTRY[frappe.get_attr(TICKET_CONTEXT)])
		self.assertIsNone(req.idempotency_key)
		self.assertEqual(req.extra["args_fp"], boundary.flow_args_fp({"ticket_id": "0001"}))
		for inner in ({"ticket_id": "0001", "customer": "C"}, {"ticket_id": "0001", "idempotency_key": KEY}):
			self.refused("flow_arguments_invalid", "call_api", {"method": TICKET_CONTEXT, "args": inner})
		self.roles = [MANAGER]
		self.refused(
			"role_missing", "call_api", {"method": TICKET_CONTEXT, "args": {"ticket_id": "0001"}}, mode="execute"
		)

	def test_request_action_in_execute_mode_mints_with_the_validated_key(self) -> None:
		inner = {**PROPOSAL, "idempotency_key": KEY}
		self.call_api(REQUEST_ACTION, inner, mode="execute")
		req = self.minted()
		self.assertEqual((req.route, req.method, req.idempotency_key), ("flow", REQUEST_ACTION, KEY))
		self.assertEqual(
			req.extra["args_fp"], boundary.flow_args_fp(PROPOSAL)
		)  # the key is outside the fingerprint
		self.assertEqual(
			boundary.flow_args_fp(inner),
			boundary.flow_args_fp({**PROPOSAL, "idempotency_key": "another-key-1234"}),
		)

	def test_an_absent_mode_mints_for_an_unkeyed_read_only(self) -> None:
		"""SEC-19: Flow treats an absent ``mode`` as execute, so a read mints; a keyed proposal needs an explicit execute
		(R3-2)."""
		self.call_api(TICKET_DETAIL, {"ticket_id": "0001"})
		self.assertEqual(self.minted().route, "flow")
		self.refused(
			"flow_pilot_ask_required",
			"call_api",
			{"method": REQUEST_ACTION, "args": {**PROPOSAL, "idempotency_key": KEY}},
		)

	def test_confirm_and_every_other_mode_mint_nothing(self) -> None:
		"""SEC-20, SEC-26: ``confirm`` builds the approval prompt only, and an unknown mode is not an execute."""
		for mode in ("confirm", "Execute", "run", "", 1, ["execute"]):
			for method, inner in (
				(TICKET_DETAIL, {"ticket_id": "0001"}),
				(REQUEST_ACTION, {**PROPOSAL, "idempotency_key": KEY}),
			):
				with self.subTest(mode=mode, method=method):
					self.call_api(method, inner, mode=mode)
					self.assertIsNone(boundary.current_request())
					self.log_action.assert_not_called()

	def test_the_report_forms_mint_nothing(self) -> None:
		"""Reports run on the native report permission: no authorization is minted for either report form."""
		self.callback("run_report", {"report_name": "AI Team Queue"})
		self.assertIsNone(boundary.current_request())
		self.call_api(QUERY_REPORT, {"report_name": "AI Team Queue", "filters": {}})
		self.assertIsNone(boundary.current_request())

	def test_two_callbacks_never_share_an_authorization(self) -> None:
		self.call_api(TICKET_DETAIL, {"ticket_id": "0001"}, mode="execute")
		first = self.minted()
		self.call_api(TICKET_DETAIL, {"ticket_id": "0002"}, mode="execute")
		second = self.minted()
		self.assertIsNot(first, second)
		self.assertNotEqual(first.extra["args_fp"], second.extra["args_fp"])
		self.assertFalse(second.extra.get("dispatched"))


class TestArgumentRules(GateCase):
	"""T3, T5 (R3-2, SEC-22, SEC-29): which arguments the gate validates, and the codes it answers with."""

	def test_the_outer_shape_is_exactly_method_and_args(self) -> None:
		for outer in (
			{"method": TICKET_DETAIL, "args": {"ticket_id": "1"}, "idempotency_key": KEY},
			{"method": TICKET_DETAIL, "args": {"ticket_id": "1"}, "mode": "execute"},
			{"method": TICKET_DETAIL, "args": {"ticket_id": "1"}, "extra": 1},
		):
			with self.subTest(outer=sorted(outer)):
				self.refused("flow_arguments_invalid", "call_api", outer, mode="execute")

	def test_an_unknown_or_misplaced_inner_key_is_refused(self) -> None:
		cases = (
			(TICKET_DETAIL, {"ticket_id": "1", "idempotency_key": KEY}),  # an unkeyed read takes no key
			(TICKET_DETAIL, {"ticket_id": "1", "limit": 5}),
			(REQUEST_ACTION, {**PROPOSAL, "idempotency_key": KEY, "approval_id": "A-1"}),
			(REQUEST_ACTION, {**PROPOSAL, "idempotency_key": KEY, "cmd": "x"}),
		)
		for method, inner in cases:
			with self.subTest(method=method, keys=sorted(inner)):
				self.refused(
					"flow_arguments_invalid", "call_api", {"method": method, "args": inner}, mode="execute"
				)

	def test_inner_arguments_that_are_not_an_object_are_refused(self) -> None:
		for inner in ("0001", ["0001"], 1, True):
			with self.subTest(inner=inner):
				self.refused(
					"flow_arguments_invalid",
					"call_api",
					{"method": TICKET_DETAIL, "args": inner},
					mode="execute",
				)

	def test_the_key_rules_are_nods(self) -> None:
		"""SEC-22: a missing, empty, over-long, non-ASCII or non-printable key is refused with Nod's codes."""
		cases = (
			(None, "idempotency_key_required"),
			("", "idempotency_key_required"),
			("k" * 129, "idempotency_key_invalid"),
			("clé-0001", "idempotency_key_invalid"),
			("key\twith-tab", "idempotency_key_invalid"),
			(12345, "idempotency_key_invalid"),
		)
		for key, reason in cases:
			with self.subTest(key=key):
				inner = dict(PROPOSAL) if key is None else {**PROPOSAL, "idempotency_key": key}
				self.refused(reason, "call_api", {"method": REQUEST_ACTION, "args": inner}, mode="execute")

	def test_an_argument_that_cannot_be_fingerprinted_is_refused(self) -> None:
		"""SEC-29: a value outside JSON (here NaN) cannot be bound, so the call is refused and nothing is minted."""
		inner = {**PROPOSAL, "idempotency_key": KEY, "args": {"n": float("nan")}}
		self.refused(
			"flow_arguments_invalid", "call_api", {"method": REQUEST_ACTION, "args": inner}, mode="execute"
		)

	def test_the_fingerprint_binds_every_argument_but_the_key(self) -> None:
		base = boundary.flow_args_fp({"ticket_id": "0001"})
		self.assertEqual(base, flow_transport.flow_args_fp({"ticket_id": "0001"}, ("cmd",)))
		self.assertNotEqual(base, boundary.flow_args_fp({"ticket_id": "0002"}))
		self.assertNotEqual(base, boundary.flow_args_fp({"ticket_id": "0001", "x": None}))
		self.assertEqual(base, boundary.flow_args_fp({"ticket_id": "0001", "cmd": "anything"}))


class TestRequestCallbackContract(GateCase):
	"""The request_callback proposal as the pilot instructions describe it: the gate mints one proposal authorization for
	the instructed shape and refuses guessed argument names before any authorization; the method's own validator
	(``management.validate_args``) refuses any args key and any other action name."""

	def test_the_instructed_request_callback_shape_mints_one_proposal_authorization(self) -> None:
		spec = boundary.REGISTRY[frappe.get_attr(REQUEST_ACTION)]
		inner = {**CALLBACK_PROPOSAL, "idempotency_key": KEY}
		self.assertEqual(set(inner), set(spec.fields) | {flow_transport.IDEMPOTENCY_KEY})
		self.call_api(REQUEST_ACTION, inner, mode="execute")
		req = self.minted()
		self.assertEqual((req.route, req.method, req.idempotency_key), ("flow", REQUEST_ACTION, KEY))
		self.assertTrue(req.authorized)
		self.assertIs(req.spec, spec)
		self.assertEqual(req.extra["args_fp"], boundary.flow_args_fp(CALLBACK_PROPOSAL))
		self.log_action.assert_not_called()

	def test_guessed_request_callback_shapes_are_refused_before_any_authorization(self) -> None:
		cases = (
			("flow_arguments_invalid", {**CALLBACK_PROPOSAL, "idempotency_key": KEY, "ticket_id": "0001"}),
			("flow_arguments_invalid", {"action": "request_callback", "ticket": "0001", "idempotency_key": KEY}),
			("flow_arguments_invalid", {**CALLBACK_PROPOSAL, "idempotency_key": KEY, "callback": True}),
			("idempotency_key_required", dict(CALLBACK_PROPOSAL)),
		)
		for reason, inner in cases:
			with self.subTest(reason=reason, keys=sorted(inner)):
				self.refused(reason, "call_api", {"method": REQUEST_ACTION, "args": inner}, mode="execute")
		self.refused(
			"flow_arguments_invalid",
			"call_api",
			{"method": REQUEST_ACTION, "args": dict(CALLBACK_PROPOSAL), "idempotency_key": KEY},
			mode="execute",
		)

	def test_the_method_validator_refuses_any_other_args_or_action_name(self) -> None:
		self.assertEqual(management.validate_args("request_callback", {}), {})
		self.assertEqual(
			management.validate_args("reassign_ticket", {"assignee": "agent-one"}), {"assignee": "agent-one"}
		)
		cases = (
			("request_callback", {"assignee": "agent-one"}, "invalid_args"),
			("request_callback", {"when": "today"}, "invalid_args"),
			("request_callback", None, "invalid_args"),
			("request_callback", [], "invalid_args"),
			("request_callback", "{}", "invalid_args"),
			("reassign_ticket", {}, "invalid_args"),
			("reassign_ticket", {"target_user": "agent-one"}, "invalid_args"),
			("reassign", {"assignee": "agent-one"}, "unknown_action"),
			("callback", {}, "unknown_action"),
		)
		for action, args, reason in cases:
			with self.subTest(action=action, args=args):
				with self.assertRaises(boundary.InvalidRequest) as caught:
					management.validate_args(action, args)
				self.assertEqual(caught.exception.reason, reason)


class TestPrincipalRules(GateCase):
	"""T5 (a): the principal rules of Nod run for EVERY ACC tool call, both report forms and a ``confirm`` included."""

	CALLS = (
		("run_report", {"report_name": "AI Team Queue"}, None),
		("call_api", {"method": QUERY_REPORT, "args": {"report_name": "AI Team Queue", "filters": {}}}, None),
		("call_api", {"method": TICKET_DETAIL, "args": {"ticket_id": "1"}}, "execute"),
		("call_api", {"method": REQUEST_ACTION, "args": {**PROPOSAL, "idempotency_key": KEY}}, "confirm"),
	)

	def authorize(self, owner: str, roles: list[str], tool: str, args: Any, mode: Any) -> str | None:
		return flow_guard._authorize_flow_call(owner, roles, tool, args, mode)

	def test_the_refusal_reasons_are_nods(self) -> None:
		cases = (
			("Administrator", [SUPERVISOR], "administrator_refused"),
			(OWNER, [SUPERVISOR, "AI Receptionist"], "ai_role_refused"),
			(OWNER, [SUPERVISOR, "AI Trusted Runtime"], "ai_role_refused"),
			(OWNER, [SUPERVISOR, "Agent"], "mixed_role_refused"),
			(OWNER, [MANAGER, "Agent Manager"], "mixed_role_refused"),
		)
		for owner, roles, reason in cases:
			for tool, args, mode in self.CALLS:
				with self.subTest(owner=owner, roles=roles, tool=tool, mode=mode):
					self.assertEqual(self.authorize(owner, roles, tool, args, mode), reason)
					self.assertIsNone(boundary.current_request())

	def test_a_protected_field_reader_is_refused(self) -> None:
		with patch.object(flow_guard.nod_mcp.nod_access, "reads_protected_fields", return_value=True):
			for tool, args, mode in self.CALLS:
				with self.subTest(tool=tool, mode=mode):
					self.assertEqual(
						self.authorize(OWNER, [SUPERVISOR], tool, args, mode),
						"nod_principal_reads_protected_fields",
					)

	def test_a_disabled_account_is_refused(self) -> None:
		with patch.object(boundary, "_user_state", return_value=(False, {SUPERVISOR})):
			for tool, args, mode in self.CALLS:
				with self.subTest(tool=tool, mode=mode):
					self.assertEqual(self.authorize(OWNER, [SUPERVISOR], tool, args, mode), "user_disabled")

	def test_a_disabled_or_mixed_owner_is_refused_at_the_gate_and_audited(self) -> None:
		"""SEC-35: the same rules at the callback backstop (T11): a role change after the session started stops the next call."""
		for roles, reason in (
			([SUPERVISOR, "Agent"], "mixed_role_refused"),
			([SUPERVISOR, "AI Automation"], "ai_role_refused"),
		):
			with self.subTest(roles=roles):
				self.roles = roles
				self.refused(
					reason, "call_api", {"method": TICKET_DETAIL, "args": {"ticket_id": "1"}}, mode="execute"
				)
		self.roles = [SUPERVISOR]
		with patch.object(boundary, "_user_state", return_value=(False, {SUPERVISOR})):
			self.refused("user_disabled", "run_report", {"report_name": "AI Team Queue"})

	def test_a_manager_without_the_supervisor_role_is_refused_the_two_methods(self) -> None:
		"""SEC-36: the row's role is the supervisor role; the manager role is a pilot role but reaches neither method."""
		self.roles = [MANAGER]
		self.refused(
			"role_missing", "call_api", {"method": TICKET_DETAIL, "args": {"ticket_id": "1"}}, mode="execute"
		)
		self.refused(
			"role_missing",
			"call_api",
			{"method": REQUEST_ACTION, "args": {**PROPOSAL, "idempotency_key": KEY}},
			mode="execute",
		)
		self.callback("run_report", {"report_name": "AI Team Queue"})  # a manager may still run the report
		self.assertIsNone(boundary.current_request())


class TestTargetResolution(GateCase):
	"""T4, T4b: the target is the function Frappe would execute, and the one the gate validated."""

	def read(self) -> None:
		self.call_api(TICKET_DETAIL, {"ticket_id": "1"}, mode="execute")

	def test_a_whitelist_override_is_refused(self) -> None:
		original = frappe.override_whitelisted_method
		with patch.object(
			frappe,
			"override_whitelisted_method",
			side_effect=lambda name: "other.module.fn" if name == TICKET_DETAIL else original(name),
		):
			self.refused(
				"flow_target_replaced",
				"call_api",
				{"method": TICKET_DETAIL, "args": {"ticket_id": "1"}},
				mode="execute",
			)

	def test_an_api_server_script_of_the_same_name_is_refused(self) -> None:
		with patch.object(nod_mcp, "_server_script_names", return_value=frozenset({TICKET_DETAIL})):
			self.refused(
				"flow_target_replaced",
				"call_api",
				{"method": TICKET_DETAIL, "args": {"ticket_id": "1"}},
				mode="execute",
			)

	def test_a_name_that_resolves_to_another_function_is_refused(self) -> None:
		fn = frappe.get_attr(TICKET_DETAIL)
		with patch.dict(boundary.REGISTRY):
			del boundary.REGISTRY[fn]  # the resolved function is no longer the registered method of that name
			self.refused(
				"flow_target_replaced",
				"call_api",
				{"method": TICKET_DETAIL, "args": {"ticket_id": "1"}},
				mode="execute",
			)

	def test_the_report_runner_must_be_frappes_own(self) -> None:
		with patch.object(frappe, "get_attr", return_value=lambda **_kw: None):
			self.assertEqual(flow_guard.resolved_target_refusal(QUERY_REPORT), "flow_target_replaced")
		self.assertIsNone(flow_guard.resolved_target_refusal(QUERY_REPORT))

	def test_the_validated_target_is_read_from_the_same_parsed_arguments(self) -> None:
		self.assertEqual(
			flow_guard.validated_target("call_api", {"method": TICKET_DETAIL, "args": {}}), TICKET_DETAIL
		)
		self.assertEqual(
			flow_guard.validated_target("run_report", {"report_name": "AI Team Queue"}), nod_mcp.QUERY_REPORT
		)
		self.assertEqual(flow_guard.validated_target("call_api", {"method": 1}), nod_mcp.QUERY_REPORT)

	def test_a_genuine_tool_is_still_required_for_the_new_targets(self) -> None:
		"""SEC-30: ``call_api`` must be Flow's own built-in; a script tool of that name is refused before any target check."""
		rows = [
			row if not str(row["name"]).endswith("call_api") else {**row, "type": "Script"}
			for row in GENUINE_TOOLS
		]
		with patch.object(flow_guard, "_agent_tool_rows", return_value=rows):
			self.refused(
				"flow_tool_identity_refused",
				"call_api",
				{"method": TICKET_DETAIL, "args": {"ticket_id": "1"}},
				mode="execute",
			)


class TestRefusalOrderAndAudit(GateCase):
	"""AUD-04 and the order of the refusals: a refusal keeps its own reason, and every row of one request shares one id."""

	def test_a_gate_refusal_row_carries_the_requests_correlation_id(self) -> None:
		self.log_action.reset_mock()
		with flow_origin(self.form("call_api", {"method": EXECUTE_ACTION, "args": {}})):
			with self.assertRaises(flow_guard.FlowToolRefused):
				flow_guard.gate()
			expected = flow_guard.flow_correlation_id()
		self.assertEqual(self.log_action.call_args.kwargs["correlation_id"], expected)
		self.assertRegex(expected, r"[A-Za-z0-9][A-Za-z0-9._:-]{7,127}")

	def test_the_minted_request_and_the_gate_share_the_correlation_id(self) -> None:
		with flow_origin(
			self.form("call_api", {"method": TICKET_DETAIL, "args": {"ticket_id": "1"}}, mode="execute")
		):
			flow_guard.gate()
			self.assertEqual(self.minted().correlation_id, flow_guard.flow_correlation_id())
			self.assertEqual(flow_guard.flow_correlation_id(), flow_guard.flow_correlation_id())

	def test_every_gate_starts_a_new_correlation_id(self) -> None:
		seen = set()
		for _ in range(3):
			with flow_origin(self.form("run_report", {"report_name": "AI Team Queue"})):
				flow_guard.gate()
				seen.add(flow_guard.flow_correlation_id())
		self.assertEqual(len(seen), 3)

	def test_no_audit_row_carries_arguments_or_the_fingerprint(self) -> None:
		inner = {**PROPOSAL, "idempotency_key": KEY, "reason": "needle-reason"}
		self.refused("flow_pilot_ask_required", "call_api", {"method": REQUEST_ACTION, "args": inner})
		text = str(self.log_action.call_args)
		for needle in ("needle-reason", KEY, boundary.flow_args_fp(inner)):
			self.assertNotIn(needle, text)

	def test_an_earlier_refusal_keeps_its_own_reason(self) -> None:
		"""A call the allowlist refuses never reaches the authorization step, with or without a role problem behind it."""
		self.roles = [MANAGER]
		self.refused(
			"flow_target_not_allowed", "call_api", {"method": EXECUTE_ACTION, "args": {}}, mode="execute"
		)
		self.refused("flow_tool_not_allowed", "read", {"doctype": "HD Ticket"})


class TestSharedSessionTurn(GateCase):
	"""T12 (SEC-34): a turn on a session of the pilot agent from anyone but its owner is refused outright."""

	CALLER = "other.user@example.test"

	def setUp(self) -> None:
		super().setUp()
		pilot = next(iter(flow_pilot_policy.PILOT_AGENTS))
		self.session_row = (OWNER, "Manual", pilot)
		pilot_allowed(self, agents=(pilot,), accounts=(OWNER, self.CALLER))
		turn_state = patch.object(
			flow_guard, "_pilot_turn_refusal", return_value=None
		)  # the route is not under test
		turn_state.start()
		self.addCleanup(turn_state.stop)

	# A body each turn method's table row reads (parity part B), so that T12 is the only rule in play for the owner.
	OWNER_BODIES: ClassVar[dict[str, dict[str, Any]]] = {
		"run": {"message": "show the queue"},
		"resume": {"answers": {"call-1": "Approve"}},
		"compact": {},
	}

	def turn(self, caller: str, method: str = "run", body: dict[str, Any] | None = None) -> None:
		with (
			patch.dict(frappe.local.session, {"user": caller}),
			request_at(f"/api/method/frappe.flow.api.api.{method}", {"session": "FS-OLD", **(body or {})}),
		):
			flow_guard.gate()

	def test_a_turn_by_another_admitted_user_is_refused(self) -> None:
		self.roles = [SUPERVISOR]
		for method in sorted(flow_guard.FLOW_TURN_METHODS):
			with self.subTest(method=method):
				self.log_action.reset_mock()
				with self.assertRaises(flow_guard.FlowSessionRefused) as caught:
					self.turn(self.CALLER, method)
				self.assertEqual(caught.exception.reason, flow_guard.FLOW_SHARED_SESSION_REFUSAL)
				self.assertEqual(self.log_action.call_args.kwargs["details"]["method"], method)

	def test_the_predicate_is_the_pilot_agent_and_a_different_caller(self) -> None:
		pilot = next(iter(flow_pilot_policy.PILOT_AGENTS))
		self.assertTrue(flow_guard.shared_session_refusal(OWNER, self.CALLER, pilot))
		self.assertFalse(flow_guard.shared_session_refusal(OWNER, OWNER, pilot))
		self.assertFalse(flow_guard.shared_session_refusal(OWNER, self.CALLER, "Assistant"))
		self.assertFalse(flow_guard.shared_session_refusal(OWNER, self.CALLER, None))

	def test_the_owner_itself_is_not_refused_by_this_rule(self) -> None:
		"""The owner's own turn is not a shared turn. The method table and the name refusal (part B, tested in
		``test_flow_turn_guard``) are isolated here: the bodies are ones the table reads and no name is typed."""
		with patch.object(flow_guard.flow_names, "name_refusal", return_value=None):
			for method, body in self.OWNER_BODIES.items():
				with self.subTest(method=method):
					self.turn(OWNER, method, body)
			self.log_action.assert_not_called()
			# ``screen_result`` is refused by the table for everyone, and never as a shared session
			with self.assertRaises(flow_guard.FlowSessionRefused) as caught:
				self.turn(OWNER, "screen_result", {"token": "t", "screen": {"rows": [1]}})
			self.assertEqual(caught.exception.reason, flow_turn.METHOD_REFUSED)


class TestPilotSessionReadControl(GateCase):
	"""T16 (SEC-37, SEC-38, SEC-43): a pilot agent's sessions and runs are readable by their owner only, and not shareable."""

	PILOT = next(iter(flow_pilot_policy.PILOT_AGENTS))

	def session_doc(self, owner: str = OWNER, agent: str | None = None, doctype: str = "Flow Session") -> Any:
		return frappe._dict(doctype=doctype, name="FS-1", owner=owner, agent=agent or self.PILOT)

	def test_only_the_owner_and_administrator_read_a_pilot_session(self) -> None:
		doc = self.session_doc()
		self.assertTrue(flow_guard.pilot_session_has_permission(doc, "read", OWNER))
		self.assertTrue(flow_guard.pilot_session_has_permission(doc, "read", "Administrator"))
		for user in ("other.user@example.test", "Guest", "System Manager User"):
			with self.subTest(user=user):
				self.assertFalse(flow_guard.pilot_session_has_permission(doc, "read", user))

	def test_a_session_of_another_agent_is_left_to_flow(self) -> None:
		doc = self.session_doc(agent="Assistant")
		self.assertTrue(flow_guard.pilot_session_has_permission(doc, "read", "other.user@example.test"))

	def test_a_new_document_without_an_owner_is_not_denied_here(self) -> None:
		doc = frappe._dict(doctype="Flow Session", agent=self.PILOT)
		self.assertTrue(flow_guard.pilot_session_has_permission(doc, "create", OWNER))

	def test_a_flow_run_follows_its_session(self) -> None:
		run = frappe._dict(doctype="Flow Run", name="FR-1", session="FS-1")
		with patch.object(flow_guard, "_session", return_value=(OWNER, "Manual", self.PILOT)):
			self.assertTrue(flow_guard.pilot_session_has_permission(run, "read", OWNER))
			self.assertFalse(flow_guard.pilot_session_has_permission(run, "read", "other.user@example.test"))
		with patch.object(flow_guard, "_session", return_value=None):
			self.assertTrue(flow_guard.pilot_session_has_permission(run, "read", "other.user@example.test"))

	def test_the_list_condition_restricts_everyone_but_administrator(self) -> None:
		for doctype, table in (("Flow Session", "`tabFlow Session`"), ("Flow Run", "`tabFlow Run`")):
			with self.subTest(doctype=doctype):
				condition = flow_guard.pilot_session_query_conditions(OWNER, doctype)
				self.assertIn(table, condition)
				self.assertIn(self.PILOT, condition)
				self.assertIn(OWNER, condition)
				self.assertEqual(flow_guard.pilot_session_query_conditions("Administrator", doctype), "")

	def test_the_hooks_are_registered_for_both_doctypes(self) -> None:
		hooks = frappe.get_hooks()
		for doctype in flow_guard.FLOW_SESSION_DOCTYPES:
			with self.subTest(doctype=doctype):
				self.assertIn(
					"ai_call_center.flow_guard.pilot_session_has_permission", hooks["has_permission"][doctype]
				)
				self.assertIn(
					"ai_call_center.flow_guard.pilot_session_query_conditions",
					hooks["permission_query_conditions"][doctype],
				)
		self.assertIn(
			"ai_call_center.flow_guard.refuse_pilot_session_share",
			hooks["doc_events"]["DocShare"]["validate"],
		)

	def share(self, **fields: Any) -> Any:
		return frappe._dict(share_doctype="Flow Session", share_name="FS-1", read=1, **fields)

	def test_a_share_of_a_pilot_session_is_refused_when_it_is_created(self) -> None:
		for fields in (
			{"user": "other.user@example.test"},
			{"everyone": 1},
			{"user": "x@example.test", "write": 1},
		):
			with self.subTest(fields=fields), patch.object(frappe.db, "get_value", return_value=self.PILOT):
				self.log_action.reset_mock()
				with self.assertRaises(flow_guard.FlowSessionRefused) as caught:
					flow_guard.refuse_pilot_session_share(self.share(**fields))
				self.assertEqual(caught.exception.reason, flow_guard.PILOT_SESSION_SHARE_REFUSAL)
				self.assertEqual(self.log_action.call_args.kwargs["action"], "flow.session_refused")

	def test_a_revocation_and_other_shares_go_through(self) -> None:
		with patch.object(frappe.db, "get_value", return_value=self.PILOT):
			flow_guard.refuse_pilot_session_share(
				frappe._dict(
					share_doctype="Flow Session", share_name="FS-1", read=0, write=0, share=0, submit=0
				)
			)
		with patch.object(frappe.db, "get_value", return_value="Assistant"):
			flow_guard.refuse_pilot_session_share(self.share(user="other.user@example.test"))
		flow_guard.refuse_pilot_session_share(frappe._dict(share_doctype="ToDo", share_name="1", read=1))
		self.log_action.assert_not_called()

	def test_existing_shares_are_findings(self) -> None:
		"""SEC-43: shares that predate the hook are named (owner, agent, grantee) by ``assert_flow_controls``."""
		session = frappe._dict(name="FS-1", owner=OWNER, agent=self.PILOT)
		share = frappe._dict(share_name="FS-1", user="other.user@example.test", everyone=0)

		def get_all(doctype: str, **_kw: Any) -> list[Any]:
			return {"Flow Session": [session], "DocShare": [share]}.get(doctype, [])

		with patch.object(frappe, "get_all", side_effect=get_all):
			found = flow_guard._pilot_session_shares()
		self.assertIn(f"{OWNER} on {self.PILOT} -> other.user@example.test", found)
		self.assertEqual(found, sorted(found))
