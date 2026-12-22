"""Council D2 pilot agent for Frappe Flow (C11-C14): the installed config satisfies the controls.

Two kinds of test. The static ones need no Flow app: they check that the names the pilot relies on equal the ACC
names, that the fixed configuration is what the controls require, that inference is OpenRouter only and pinned, that
nothing here can call a model, and that the gate and the session hooks apply the pilot rules to a simulated Flow
callback, turn and session start. The installer tests run twice: against a faithful in-memory stand-in for the Flow
DocTypes (always, so CI, whose Frappe 16.56 site ships no Flow app, runs them and nothing is skipped) and against the
real Flow DocTypes (defined only on a site that has them, the Flow pin). Nothing here calls a model or an endpoint:
every Flow and OpenRouter interaction is a mock or an in-memory row, and the only key is a placeholder string.

The policy itself is tested with pytest in the root suite (``tests/test_flow_pilot_policy.py``).
"""

from __future__ import annotations

import ast
import copy
import inspect
import re
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import get_datetime

from ai_call_center import (
	boundary,
	flow_guard,
	flow_names,
	flow_pilot,
	flow_pilot_policy,
	flow_transport,
	hooks,
	management,
	nod_access,
	nod_mcp,
)
from ai_call_center.tests.test_flow_guard import (
	GENUINE_TOOLS,
	_Audited,
	flow_background_job,
	flow_origin,
	request_at,
)

AGENT_TITLE = "ACC Management Assistant"
TITLES = (AGENT_TITLE,)
OWNER = "flow.pilot.owner@example.test"
MODEL = flow_pilot_policy.DEFAULT_MODEL  # the approved default; nothing here calls it
FALLBACK = flow_pilot_policy.FALLBACK_MODEL
TEST_KEY = "placeholder-not-a-real-key"
_SAVEPOINT = "acc_flow_pilot_installer"  # per-test isolation of the real-Flow installer class
KPI_CALL = {"method": nod_mcp.QUERY_REPORT, "args": {"report_name": "AI Operations KPIs"}}
GOOD_FACTS: dict[str, Any] = {
	"enabled": 1,
	"model_id": f"custom_openai/{MODEL}",
	"provider": "custom_openai",
	"base_url": flow_pilot.OPENROUTER_BASE_URL,
	"has_api_key": False,
	"provider_enabled": True,
	"provider_base_url": flow_pilot.OPENROUTER_BASE_URL,
}


def _flow_installed() -> bool:
	"""True when the site has the Flow DocTypes. Evaluated when this module is imported; a missing site means no."""
	try:
		return bool(
			frappe.db.exists("DocType", "Flow Agent") and frappe.db.exists("DocType", "Flow Provider")
		)
	except Exception:
		return False


def _set_conf(**values: Any) -> Any:
	"""Patch the site config for one test; the patch is undone at the end of it."""
	return patch.dict(frappe.conf, values)


def _masking(present: bool) -> Any:
	"""PR #55's masking hook as ``flow_guard.flow_masking_hook`` sees it: a callable, or None while it has not merged."""
	return patch.object(
		flow_guard, "flow_masking_hook", return_value=(lambda body: (body, 0)) if present else None
	)


@contextmanager
def _prepared_reports(*names: str) -> Iterator[None]:
	"""``Report.prepared_report`` is set for the named reports (read by ``flow_pilot.prepared_report_refusal``); every other
	lookup goes to the real ``frappe.db.get_value``."""
	real = frappe.db.get_value

	def get_value(*args: Any, **kwargs: Any) -> Any:
		# Real signature: ``Database.get_value(doctype, filters=None, fieldname="name", ...)``. Frappe itself calls it by
		# keyword (``Document.load_from_db`` passes ``doctype=``, ``filters=``, ``fieldname=``), so every call is forwarded
		# untouched and only the one Report lookup the pilot makes is answered here.
		doctype = kwargs.get("doctype", args[0] if args else None)
		name = kwargs.get("filters", args[1] if len(args) > 1 else None)
		fieldname = kwargs.get("fieldname", args[2] if len(args) > 2 else None)
		if doctype == "Report" and fieldname == "prepared_report":
			return 1 if name in names else 0
		if doctype == "Flow Agent" and fieldname == "model":
			return (
				flow_pilot.MODEL_TITLE
			)  # CI has no Flow app, so no ``tabFlow Agent`` table: the agent's model as set up
		return real(*args, **kwargs)

	with patch.object(frappe.db, "get_value", side_effect=get_value):
		yield


@contextmanager
def _pilot_world(
	*,
	flag: bool = True,
	key: bool = True,
	masking: bool = True,
	facts: dict[str, Any] | None = None,
	session_model: str = flow_pilot.MODEL_TITLE,
	approval_mode: str = "Ask",
	agent: str = AGENT_TITLE,
	caller: str = OWNER,
	accounts: list[str] | None = None,
	roles: list[str] | None = None,
	helper: str | None = None,
	embedding: str | None = None,
	created: Any = None,
	prepared: tuple[str, ...] = (),
) -> Iterator[SimpleNamespace]:
	"""The state a pilot session runs in, with no Flow app and no network: the switch, the stored key, the masking
	hook, the model row (``facts``) and the session's mode and model. ``accounts`` is the pilot-account allowlist (default:
	the one owner) and ``roles`` the owner's roles (default: the pilot role). Yields the audit mock and the model lookups."""
	lookups: list[Any] = []

	def model_facts(name: Any) -> dict[str, Any] | None:
		lookups.append(name)
		return dict(facts if facts is not None else GOOD_FACTS)

	with ExitStack() as stack:
		stack.enter_context(
			_set_conf(
				**{
					flow_pilot.ENABLED_KEY: flag,
					flow_pilot_policy.PILOT_ACCOUNTS_KEY: [OWNER] if accounts is None else accounts,
				}
			)
		)
		audit = stack.enter_context(patch.object(boundary, "log_action"))
		stack.enter_context(
			patch.object(boundary, "_commit_audit", side_effect=lambda write: (write(), True)[1])
		)
		stack.enter_context(_masking(masking))
		stack.enter_context(patch.object(flow_pilot, "_provider_key_set", return_value=key))
		stack.enter_context(patch.object(flow_pilot, "_model_facts", side_effect=model_facts))
		stack.enter_context(
			patch.object(
				flow_pilot,
				"aux_model_refusal",
				side_effect=lambda: flow_pilot_policy.aux_model_refusal(helper, embedding),
			)
		)
		stack.enter_context(patch.object(flow_guard, "_session_created", return_value=created))
		stack.enter_context(_prepared_reports(*prepared))
		stack.enter_context(patch.object(flow_guard, "_session", return_value=(OWNER, "Manual", agent)))
		stack.enter_context(
			patch.object(flow_guard, "_session_policy", return_value=(approval_mode, session_model))
		)
		stack.enter_context(patch.object(flow_guard, "_agent_violations", return_value=[]))
		stack.enter_context(patch.object(flow_guard, "_agent_tool_rows", return_value=GENUINE_TOOLS))
		stack.enter_context(
			patch.object(frappe, "get_roles", return_value=roles or [nod_access.MANAGER_ROLE])
		)
		stack.enter_context(patch.dict(frappe.local.session, {"user": caller}))
		stack.callback(setattr, frappe.local, "flow_report_read", None)
		yield SimpleNamespace(audit=audit, lookups=lookups)


def _callback(args: dict[str, Any], tool: str = "call_api", **extra: Any) -> None:
	"""Run the callback gate for a tool call of a pilot session (``_pilot_world`` supplies the session)."""
	# A deep copy: the gate sets ``ignore_prepared_report`` in the request's own nested arguments (``_force_live_report``),
	# so a shared module-level payload such as ``KPI_CALL`` would carry the flag into every later test and be refused by the
	# report-argument allowlist (``report_argument_not_allowed``). Each real callback is a fresh request.
	form = {
		"callback_type": "tool",
		"session_id": "FS-PILOT",
		"tool": tool,
		"args": copy.deepcopy(args),
		**extra,
	}
	with flow_origin(form):
		flow_guard.gate()


def _turn(session: str = "FS-PILOT") -> None:
	"""Run the session-turn check for a typed turn on ``session`` (``frappe.flow.api.api.run``)."""
	with (
		flow_origin({"session": session, "message": "show the queue"}),
		patch.object(flow_guard, "_flow_turn_method", return_value="run"),
		patch.object(flow_names, "name_refusal", return_value=None),  # T19 has its own tests (test_flow_turn_guard)
	):
		flow_guard.refuse_flow_session_turn()


class TestPilotNamesAndConfigStatic(FrappeTestCase):
	"""No Flow app needed."""

	def test_the_policy_names_equal_the_acc_names(self) -> None:
		self.assertEqual(flow_pilot_policy.QUERY_REPORT, nod_mcp.QUERY_REPORT)
		self.assertEqual(flow_pilot_policy.TEAM_QUEUE, "AI Team Queue")
		# The pilot reaches every ACC report #45 guards (nothing is added to the allowlist here), no more.
		self.assertEqual(
			{flow_pilot_policy.TEAM_QUEUE, flow_pilot_policy.OPERATIONS_KPIS, flow_pilot_policy.STAFFING},
			set(nod_mcp.REPORT_FILTERS),
		)
		self.assertEqual(
			flow_pilot_policy.PILOT_AGENTS[AGENT_TITLE]["reports"], frozenset(nod_mcp.REPORT_FILTERS)
		)
		self.assertEqual(flow_pilot_policy.PILOT_AGENTS[AGENT_TITLE]["targets"], flow_guard.FLOW_ACC_TARGETS)

	def test_the_agent_config_labels_the_restrictions_as_temporary(self) -> None:
		"""Owner directive 2026-12-10: reports-only is not the end state, and the agent says what is missing."""
		spec = flow_pilot.AGENTS[AGENT_TITLE]
		for text in (spec["description"], spec["instructions"]):
			self.assertIn("Pilot: temporary restrictions", text)
			self.assertIn("the Nod client was retired on 2026-12-10", text)
		self.assertIn("AI Team Queue", spec["instructions"])
		self.assertIn("ticket detail", spec["description"])
		self.assertIn("propose action", spec["description"])
		self.assertIn("customer and booking context run on the Flow parity transport", " ".join(spec["description"].split()))
		self.assertIn("ticket_context", spec["instructions"])
		self.assertNotIn("You cannot read customer or booking records", spec["instructions"])
		for text in (spec["description"], spec["instructions"]):
			self.assertNotIn("aggregate-only", text)
			self.assertNotIn("reports-only", text)

	def test_the_instructions_state_the_argument_names_the_gate_and_the_methods_accept(self) -> None:
		"""Live pilot finding: a request_action call with guessed argument names was refused ``flow_arguments_invalid``.
		The instructions state the exact argument names of the run_report tool, of every Flow target, of every report's
		filters and of every proposal action, and they must equal the names the validators accept, so a new, removed or
		renamed argument fails here until the instructions are updated."""
		text = flow_pilot.AGENTS[AGENT_TITLE]["instructions"]
		calls = re.findall(
			r"(?:Call|Use the) ([a-z_]+(?:\.[a-z_]+)*)(?: tool)? with exactly these arguments: "
			r"([a-z_]+(?:, [a-z_]+)*)\.",
			text,
		)
		# run_report: the keys flow_guard.refusal_for allows (nod_mcp.REPORT_ARGUMENTS plus "limit").
		expected_calls: dict[str, set[str]] = {
			flow_guard.FLOW_ACC_REPORT_TOOL: set(nod_mcp.REPORT_ARGUMENTS) | {"limit"}
		}
		for target, row in flow_guard.FLOW_TARGETS.items():
			if row.report:
				expected_calls[target] = set(nod_mcp.REPORT_ARGUMENTS)
				continue
			spec = boundary.REGISTRY[frappe.get_attr(target)]
			expected_calls[target] = set(spec.fields) | (
				{flow_transport.IDEMPOTENCY_KEY} if row.keyed else set()
			)
		self.assertEqual(len(calls), len(expected_calls), calls)
		self.assertEqual({name: set(names.split(", ")) for name, names in calls}, expected_calls)

		filters = re.findall(r"Filters of (AI [A-Za-z ]+?): ([a-z_]+(?:, [a-z_]+)*)\.", text)
		self.assertEqual(len(filters), len(nod_mcp.REPORT_FILTERS), filters)
		self.assertEqual(
			{report: set(names.split(", ")) for report, names in filters},
			{report: set(names) for report, names in nod_mcp.REPORT_FILTERS.items()},
		)

		actions = re.findall(
			r"Action ([a-z_]+): args has exactly these keys: (none|[a-z_]+(?:, [a-z_]+)*)\.", text
		)
		self.assertEqual(len(actions), len(management.ACTIONS), actions)
		self.assertEqual(
			{action: set() if keys == "none" else set(keys.split(", ")) for action, keys in actions},
			{action: set(management.ACTION_ARGS[action]) for action in management.ACTIONS},
		)

	def test_the_instructions_say_where_the_proposal_values_come_from_and_have_no_template_syntax(self) -> None:
		"""Flow renders the instructions as a Jinja template (``FlowAgent.render_instructions``), so they hold no brace at
		all. They say where expected_version and idempotency_key come from, that request_callback takes an empty args,
		that an assignee is never guessed, and they never name approve_action or execute_action."""
		text = flow_pilot.AGENTS[AGENT_TITLE]["instructions"]
		self.assertNotIn("{", text)
		self.assertNotIn("}", text)
		flat = " ".join(text.split())
		self.assertIn(nod_mcp.REQUEST_ACTION, flat)
		self.assertIn("expected_version is the version value that ticket_detail returned for that ticket", flat)
		self.assertIn("idempotency_key is a new short unique key of your own", flat)
		self.assertIn("For request_callback, args is an empty object.", flat)
		self.assertIn("never guess or invent an assignee", flat)
		for name in ("approve_action", "execute_action"):
			self.assertNotIn(name, text)

	def test_the_instructions_assign_by_alias_only(self) -> None:
		"""Option B: the assignee is an agent alias from ``assignable``, never a user id, a name or an e-mail address."""
		text = flow_pilot.AGENTS[AGENT_TITLE]["instructions"]
		flat = " ".join(text.split())
		self.assertIn("one agent alias from the assignable list that ticket_detail returned", flat)
		self.assertIn("agent- followed by ten letters", flat)
		self.assertNotIn("user id of the Helpdesk agent", flat)
		self.assertNotIn("shows assignees masked", flat)

	def test_there_is_exactly_one_pilot_agent_and_the_installer_and_policy_agree(self) -> None:
		self.assertEqual(set(flow_pilot.AGENTS), set(flow_pilot_policy.PILOT_AGENTS))
		self.assertEqual(set(flow_pilot.AGENTS), set(TITLES))
		self.assertEqual(len(flow_pilot.AGENTS), 1)

	def test_the_guard_admits_exactly_the_pilot_agent_and_its_approved_models(self) -> None:
		"""#45's default-deny sets hold the one pilot agent and the two OpenRouter models, in the form Flow stores them."""
		self.assertEqual(flow_guard.FLOW_ALLOWED_AGENTS, frozenset(flow_pilot.AGENTS))
		self.assertEqual(flow_guard.FLOW_APPROVED_MODELS, flow_pilot_policy.APPROVED_MODEL_IDS)
		self.assertEqual(
			flow_guard.FLOW_APPROVED_MODELS,
			{"custom_openai/anthropic/claude-haiku-5.5", "custom_openai/openai/gpt-oss-120b"},
		)
		self.assertEqual(
			flow_guard.FLOW_PILOT_ROLES, tuple(flow_pilot.AGENTS[AGENT_TITLE]["roles"])
		)  # T10/T11: the two Nod roles

	def test_the_pilot_role_is_an_acc_role_and_never_flow_user(self) -> None:
		for title, spec in flow_pilot.AGENTS.items():
			self.assertEqual(
				tuple(spec["roles"]), nod_access.NOD_RECORD_ROLES, title
			)  # T10: exactly the two roles
			for role in spec["roles"]:
				self.assertIn(role, flow_guard.ACC_ROLES, title)
				self.assertNotEqual(role, flow_guard.FLOW_USER_ROLE)  # C12

	def test_the_tools_are_the_two_flow_builtins_only(self) -> None:
		# C14: frappe/call_api and frappe/run_report are the only tools the agent receives (frappe.flow builtin_name).
		self.assertEqual(flow_pilot.PILOT_TOOLS, ("frappe/call_api", "frappe/run_report"))

	def test_inference_is_openrouter_only(self) -> None:
		self.assertEqual(flow_pilot.OPENROUTER_BASE_URL, "https://openrouter.ai/api/v1")
		self.assertEqual(flow_pilot.NO_PROVIDER_ERROR, "no model provider configured")
		module = inspect.getsource(flow_pilot).lower()
		for other in ("ollama", "qwen", "11434", "anthropic", "gemini", "groq", "together", "localhost"):
			self.assertNotIn(other, module, other)  # no local-inference or other cloud provider config
		self.assertFalse(hasattr(flow_pilot, "BASE_URL_KEY"))  # the endpoint is not configurable

	def test_the_models_are_the_default_and_the_fallback_on_the_openrouter_route(self) -> None:
		self.assertEqual(flow_pilot_policy.DEFAULT_MODEL, "anthropic/claude-haiku-5.5")
		self.assertEqual(flow_pilot_policy.FALLBACK_MODEL, "openai/gpt-oss-120b")
		self.assertEqual(flow_pilot.PROVIDER, "custom_openai")

	def test_the_pilot_module_cannot_make_a_model_call(self) -> None:
		"""No live model call and no spend: the module imports no HTTP or LLM client, only frappe and ACC modules."""
		tree = ast.parse(inspect.getsource(flow_pilot))
		imported = set()
		for node in ast.walk(tree):
			if isinstance(node, ast.Import):
				imported.update(alias.name.split(".")[0] for alias in node.names)
			elif isinstance(node, ast.ImportFrom) and node.module:
				imported.add(node.module.split(".")[0])
		self.assertEqual(imported, {"__future__", "typing", "frappe", "ai_call_center"})

	def test_the_installer_code_never_writes_a_key_a_trigger_or_a_flow_user_grant(self) -> None:
		code = "".join(
			inspect.getsource(fn)
			for fn in (
				flow_pilot.ensure_pilot_config,
				flow_pilot._no_provider,
				flow_pilot._switch_off,
				flow_pilot._switch_off_assistant,
				flow_pilot._upsert_provider,
				flow_pilot._upsert_model,
				flow_pilot._upsert_agent,
			)
		)
		self.assertNotIn(
			"api_key", code
		)  # only the KEY_FIELD constant names the key, and only to test it is set
		self.assertNotIn("set_password", code)  # no key is written
		self.assertNotIn("Flow Trigger", code)  # C13
		self.assertNotIn("Flow User", code)  # C12
		secret_reads = inspect.getsource(flow_pilot._provider_key_set) + inspect.getsource(
			flow_pilot._model_facts
		)
		self.assertEqual(secret_reads.count("raise_exception=False"), 2)
		self.assertNotIn("print", secret_reads)
		self.assertNotIn("log", secret_reads.lower())  # the value is tested for presence and dropped

	def test_the_installer_never_marks_an_agent_public(self) -> None:
		for spec in flow_pilot.AGENTS.values():
			self.assertNotIn("public", spec)  # the install writes public=0 literally; no spec may turn it on
		self.assertIn('"public": 0', inspect.getsource(flow_pilot._upsert_agent))  # C11

	def test_the_installer_wires_no_agent_to_agent_routing(self) -> None:
		code = inspect.getsource(flow_pilot._upsert_agent)
		self.assertIn('doc.set("sub_agents", [])', code)
		self.assertNotIn("handoff", inspect.getsource(flow_pilot).lower())

	def test_the_hooks_register_the_installer_and_the_session_pin(self) -> None:
		self.assertIn("ai_call_center.flow_pilot.ensure_pilot_config", hooks.after_migrate)
		self.assertEqual(
			hooks.doc_events["Flow Session"]["before_insert"],
			["ai_call_center.flow_guard.admit_flow_session", "ai_call_center.flow_pilot.pin_session"],
		)

	def test_the_flow_audit_runs_after_the_pilot_step_and_before_the_insights_check(self) -> None:
		"""P-125: the audit reports the end state of the pilot step (it switches the Assistant off), and it
		stays before insights_security.assert_compliant, which can throw and skip the audit."""
		after = hooks.after_migrate
		pilot = after.index("ai_call_center.flow_pilot.ensure_pilot_config")
		audit = after.index("ai_call_center.flow_guard.assert_flow_controls")
		insights = after.index("ai_call_center.insights_security.assert_compliant")
		self.assertLess(pilot, audit)
		self.assertLess(audit, insights)

	def test_the_pilot_is_off_unless_the_flag_is_strictly_true(self) -> None:
		with _set_conf(**{flow_pilot.MODEL_KEY: MODEL}):
			frappe.conf.pop(flow_pilot.ENABLED_KEY, None)
			self.assertEqual(flow_pilot.ensure_pilot_config()["status"], "disabled")
			for value in ("yes", "0", 2, "", False):
				frappe.conf[flow_pilot.ENABLED_KEY] = value
				self.assertEqual(flow_pilot.ensure_pilot_config()["status"], "disabled", repr(value))

	def test_a_blank_model_is_the_default_and_only_approved_models_are_accepted(self) -> None:
		with _set_conf(**{flow_pilot.MODEL_KEY: ""}):
			self.assertEqual(flow_pilot._configured_model(), MODEL)
			frappe.conf.pop(flow_pilot.MODEL_KEY, None)
			self.assertEqual(flow_pilot._configured_model(), MODEL)
			for given, expected in (
				(FALLBACK, FALLBACK),
				(f"custom_openai/{FALLBACK}", FALLBACK),
				(f" {MODEL} ", MODEL),
			):
				frappe.conf[flow_pilot.MODEL_KEY] = given
				self.assertEqual(flow_pilot._configured_model(), expected, given)
			for other in ("example-vendor/pilot-test-model", "ollama/qwen3", "google/gemini-3.1-flash-lite"):
				frappe.conf[flow_pilot.MODEL_KEY] = other
				self.assertIsNone(flow_pilot._configured_model(), other)


class TestPilotGateWiring(_Audited):
	"""The gate, the turn check and the session hook apply the pilot rules. A simulated Flow callback, no Flow app."""

	def assert_refused(self, reason: str, world: SimpleNamespace) -> None:
		self.assertEqual(world.audit.call_args.kwargs["result_code"], reason)
		self.assertEqual(world.audit.call_args.kwargs["outcome"], "denied")

	def test_the_gate_refuses_a_pilot_session_that_is_not_in_ask(self) -> None:
		"""C14 wiring: a callback from the pilot session in Auto is refused before dispatch, and audited."""
		with (
			_pilot_world(approval_mode="Auto") as world,
			self.assertRaises(flow_guard.FlowToolRefused) as raised,
		):
			_callback(KPI_CALL)
		self.assertEqual(str(raised.exception), "flow_pilot_ask_required")
		self.assert_refused("flow_pilot_ask_required", world)
		self.assertEqual(world.audit.call_args.kwargs["details"]["tool"], "call_api")

	def test_the_gate_applies_nods_role_rows_to_ticket_level_tools_in_ask(self) -> None:
		"""T5/T10: ``ticket_detail``, ``ticket_context`` and ``request_action`` are Flow targets with the supervisor row. A
		manager-only owner is refused ``role_missing`` even in Ask; ``approve_action`` and ``execute_action`` stay outside."""
		for method, args in (
			(nod_mcp.TICKET_DETAIL, {"ticket_id": "0001"}),
			(flow_pilot_policy.TICKET_CONTEXT, {"ticket_id": "0001"}),
			(nod_mcp.REQUEST_ACTION, {"action": "request_callback", "idempotency_key": "k-1"}),
		):
			with _pilot_world() as world, self.assertRaises(flow_guard.FlowToolRefused) as raised:
				_callback({"method": method, "args": args}, mode="execute")
			self.assertEqual(str(raised.exception), "role_missing", method)
			self.assert_refused("role_missing", world)
		for method in (
			"ai_call_center.api.management.approve_action",
			"ai_call_center.api.management.execute_action",
		):
			with _pilot_world() as world, self.assertRaises(flow_guard.FlowToolRefused) as raised:
				_callback({"method": method})
			self.assertEqual(str(raised.exception), "flow_target_not_allowed", method)
			self.assert_refused("flow_target_not_allowed", world)

	def test_the_gate_lets_the_team_queue_through_in_ask_on_both_report_paths(self) -> None:
		"""The team queue is reachable today through #45's guarded paths, so the pilot has it (owner directive 2026-12-10)."""
		filters = {"team": "Billing", "status_category": "Open"}
		queue_call = {
			"method": nod_mcp.QUERY_REPORT,
			"args": {"report_name": "AI Team Queue", "filters": filters},
		}
		for tool, args in (
			("call_api", queue_call),
			("run_report", {"report_name": "AI Team Queue", "filters": filters, "limit": 50}),
		):
			with self.subTest(tool=tool), _pilot_world() as world:
				_callback(args, tool=tool)  # no refusal
				self.assertEqual(frappe.local.flow_report_read["report"], "AI Team Queue")
			world.audit.assert_not_called()

	def test_the_team_queue_is_refused_for_the_pilot_outside_ask_or_while_held_or_off(self) -> None:
		"""The same gates as every report: Ask only, the masking hook (#55), the flag and the pinned route."""
		queue = {"method": nod_mcp.QUERY_REPORT, "args": {"report_name": "AI Team Queue"}}
		cases = {
			"flow_pilot_ask_required": {"approval_mode": "Auto"},
			"masking_unavailable": {"masking": False},
			"flow_pilot_disabled": {"flag": False},
			"flow_pilot_no_provider": {"key": False},
			"flow_pilot_endpoint_not_pinned": {"facts": {**GOOD_FACTS, "has_api_key": True}},
		}
		for reason, world_args in cases.items():
			with (
				self.subTest(reason=reason),
				_pilot_world(**world_args) as world,
				self.assertRaises(flow_guard.FlowToolRefused) as raised,
			):
				_callback(queue)
			self.assertEqual(str(raised.exception), reason)
			self.assert_refused(reason, world)

	def test_the_team_queue_is_refused_for_a_session_that_is_not_an_admitted_pilot(self) -> None:
		"""Another agent, or an owner without the pilot role: refused by admission, before any pilot check or model read."""
		queue = {"method": nod_mcp.QUERY_REPORT, "args": {"report_name": "AI Team Queue"}}
		with (
			_pilot_world(agent="Some Other Agent") as world,
			self.assertRaises(flow_guard.FlowToolRefused) as raised,
		):
			_callback(queue)
		self.assertEqual(str(raised.exception), "flow_session_not_admitted")
		self.assertEqual(world.lookups, [])
		with (
			_pilot_world() as world,
			patch.object(frappe, "get_roles", return_value=["Flow User"]),  # T11: AI Team Supervisor is a pilot role now
			self.assertRaises(flow_guard.FlowToolRefused) as raised,
		):
			_callback(queue)
		self.assertEqual(str(raised.exception), "flow_session_not_admitted")
		self.assertEqual(world.lookups, [])

	def test_the_callback_is_served_only_for_an_allowlisted_plain_pilot(self) -> None:
		"""Round 3 self-grant control: the allowlisted pilot is served (positive control); a pilot who is not on the list,
		an allowlisted System Manager and an empty list are refused at the callback, before any pilot check or model read."""
		with _pilot_world() as world:
			_callback(KPI_CALL)  # allowlisted, plain pilot role: reaches the pilot checks and passes
		world.audit.assert_not_called()
		for kind, args in (
			("not allowlisted", {"accounts": ["someone.else@example.test"]}),
			("empty list", {"accounts": []}),
			("allowlisted system manager", {"roles": [nod_access.MANAGER_ROLE, "System Manager"]}),
			("allowlisted administrator role", {"roles": [nod_access.MANAGER_ROLE, "Administrator"]}),
		):
			with (
				self.subTest(kind=kind),
				_pilot_world(**args) as world,
				self.assertRaises(flow_guard.FlowToolRefused) as raised,
			):
				_callback(KPI_CALL)
			self.assertEqual(str(raised.exception), "flow_session_not_admitted")
			self.assertEqual(world.lookups, [])

	def test_a_new_session_of_a_system_manager_on_the_allowlist_is_refused_and_the_audit_names_no_account_list(
		self,
	) -> None:
		with (
			_pilot_world(
				roles=[nod_access.MANAGER_ROLE, "System Manager"], accounts=[OWNER, "x@example.test"]
			),
			patch.object(boundary, "log_action") as audit,
			self.assertRaises(flow_guard.FlowSessionRefused) as raised,
		):
			flow_guard.admit_flow_session(frappe._dict({"agent": AGENT_TITLE, "owner": OWNER}))
		self.assertEqual(str(raised.exception), "flow_session_not_admitted")
		self.assertEqual(audit.call_args.kwargs["details"], {"refusal": "flow_session_not_admitted"})
		self.assertNotIn("x@example.test", str(audit.call_args.kwargs))

	def test_the_team_queue_filters_stay_the_nod_ones(self) -> None:
		"""The guard's report and filter allowlist is unchanged: a filter outside it is refused for the pilot too."""
		bad = {"report_name": "AI Team Queue", "filters": {"raised_by": "x"}}
		with _pilot_world() as world, self.assertRaises(flow_guard.FlowToolRefused) as raised:
			_callback({"method": nod_mcp.QUERY_REPORT, "args": bad})
		self.assertEqual(str(raised.exception), "report_filter_not_allowed")
		self.assert_refused("report_filter_not_allowed", world)

	def test_the_gate_lets_an_aggregate_report_through_in_ask(self) -> None:
		with _pilot_world() as world:
			_callback(KPI_CALL)  # no refusal
		world.audit.assert_not_called()
		self.assertEqual(world.lookups, [flow_pilot.MODEL_TITLE])  # the session's own model was checked

	def test_the_gate_checks_the_model_the_session_uses_not_the_agents(self) -> None:
		"""A session moved to another model (``set_model`` is a db_set that runs no hook) is caught at its next callback."""
		with _pilot_world(
			session_model="Some Other Model", facts={**GOOD_FACTS, "model_id": "openrouter/x/y"}
		) as world:
			with self.assertRaises(flow_guard.FlowToolRefused) as raised:
				_callback(KPI_CALL)
		self.assertEqual(str(raised.exception), "flow_pilot_model_not_approved")
		self.assertEqual(world.lookups, ["Some Other Model"])

	def test_the_gate_refuses_every_route_that_is_not_the_pinned_openrouter_one(self) -> None:
		cases = {
			"flow_pilot_model_not_approved": [
				{"model_id": "custom_openai/google/gemini-3.1-flash-lite"},
				{"model_id": "ollama/qwen3"},
				{"provider": "openrouter"},
				{"enabled": 0},
			],
			"flow_pilot_endpoint_not_pinned": [
				{"base_url": "http://localhost:11434/v1"},
				{"base_url": ""},
				{"has_api_key": True},
				{"provider_enabled": False},
				{"provider_base_url": "https://example.test/v1"},
			],
		}
		for reason, changes in cases.items():
			for change in changes:
				with (
					self.subTest(change=change),
					_pilot_world(facts={**GOOD_FACTS, **change}),
					self.assertRaises(flow_guard.FlowToolRefused) as raised,
				):
					_callback(KPI_CALL)
				self.assertEqual(str(raised.exception), reason)

	def test_a_missing_model_row_is_refused(self) -> None:
		with _pilot_world() as world:
			with (
				patch.object(flow_pilot, "_model_facts", return_value=None),
				self.assertRaises(flow_guard.FlowToolRefused) as raised,
			):
				_callback(KPI_CALL)
		self.assertEqual(str(raised.exception), "flow_pilot_model_not_approved")
		world.audit.assert_called_once()

	def test_the_feature_flag_really_disables_a_session_started_earlier(self) -> None:
		with _pilot_world(flag=False) as world, self.assertRaises(flow_guard.FlowToolRefused) as raised:
			_callback(KPI_CALL)
		self.assertEqual(str(raised.exception), "flow_pilot_disabled")
		self.assert_refused("flow_pilot_disabled", world)

	def test_removing_the_provider_key_stops_a_session_started_earlier(self) -> None:
		with _pilot_world(key=False) as world, self.assertRaises(flow_guard.FlowToolRefused) as raised:
			_callback(KPI_CALL)
		self.assertEqual(str(raised.exception), "flow_pilot_no_provider")
		self.assert_refused("flow_pilot_no_provider", world)

	def test_without_the_masking_hook_the_pilot_is_held(self) -> None:
		with _pilot_world(masking=False) as world, self.assertRaises(flow_guard.FlowToolRefused) as raised:
			_callback(KPI_CALL)
		self.assertEqual(str(raised.exception), "masking_unavailable")
		self.assert_refused("masking_unavailable", world)

	def test_another_agent_is_not_looked_up_by_the_pilot_checks(self) -> None:
		"""A session of any other agent is refused by admission before the pilot checks, and they never read a model row."""
		with _pilot_world(agent="Some Other Agent") as world, self.assertRaises(flow_guard.FlowToolRefused):
			_callback(KPI_CALL)
		self.assertEqual(world.lookups, [])
		self.assertEqual(flow_guard._pilot_refusal("FS-X", "Some Other Agent", "call_api", {}), None)
		self.assertIsNone(flow_guard._pilot_turn_refusal("FS-X", None))

	# --- turns on an existing session ----------------------------------------------------------------

	def test_a_turn_on_a_pilot_session_runs_when_everything_holds(self) -> None:
		with _pilot_world() as world:
			_turn()
		world.audit.assert_not_called()

	def test_a_turn_is_refused_when_the_pilot_is_off_held_keyless_or_on_another_route(self) -> None:
		cases = {
			"flow_pilot_disabled": {"flag": False},
			"flow_pilot_no_provider": {"key": False},
			"masking_unavailable": {"masking": False},
			"flow_pilot_model_not_approved": {"facts": {**GOOD_FACTS, "model_id": "custom_openai/x/y"}},
			"flow_pilot_endpoint_not_pinned": {"facts": {**GOOD_FACTS, "has_api_key": True}},
		}
		for reason, world_args in cases.items():
			with (
				self.subTest(reason=reason),
				_pilot_world(**world_args) as world,
				self.assertRaises(flow_guard.FlowSessionRefused) as raised,
			):
				_turn()
			self.assertEqual(str(raised.exception), reason)
			self.assertEqual(world.audit.call_args.kwargs["action"], "flow.session_refused")
			self.assertEqual(world.audit.call_args.kwargs["details"]["method"], "run")

	# --- the session start ---------------------------------------------------------------------------

	def _insert(self, **doc: Any) -> None:
		flow_pilot.pin_session(frappe._dict({"agent": AGENT_TITLE, "owner": OWNER, **doc}))

	def test_a_new_pilot_session_is_pinned_to_the_openrouter_model(self) -> None:
		with (
			_pilot_world() as world,
			patch.object(frappe.db, "get_value", return_value=flow_pilot.MODEL_TITLE),
		):
			self._insert()  # no model chosen: the agent's own model is checked
			self._insert(model=flow_pilot.MODEL_TITLE)
		world.audit.assert_not_called()
		self.assertEqual(world.lookups, [flow_pilot.MODEL_TITLE, flow_pilot.MODEL_TITLE])

	def test_a_new_pilot_session_on_another_model_is_refused_before_any_turn(self) -> None:
		"""``create_session(model=...)`` picks any readable Flow Model; the pilot refuses one that is not the pinned route."""
		with (
			_pilot_world(facts={**GOOD_FACTS, "model_id": "custom_openai/other/model"}) as world,
			self.assertRaises(flow_guard.FlowSessionRefused) as raised,
		):
			self._insert(model="Other Model")
		self.assertEqual(str(raised.exception), "flow_pilot_model_not_approved")
		self.assertEqual(world.lookups, ["Other Model"])
		self.assertEqual(world.audit.call_args.kwargs["action"], "flow.session_refused")
		self.assertEqual(world.audit.call_args.kwargs["actor"], OWNER)

	def test_a_new_pilot_session_is_refused_when_the_pilot_is_off_or_held(self) -> None:
		for reason, world_args in (
			("flow_pilot_disabled", {"flag": False}),
			("masking_unavailable", {"masking": False}),
		):
			with (
				self.subTest(reason=reason),
				_pilot_world(**world_args),
				self.assertRaises(flow_guard.FlowSessionRefused) as raised,
			):
				self._insert()
			self.assertEqual(str(raised.exception), reason)

	# --- round 4: helper and embedding models, extra params, drift, cache ------------------------------

	def test_a_helper_or_embedding_model_refuses_session_start_callback_and_turn(self) -> None:
		"""Opus F1 / Sol 3: the helper and embedding routes are separate inference routes with their own credentials."""
		cases = {
			"flow_pilot_helper_model_set": {"helper": "Helper Model"},
			"flow_pilot_embedding_model_set": {"embedding": "Embed Model"},
		}
		for reason, world_args in cases.items():
			with self.subTest(reason=reason, place="callback"):
				with _pilot_world(**world_args), self.assertRaises(flow_guard.FlowToolRefused) as raised:
					_callback(KPI_CALL)
				self.assertEqual(str(raised.exception), reason)
			with self.subTest(reason=reason, place="turn"):
				with _pilot_world(**world_args), self.assertRaises(flow_guard.FlowSessionRefused) as raised:
					_turn()
				self.assertEqual(str(raised.exception), reason)
			with self.subTest(reason=reason, place="start"):
				with _pilot_world(**world_args), self.assertRaises(flow_guard.FlowSessionRefused) as raised:
					self._insert()
				self.assertEqual(str(raised.exception), reason)

	def test_empty_helper_and_embedding_models_are_the_positive_control(self) -> None:
		with _pilot_world(helper=None, embedding="") as world:
			_callback(KPI_CALL)
			_turn()
			self._insert()
		world.audit.assert_not_called()

	def test_the_aux_model_check_reads_both_settings(self) -> None:
		values = {"small_model": None, "embedding_model": None}
		with (
			patch.object(frappe.db, "exists", return_value=True),
			patch.object(frappe.db, "get_single_value", side_effect=lambda doctype, field: values[field]),
		):
			self.assertIsNone(flow_pilot.aux_model_refusal())
			values["small_model"] = "Helper"
			self.assertEqual(flow_pilot.aux_model_refusal(), "flow_pilot_helper_model_set")
			values.update(small_model=None, embedding_model="Embed")
			self.assertEqual(flow_pilot.aux_model_refusal(), "flow_pilot_embedding_model_set")
		with patch.object(frappe.db, "exists", return_value=False):
			self.assertIsNone(flow_pilot.aux_model_refusal())  # Flow not installed: nothing to check

	def test_the_gate_refuses_extra_params_on_the_approved_model(self) -> None:
		"""Sol 1: an approved model row with Extra Params could override the model, ``api_base`` or ``api_key``."""
		for params in (
			'{"model": "openai/other"}',
			{"api_base": "https://example.test/v1"},
			'{"base_url": "https://example.test/v1"}',
			{"api_key": "x"},
			{"temperature": 0.2},  # the allowlist is empty: even a harmless key is refused
			"not json",
			'["a"]',
		):
			with (
				self.subTest(params=params),
				_pilot_world(facts={**GOOD_FACTS, "extra_params": params}),
				self.assertRaises(flow_guard.FlowToolRefused) as raised,
			):
				_callback(KPI_CALL)
			self.assertEqual(str(raised.exception), "flow_pilot_extra_params_refused")
		for params in (None, "", "  ", "{}", {}):
			with self.subTest(params=params), _pilot_world(facts={**GOOD_FACTS, "extra_params": params}):
				_callback(KPI_CALL)  # empty extra params are the positive control

	def test_a_flow_model_with_an_approved_id_cannot_be_saved_with_extra_params(self) -> None:
		"""Newly provisioned (``is_new``) and pre-existing edited models alike; other model ids are not this hook's concern."""
		approved = f"custom_openai/{MODEL}"
		for is_new in (True, False):
			for params in ('{"model": "x"}', {"api_base": "https://example.test"}, {"temperature": 0}):
				with (
					self.subTest(is_new=is_new, params=params),
					patch.object(boundary, "log_action") as audit,
					patch.object(boundary, "_commit_audit", side_effect=lambda write: (write(), True)[1]),
					self.assertRaises(flow_guard.FlowSessionRefused) as raised,
				):
					doc = frappe._dict(model_id=approved, extra_params=params)
					doc.is_new = lambda is_new=is_new: is_new  # type: ignore[attr-defined]
					flow_pilot.validate_flow_model(doc)
				self.assertEqual(str(raised.exception), "flow_pilot_extra_params_refused")
				self.assertEqual(audit.call_args.kwargs["details"]["doctype"], "Flow Model")
		with patch.object(boundary, "log_action") as audit:
			for params in (None, "", "{}", {}):
				flow_pilot.validate_flow_model(frappe._dict(model_id=approved, extra_params=params))
			flow_pilot.validate_flow_model(
				frappe._dict(model_id="custom_openai/other/model", extra_params='{"model": "x"}')
			)
		audit.assert_not_called()

	def test_the_flow_model_validate_hook_is_registered(self) -> None:
		self.assertEqual(
			hooks.doc_events["Flow Model"], {"validate": "ai_call_center.flow_pilot.validate_flow_model"}
		)
		self.assertEqual(
			hooks.doc_events["Flow Session"]["validate"], "ai_call_center.flow_pilot.refuse_model_change"
		)

	def test_a_model_or_provider_row_modified_after_the_session_started_is_refused(self) -> None:
		"""Sol 2: the daemon holds the route it was started with; a later change to the rows is refused, not synchronised."""
		pinned = get_datetime("2026-12-10 10:00:00")
		before, after = get_datetime("2026-12-10 09:00:00"), get_datetime("2026-12-10 11:00:00")
		for facts in ({"modified": after}, {"provider_modified": after}):
			with (
				self.subTest(facts=facts),
				_pilot_world(created=pinned, facts={**GOOD_FACTS, **facts}),
				self.assertRaises(flow_guard.FlowToolRefused) as raised,
			):
				_callback(KPI_CALL)
			self.assertEqual(str(raised.exception), "flow_pilot_model_changed_since_pin")
			with (
				_pilot_world(created=pinned, facts={**GOOD_FACTS, **facts}),
				self.assertRaises(flow_guard.FlowSessionRefused) as raised,
			):
				_turn()
			self.assertEqual(str(raised.exception), "flow_pilot_model_changed_since_pin")
		with _pilot_world(
			created=pinned, facts={**GOOD_FACTS, "modified": before, "provider_modified": before}
		) as world:
			_callback(KPI_CALL)  # rows older than the session: the positive control
			_turn()
		world.audit.assert_not_called()

	def test_the_model_of_an_existing_pilot_session_cannot_be_changed_by_a_save(self) -> None:
		def doc(agent: str, new: bool, changed: bool) -> Any:
			return SimpleNamespace(
				get=lambda key: {"agent": agent}.get(key),
				is_new=lambda: new,
				has_value_changed=lambda field: changed and field == "model",
			)

		with (
			_pilot_world() as world,
			self.assertRaises(flow_guard.FlowSessionRefused) as raised,
		):
			flow_pilot.refuse_model_change(doc(AGENT_TITLE, new=False, changed=True))
		self.assertEqual(str(raised.exception), "flow_pilot_session_frozen")
		self.assertEqual(world.audit.call_args.kwargs["action"], "flow.session_refused")
		with _pilot_world() as world:
			flow_pilot.refuse_model_change(
				doc(AGENT_TITLE, new=True, changed=True)
			)  # insert is pin_session's
			flow_pilot.refuse_model_change(doc(AGENT_TITLE, new=False, changed=False))
			flow_pilot.refuse_model_change(doc("Some Other Agent", new=False, changed=True))
		world.audit.assert_not_called()

	def test_set_model_and_rewind_are_refused_for_a_pilot_session_only(self) -> None:
		"""``set_model`` (db_set) and ``rewind`` change the daemon route without any hook: refused at the request."""
		for method in ("set_model", "rewind"):
			self.assertEqual(flow_guard._turn_method_of(f"frappe.flow.api.api.{method}"), method)
			with (
				self.subTest(method=method),
				_pilot_world() as world,
				patch.object(flow_guard, "_flow_turn_method", return_value=method),
				flow_origin({"session": "FS-PILOT"}),
				self.assertRaises(flow_guard.FlowSessionRefused) as raised,
			):
				flow_guard.refuse_flow_session_turn()
			self.assertEqual(str(raised.exception), "flow_pilot_session_frozen")
			self.assertEqual(world.audit.call_args.kwargs["details"]["method"], method)
			with (
				_pilot_world(agent="Some Other Agent") as world,
				patch.object(flow_guard, "_flow_turn_method", return_value=method),
				flow_origin({"session": "FS-OTHER"}),
			):
				flow_guard.refuse_flow_session_turn()  # other agents are left to admission, as before
			world.audit.assert_not_called()
		self.assertIn("set_model", flow_guard.FLOW_PILOT_FROZEN_METHODS)
		self.assertIn("rewind", flow_guard.FLOW_PILOT_FROZEN_METHODS)
		self.assertFalse(flow_guard.FLOW_PILOT_FROZEN_METHODS & flow_guard.FLOW_TURN_METHODS)

	def test_a_new_pilot_session_is_set_to_ask(self) -> None:
		"""Opus F3: Flow defaults a session to Auto; the pilot sets the native Approval Mode to Ask at the start."""
		with _pilot_world() as world:
			doc = frappe._dict({"agent": AGENT_TITLE, "owner": OWNER, "approval_mode": "Auto"})
			flow_pilot.pin_session(doc)
			self.assertEqual(doc.approval_mode, "Ask")
			other = frappe._dict({"agent": "Some Other Agent", "approval_mode": "Auto"})
			flow_pilot.pin_session(other)
			self.assertEqual(other.approval_mode, "Auto")  # other agents are untouched
		world.audit.assert_not_called()

	def test_a_prepared_report_is_refused_on_both_report_paths_so_no_cached_or_background_result_is_served(
		self,
	) -> None:
		"""Sol 4 / Sol 5: with prepared reports enabled for the report, the cache would be served by ``call_api`` without
		the report's ``execute``, and ``run_report`` would be dispatched to ``run_background_tool``. Both are refused."""
		allowed_filters = {  # each report's own allowlisted filter keys: the refusal under test is the pilot's, not the filters'
			flow_pilot_policy.TEAM_QUEUE: {"team": "Billing"},
			flow_pilot_policy.OPERATIONS_KPIS: {"grouping": "day"},
			flow_pilot_policy.STAFFING: {"shift_minutes": 60},
		}
		for report in (
			flow_pilot_policy.TEAM_QUEUE,
			flow_pilot_policy.OPERATIONS_KPIS,
			flow_pilot_policy.STAFFING,
		):
			for tool, args in (
				("call_api", {"method": nod_mcp.QUERY_REPORT, "args": {"report_name": report}}),
				("run_report", {"report_name": report, "limit": 20, "filters": allowed_filters[report]}),
			):
				with (
					self.subTest(report=report, tool=tool),
					_pilot_world(prepared=(report,)) as world,
					self.assertRaises(flow_guard.FlowToolRefused) as raised,
				):
					_callback(args, tool=tool)
				self.assertEqual(str(raised.exception), "flow_pilot_prepared_report_refused")
				self.assert_refused("flow_pilot_prepared_report_refused", world)
		with _pilot_world(prepared=("Some Other Report",)):
			_callback(KPI_CALL)  # live reports (prepared_report off) pass: the positive control

	def test_a_flow_report_call_is_forced_live_and_the_real_dispatcher_honours_it(self) -> None:
		"""Belt and braces: ``call_api`` to the report runner always carries ``ignore_prepared_report``, which
		``frappe.desk.query_report`` uses to skip the cached Prepared Report path."""
		args = {"method": nod_mcp.QUERY_REPORT, "args": {"report_name": "AI Team Queue", "filters": {}}}
		form = {"callback_type": "tool", "session_id": "FS-PILOT", "tool": "call_api", "args": args}
		with _pilot_world(), flow_origin(form):
			flow_guard.gate()
			self.assertIs(frappe.local.form_dict["args"]["args"]["ignore_prepared_report"], True)
		import frappe.desk.query_report as query_report

		source = inspect.getsource(query_report)
		self.assertRegex(
			source, r"not\s+sbool\(ignore_prepared_report\)"
		)  # the flag is what skips the cached path

	def test_the_forced_live_flag_never_leaks_into_the_shared_test_payload(self) -> None:
		"""Round 7 regression: ``_callback`` copies its payload, so the module-level ``KPI_CALL`` stays flag-free and a
		later callback with it is not refused by the report-argument allowlist."""
		with _pilot_world():
			_callback(KPI_CALL)
			_callback(KPI_CALL)
		self.assertEqual(KPI_CALL["args"], {"report_name": "AI Operations KPIs"})

	def test_the_cached_subject_cannot_reach_flow_when_prepared_reports_are_enabled(self) -> None:
		"""Cached prepared rows carry the subject (the report's ``execute`` never ran for them). The Flow route therefore
		refuses the prepared report; with it off the live ``execute`` serves the placeholder and no subject."""
		subject = "Call Jane Q. Planted about the fence"
		call = {"method": nod_mcp.QUERY_REPORT, "args": {"report_name": "AI Team Queue"}}
		with (
			_pilot_world(prepared=("AI Team Queue",)),
			self.assertRaises(flow_guard.FlowToolRefused) as raised,
		):
			_callback(call)  # refused before dispatch: the cached rows are never returned to Flow
		self.assertEqual(str(raised.exception), "flow_pilot_prepared_report_refused")
		self.assertNotIn(subject, str(raised.exception))
		with flow_origin({"callback_type": "tool"}):
			_columns, rows, message = _team_queue_execute(
				[{"ticket": "HD-1", "subject": subject, "priority": "High", "team": "Ops"}]
			)
		self.assertNotIn("Planted", str((rows, message)))

	def test_the_session_hook_ignores_other_agents_which_admission_refuses(self) -> None:
		with _pilot_world() as world:
			self._insert(agent="Some Other Agent")
		self.assertEqual(world.lookups, [])
		world.audit.assert_not_called()


def _team_queue_execute(rows: list[dict[str, Any]]) -> tuple[list, list, str]:
	"""The AI Team Queue ``execute`` with its row acquisition stubbed (no tickets needed)."""
	from ai_call_center.ai_call_center.report.ai_team_queue import ai_team_queue

	context = {
		"fields": ["name", "subject", "priority", "agent_group"],
		"teams": ["Ops"],
		"selected": ["Ops"],
		"status_category": "Open",
		"as_of": "now",
		"truncated": False,
		"by_team": {"Ops": len(rows)},
		"by_priority": {"High": 1},
	}
	with (
		patch.object(ai_team_queue, "require_caller", return_value="mgr@example.test"),
		patch.object(ai_team_queue, "queue_rows", return_value=(rows, context)),
	):
		return ai_team_queue.execute({})


class TestTeamQueueSubjectPlaceholder(FrappeTestCase):
	"""Council condition C-2: a Flow-served ``AI Team Queue`` result never carries the free-text ticket subject."""

	SUBJECT = "Call Jane Q. Planted about the fence"

	def _rows(self) -> list[dict[str, Any]]:
		return [
			{"ticket": "HD-1", "subject": self.SUBJECT, "priority": "High", "team": "Ops"},
			{"ticket": "HD-2", "subject": "Refund for Jane Q. Planted", "priority": "Low", "team": "Ops"},
		]

	def _execute(self, rows: list[dict[str, Any]]) -> tuple[list, list, str]:
		return _team_queue_execute(rows)

	def test_the_flow_served_result_has_the_placeholder_and_no_planted_name(self) -> None:
		with flow_origin({"callback_type": "tool"}):
			_columns, rows, message = self._execute(self._rows())
		self.assertEqual({row["subject"] for row in rows}, {flow_pilot_policy.SUBJECT_PLACEHOLDER})
		self.assertNotIn("Planted", str((rows, message)))
		self.assertEqual([row["ticket"] for row in rows], ["HD-1", "HD-2"])  # the other columns are untouched
		self.assertEqual([row["priority"] for row in rows], ["High", "Low"])

	def test_the_flow_background_tool_job_also_gets_the_placeholder(self) -> None:
		with flow_background_job():
			_columns, rows, _message = self._execute(self._rows())
		self.assertEqual({row["subject"] for row in rows}, {flow_pilot_policy.SUBJECT_PLACEHOLDER})

	def test_the_desk_and_native_report_output_is_unchanged(self) -> None:
		"""Not a Flow origin (a Desk request, or no request at all): the subject column keeps its value."""
		expected = self._rows()
		_columns, rows, _message = self._execute(self._rows())
		self.assertEqual(rows, expected)
		with request_at("/api/method/frappe.desk.query_report.run", {}, {}):
			_columns, rows, _message = self._execute(self._rows())
		self.assertEqual(rows, expected)
		self.assertEqual(rows[0]["subject"], self.SUBJECT)

	def test_the_subject_column_is_still_declared_so_the_desk_layout_is_unchanged(self) -> None:
		from ai_call_center.ai_call_center.report.ai_team_queue import ai_team_queue

		with flow_origin({"callback_type": "tool"}):
			columns, _rows, _message = self._execute(self._rows())
		self.assertIn("subject", [column["fieldname"] for column in columns])
		self.assertEqual(columns, ai_team_queue.columns(["name", "subject", "priority", "agent_group"]))


class _FakeDoc:
	"""A Flow document stand-in: the attributes the installer sets, child rows as namespaces, and a provider key the test stores."""

	def __init__(
		self, store: dict[str, dict[str, _FakeDoc]], doctype: str, name: str, values: dict[str, Any]
	) -> None:
		self.__dict__["_store"] = store
		self.__dict__["doctype"] = doctype
		self.__dict__["name"] = name
		self.__dict__["_new"] = True
		self.__dict__.update(values)

	def update(self, values: dict[str, Any]) -> None:
		self.__dict__.update(values)

	def get(self, key: str, default: Any = None) -> Any:
		return self.__dict__.get(key, default)

	def set(self, key: str, rows: list[dict[str, Any]]) -> None:
		self.__dict__[key] = [SimpleNamespace(**row) for row in rows]

	def is_new(self) -> bool:
		return bool(self.__dict__["_new"])

	def insert(self, **_kwargs: Any) -> None:
		if self.__dict__["_new"]:
			self.__dict__["inserted_enabled"] = self.__dict__.get(
				"enabled"
			)  # what Flow's after_insert would see
		self.__dict__["_new"] = False
		self._store.setdefault(self.doctype, {})[self.name] = self

	save = insert

	def get_password(self, field: str, raise_exception: bool = True) -> str | None:
		return self.__dict__.get("_secrets", {}).get(field)  # a key exists only when the test stores one


class _FakeDb:
	def __init__(self, store: dict[str, dict[str, _FakeDoc]]) -> None:
		self._store = store

	def exists(self, doctype: str, name: str | None = None) -> bool:
		if doctype == "DocType":
			return name in ("Flow Agent", "Flow Provider", "Flow Model", "Flow Tool", "Flow Trigger")
		if doctype == "Flow Tool":
			return name in flow_pilot.PILOT_TOOLS
		return name in self._store.get(doctype, {})

	def count(self, doctype: str, filters: dict[str, Any] | None = None) -> int:
		rows = self._store.get(doctype, {})
		if filters and "name" in filters:
			return int(filters["name"] in rows)
		return len(rows)

	def get_value(self, doctype: str, name: str, field: Any, as_dict: bool = False) -> Any:
		doc = self._store.get(doctype, {}).get(name)
		if doc is None:
			return None
		if isinstance(field, list):
			values = {key: doc.__dict__.get(key) for key in field}
			return SimpleNamespace(**values) if as_dict else tuple(values.values())
		return doc.__dict__.get(field)

	def set_value(self, doctype: str, name: str, field: str, value: Any) -> None:
		self._store[doctype][name].__dict__[field] = value


class _FakeFrappe:
	"""The slice of ``frappe`` that ``flow_pilot`` uses, over an in-memory store of Flow rows."""

	def __init__(self) -> None:
		self.store: dict[str, dict[str, _FakeDoc]] = {}
		self.db = _FakeDb(self.store)
		self.conf = frappe.conf

	def new_doc(self, doctype: str, **values: Any) -> _FakeDoc:
		name = str(values.get("title") or values.get("provider"))
		return _FakeDoc(self.store, doctype, name, values)

	def get_doc(self, doctype: str, name: str) -> _FakeDoc:
		return self.store[doctype][name]


class _InstallerChecks:
	"""The installer assertions, shared by the stand-in class and the real-Flow class. ``self.fx`` is the frappe module.

	Subclasses supply ``_store_key`` (put the placeholder key on the provider, as the operator does in Desk),
	``_clear_key`` (remove it) and ``_assistant_enabled`` (whether Flow's built-in Assistant is enabled).
	"""

	fx: Any

	def _agent(self, title: str) -> Any:
		return self.fx.get_doc("Flow Agent", title)

	def _store_key(self) -> None:
		raise NotImplementedError

	def _clear_key(self) -> None:
		raise NotImplementedError

	def _assistant_enabled(self) -> bool:
		raise NotImplementedError

	def _install_with_key(self) -> None:
		"""The operator's sequence: a first migrate creates the provider row, the key is entered, the next migrate installs."""
		self.assertEqual(flow_pilot.ensure_pilot_config()["status"], "no_model_provider")
		self._store_key()
		self.assertEqual(flow_pilot.ensure_pilot_config()["status"], "configured")

	def test_install_creates_the_one_pilot_agent_with_the_fixed_config(self) -> None:
		self._install_with_key()
		for title in TITLES:
			agent = self._agent(title)
			self.assertEqual(agent.public, 0, title)  # C11
			self.assertEqual(agent.enabled, 1, title)
			self.assertEqual(agent.model, flow_pilot.MODEL_TITLE, title)
			self.assertEqual(sorted(row.tool for row in agent.tools), sorted(flow_pilot.PILOT_TOOLS))  # C14
			self.assertEqual(len(agent.knowledge_bases), 0, title)
			self.assertEqual(len(agent.skills), 0, title)
			self.assertEqual(len(agent.sub_agents), 0, title)  # no agent-to-agent routing
			self.assertEqual(
				sorted(row.role for row in agent.roles), sorted(flow_pilot.AGENTS[title]["roles"]), title
			)  # C12/C14, T10: exactly the two Nod roles

	def test_install_points_the_provider_at_openrouter_and_writes_no_key(self) -> None:
		flow_pilot.ensure_pilot_config()  # creates the provider row; the operator has not entered a key
		provider = self.fx.get_doc("Flow Provider", flow_pilot.PROVIDER)
		self.assertEqual(provider.base_url, "https://openrouter.ai/api/v1")
		self.assertFalse(provider.get_password("api_key", raise_exception=False))
		self.assertFalse(
			self.fx.db.exists("Flow Model", flow_pilot.MODEL_TITLE)
		)  # the model row waits for the key
		self._store_key()
		flow_pilot.ensure_pilot_config()
		# a re-run keeps the operator's key and never overwrites the endpoint with anything else
		self.assertEqual(
			self.fx.get_doc("Flow Provider", flow_pilot.PROVIDER).base_url, flow_pilot.OPENROUTER_BASE_URL
		)
		self.assertTrue(
			self.fx.get_doc("Flow Provider", flow_pilot.PROVIDER).get_password(
				"api_key", raise_exception=False
			)
		)

	def test_the_model_is_stored_with_the_prefix_flow_gives_it_and_is_pinned(self) -> None:
		"""Flow stores ``custom_openai/<id>`` (``_apply_provider``); the pilot model is also pinned on the model itself."""
		self._install_with_key()
		model = self.fx.get_doc("Flow Model", flow_pilot.MODEL_TITLE)
		self.assertEqual(model.provider, flow_pilot.PROVIDER)
		self.assertEqual(model.model_id, f"custom_openai/{MODEL}")
		self.assertIn(model.model_id, flow_guard.FLOW_APPROVED_MODELS)  # what the guard compares
		self.assertEqual(model.base_url, flow_pilot.OPENROUTER_BASE_URL)
		self.assertFalse(model.get_password("api_key", raise_exception=False))  # no key of its own
		self.assertEqual(model.enabled, 1)
		self.assertEqual(model.embedding, 0)
		self.assertEqual(  # T10: the two Nod roles, the same set as the pilot agent
			sorted(row.role for row in model.roles), sorted(flow_pilot.AGENTS[AGENT_TITLE]["roles"])
		)
		self.assertIsNone(
			flow_pilot.model_refusal(flow_pilot.MODEL_TITLE, AGENT_TITLE)
		)  # the installed route passes

	def test_the_fallback_model_is_accepted_and_any_other_is_not(self) -> None:
		self._install_with_key()
		with _set_conf(**{flow_pilot.MODEL_KEY: FALLBACK}):
			self.assertEqual(flow_pilot.ensure_pilot_config()["status"], "configured")
		model = self.fx.get_doc("Flow Model", flow_pilot.MODEL_TITLE)
		self.assertEqual(model.model_id, f"custom_openai/{FALLBACK}")
		self.assertIn(model.model_id, flow_guard.FLOW_APPROVED_MODELS)
		with _set_conf(**{flow_pilot.MODEL_KEY: "example-vendor/pilot-test-model"}):
			self.assertEqual(flow_pilot.ensure_pilot_config()["status"], "model_not_approved")
		self.assertEqual(self._agent(AGENT_TITLE).enabled, 0)  # fail closed: not left live
		self.assertEqual(
			self.fx.get_doc("Flow Model", flow_pilot.MODEL_TITLE).model_id, f"custom_openai/{FALLBACK}"
		)  # and no unapproved id was ever written

	def test_a_drifted_model_is_pinned_again_on_every_migrate(self) -> None:
		self._install_with_key()
		model = self.fx.get_doc("Flow Model", flow_pilot.MODEL_TITLE)
		model.update({"base_url": "https://example.test/v1", "model_id": "custom_openai/other/model"})
		model.save(ignore_permissions=True)
		self.assertEqual(
			flow_pilot.model_refusal(flow_pilot.MODEL_TITLE, AGENT_TITLE), "flow_pilot_model_not_approved"
		)
		flow_pilot.ensure_pilot_config()
		self.assertIsNone(flow_pilot.model_refusal(flow_pilot.MODEL_TITLE, AGENT_TITLE))

	def test_install_is_idempotent(self) -> None:
		self._install_with_key()
		flow_pilot.ensure_pilot_config()
		for title in TITLES:
			self.assertEqual(self.fx.db.count("Flow Agent", {"name": title}), 1)
			self.assertEqual(len(self._agent(title).tools), len(flow_pilot.PILOT_TOOLS))
		self.assertEqual(self.fx.db.count("Flow Model", {"name": flow_pilot.MODEL_TITLE}), 1)

	def test_a_drifted_agent_is_reset_to_the_fixed_config(self) -> None:
		self._install_with_key()
		self.fx.db.set_value("Flow Agent", AGENT_TITLE, "public", 1)
		flow_pilot.ensure_pilot_config()
		self.assertEqual(self._agent(AGENT_TITLE).public, 0)  # C11 holds after every migrate

	def test_install_creates_no_flow_trigger(self) -> None:
		before = self.fx.db.count("Flow Trigger")
		self._install_with_key()
		self.assertEqual(self.fx.db.count("Flow Trigger"), before)  # C13

	def test_no_flow_user_grant_is_made_for_the_pilot_role(self) -> None:
		self._install_with_key()
		for title in TITLES:
			self.assertNotIn(flow_guard.FLOW_USER_ROLE, [row.role for row in self._agent(title).roles])  # C12

	def test_no_valid_model_fails_closed_and_creates_nothing(self) -> None:
		with _set_conf(**{flow_pilot.MODEL_KEY: "not-approved/model"}):
			result = flow_pilot.ensure_pilot_config()
		self.assertEqual(result, {"status": "model_not_approved"})
		for title in TITLES:
			self.assertFalse(self.fx.db.exists("Flow Agent", title))
		self.assertFalse(self.fx.db.exists("Flow Model", flow_pilot.MODEL_TITLE))

	def test_no_key_fails_closed_and_creates_no_agent(self) -> None:
		result = flow_pilot.ensure_pilot_config()
		self.assertEqual(result, {"status": "no_model_provider", "error": "no model provider configured"})
		for title in TITLES:
			self.assertFalse(self.fx.db.exists("Flow Agent", title))
		self.assertFalse(self.fx.db.exists("Flow Model", flow_pilot.MODEL_TITLE))

	def test_losing_the_key_or_the_model_switches_the_installed_agent_off(self) -> None:
		self._install_with_key()
		self._clear_key()
		self.assertEqual(flow_pilot.ensure_pilot_config()["status"], "no_model_provider")
		self.assertEqual(self._agent(AGENT_TITLE).enabled, 0)  # not left live without a provider
		self._store_key()
		self.assertEqual(flow_pilot.ensure_pilot_config()["status"], "configured")
		self.assertEqual(self._agent(AGENT_TITLE).enabled, 1)
		with _set_conf(**{flow_pilot.MODEL_KEY: "not-approved/model"}):
			self.assertEqual(flow_pilot.ensure_pilot_config()["status"], "model_not_approved")
		self.assertEqual(self._agent(AGENT_TITLE).enabled, 0)

	def test_turning_the_flag_off_switches_an_installed_agent_off(self) -> None:
		"""Opus PR #52 B2, Sol 4: the off switch must reach the installed agent, not only the returned status."""
		self._install_with_key()
		self.assertEqual(self._agent(AGENT_TITLE).enabled, 1)
		for value in (False, "0", ""):
			self.fx.db.set_value("Flow Agent", AGENT_TITLE, "enabled", 1)
			with _set_conf(**{flow_pilot.ENABLED_KEY: value}):
				self.assertEqual(flow_pilot.ensure_pilot_config()["status"], "disabled", repr(value))
			self.assertEqual(self._agent(AGENT_TITLE).enabled, 0, repr(value))
		frappe.conf.pop(flow_pilot.ENABLED_KEY, None)  # unset altogether
		self.fx.db.set_value("Flow Agent", AGENT_TITLE, "enabled", 1)
		self.assertEqual(flow_pilot.ensure_pilot_config()["status"], "disabled")
		self.assertEqual(self._agent(AGENT_TITLE).enabled, 0)

	def test_a_missing_flow_tool_switches_an_installed_agent_off(self) -> None:
		self._install_with_key()
		with patch.object(self.fx.db, "exists", side_effect=self._without_run_report(self.fx.db.exists)):
			result = flow_pilot.ensure_pilot_config()
		self.assertEqual(result["status"], "flow_tools_missing")
		self.assertEqual(self._agent(AGENT_TITLE).enabled, 0)

	@staticmethod
	def _without_run_report(original: Callable[..., bool]) -> Callable[..., bool]:
		def exists(doctype: str, name: str | None = None) -> bool:
			if (doctype, name) == ("Flow Tool", "frappe/run_report"):
				return False
			return original(doctype, name)

		return exists

	def test_the_pilot_is_held_while_the_masking_hook_is_missing(self) -> None:
		"""#55 has not merged: no agent, no model, and an installed agent is switched off. Merging this PR activates nothing."""
		self._install_with_key()
		with _masking(False):
			self.assertEqual(flow_pilot.ensure_pilot_config()["status"], "masking_unavailable")
		self.assertEqual(self._agent(AGENT_TITLE).enabled, 0)
		self.assertEqual(
			flow_pilot.ensure_pilot_config()["status"], "configured"
		)  # the hook is back: open again
		self.assertEqual(self._agent(AGENT_TITLE).enabled, 1)

	def test_a_fresh_site_without_the_masking_hook_creates_nothing(self) -> None:
		with _masking(False):
			self.assertEqual(flow_pilot.ensure_pilot_config()["status"], "masking_unavailable")
		self.assertFalse(self.fx.db.exists("Flow Agent", AGENT_TITLE))
		self.assertFalse(self.fx.db.exists("Flow Model", flow_pilot.MODEL_TITLE))

	def test_the_builtin_assistant_is_not_activated(self) -> None:
		"""Flow's ``FlowModel.after_insert`` bootstraps the Assistant for the first ENABLED chat model: the pilot model is
		inserted disabled and enabled afterwards, and an Assistant that is enabled anyway is switched off."""
		self._install_with_key()
		model = self.fx.get_doc("Flow Model", flow_pilot.MODEL_TITLE)
		self.assertEqual(
			getattr(model, "inserted_enabled", 0), 0
		)  # nothing for after_insert to bootstrap from
		self.assertEqual(model.enabled, 1)
		self.assertFalse(self._assistant_enabled())

	def test_an_enabled_builtin_assistant_is_switched_off_by_the_install(self) -> None:
		self._install_with_key()
		self._enable_assistant()
		flow_pilot.ensure_pilot_config()
		self.assertFalse(self._assistant_enabled())
		self.assertEqual(self._agent(AGENT_TITLE).enabled, 1)  # the pilot agent itself stays on

	def _enable_assistant(self) -> None:
		raise NotImplementedError


class TestPilotInstallerSimulated(_InstallerChecks, FrappeTestCase):
	"""Always runs: the installer against the in-memory Flow stand-in."""

	def setUp(self) -> None:
		super().setUp()
		self.fx = _FakeFrappe()
		patcher = patch.object(flow_pilot, "frappe", self.fx)
		patcher.start()
		self.addCleanup(patcher.stop)
		self.conf = _set_conf(**{flow_pilot.ENABLED_KEY: True})
		self.conf.start()
		self.addCleanup(self.conf.stop)
		frappe.conf.pop(flow_pilot.MODEL_KEY, None)  # blank: the default model
		masking = _masking(True)
		masking.start()
		self.addCleanup(masking.stop)

	def _store_key(self) -> None:
		self.fx.store["Flow Provider"][flow_pilot.PROVIDER].__dict__["_secrets"] = {"api_key": TEST_KEY}

	def _clear_key(self) -> None:
		self.fx.store["Flow Provider"][flow_pilot.PROVIDER].__dict__["_secrets"] = {}

	def _assistant_enabled(self) -> bool:
		assistant = self.fx.store.get("Flow Agent", {}).get(flow_pilot.ASSISTANT_AGENT)
		return bool(assistant and assistant.enabled)

	def _enable_assistant(self) -> None:
		doc = _FakeDoc(self.fx.store, "Flow Agent", flow_pilot.ASSISTANT_AGENT, {"enabled": 1})
		doc.insert()


if (
	_flow_installed()
):  # defined only where the Flow DocTypes exist (the Flow pin), so CI reports no skipped test

	class TestPilotInstallerOnFlow(_InstallerChecks, FrappeTestCase):
		"""Runs on a site with Flow installed. FrappeTestCase rolls back once per class, not per test, so each test
		runs inside its own savepoint and rolls back to it: the installer writes the provider, model and agent rows,
		and a later test must start from a site where none of them exist (the first migrate creates the provider
		without a key)."""

		def setUp(self) -> None:
			super().setUp()
			frappe.db.savepoint(_SAVEPOINT)
			self.addCleanup(frappe.db.rollback, save_point=_SAVEPOINT)
			self.fx = frappe
			self.conf = _set_conf(**{flow_pilot.ENABLED_KEY: True})
			self.conf.start()
			self.addCleanup(self.conf.stop)
			frappe.conf.pop(flow_pilot.MODEL_KEY, None)
			masking = _masking(True)
			masking.start()
			self.addCleanup(masking.stop)

		def _set_key(self, value: str) -> None:
			doc = frappe.get_doc("Flow Provider", flow_pilot.PROVIDER)
			doc.set(flow_pilot.KEY_FIELD, value)
			doc.save(ignore_permissions=True)

		def _store_key(self) -> None:
			self._set_key(TEST_KEY)

		def _clear_key(self) -> None:
			self._set_key("")

		def _assistant_enabled(self) -> bool:
			return bool(frappe.db.get_value("Flow Agent", flow_pilot.ASSISTANT_AGENT, "enabled"))

		def _enable_assistant(self) -> None:
			if frappe.db.exists("Flow Agent", flow_pilot.ASSISTANT_AGENT):
				frappe.db.set_value("Flow Agent", flow_pilot.ASSISTANT_AGENT, "enabled", 1)
			else:  # what Flow's own migrate does for an enabled chat model
				from frappe.flow.assistant.assistant import sync_builtin_assistant

				sync_builtin_assistant(model=flow_pilot.MODEL_TITLE)
				frappe.db.set_value("Flow Agent", flow_pilot.ASSISTANT_AGENT, "enabled", 1)

		def _after_migrate_flow_steps(self) -> tuple[dict[str, list[str]], Any]:
			"""The Flow steps of after_migrate in hook order: the pilot step, then the audit. Returns findings
			and the mock that stands in for ``frappe.log_error``."""
			flow_pilot.ensure_pilot_config()
			with patch.object(frappe, "log_error") as log_error:
				findings = flow_guard.assert_flow_controls()
			return findings, log_error

		def test_the_audit_does_not_flag_the_assistant_that_the_pilot_step_switches_off(self) -> None:
			"""P-125: Flow sync re-enables the built-in Assistant on migrate. The pilot step switches it off
			first, so the audit reports the end state and names no false alarm for frappe/Flow."""
			self._install_with_key()
			self._enable_assistant()
			findings, log_error = self._after_migrate_flow_steps()
			self.assertFalse(self._assistant_enabled())
			self.assertNotIn(flow_pilot.ASSISTANT_AGENT, findings.get("flow_agents_outside_allowed_set", []))
			self.assertNotIn(flow_pilot.ASSISTANT_AGENT, findings.get("flow_agents_with_daemon_tools", []))
			for call in log_error.call_args_list:
				self.assertNotIn(flow_pilot.ASSISTANT_AGENT, call.kwargs.get("message", ""))

		def test_an_enabled_agent_outside_the_allowed_set_is_still_reported(self) -> None:
			"""P-125 (real problem): the reorder must not hide a genuine agent outside the allowed set."""
			self._install_with_key()
			rogue = "ACC Rogue Test Agent"
			doc = frappe.new_doc("Flow Agent", title=rogue)
			doc.update(
				{
					"enabled": 1,
					"public": 0,
					"description": "test agent outside the allowed set",
					"instructions": "test",
					"model": flow_pilot.MODEL_TITLE,
					"max_iterations": flow_pilot.MAX_ITERATIONS,
				}
			)
			doc.set("roles", [{"role": "Desk User"}])
			doc.insert(ignore_permissions=True)
			findings, log_error = self._after_migrate_flow_steps()
			self.assertIn(rogue, findings["flow_agents_outside_allowed_set"])
			message = " ".join(str(call.kwargs.get("message", "")) for call in log_error.call_args_list)
			self.assertIn(f"flow_agents_outside_allowed_set: {rogue}", message)
