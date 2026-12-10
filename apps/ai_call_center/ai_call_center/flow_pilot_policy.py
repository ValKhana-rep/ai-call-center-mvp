"""Council D2 pilot policy for the one Frappe Flow management assistant (C11-C14): the server-side rules for it.

Pure: no ``frappe`` import, so the root suite runs it. ``flow_guard.gate`` applies :func:`refusal` to every Flow tool
run whose Flow Session names the pilot agent, on top of the ACC allowlist (``flow_guard.refusal_for``). Both must
pass. Each rule is enforced at the server, whatever the agent's configuration says:

* **Ask only (C14).** Approval Mode lives on the Flow Session and defaults to Auto, so the gate refuses any pilot tool
  run whose session is not in Ask. Auto and Auto-approve never reach the pilot agent's tools.
* **Fixed targets.** The pilot agent may call only the ACC report runner through ``call_api``, and only the ACC
  reports in its own set through ``run_report`` or ``call_api``. ``approve_action``, ``execute_action``, ticket
  detail and request_action are in no set. Generic reads, writes, scripts, knowledge search and sub-agents are refused.
* **Everything reachable today, nothing more.** The set is the three ACC reports #45 already guards: the team queue
  (own teams, the native report scope) and the two MIS reports. Nothing here widens #45's guard or adds a boundary
  method. There is one agent: no agent-to-agent routing or handoff exists.

**Pilot: temporary restrictions** — ticket detail, propose action, customer and booking reads arrive in the Flow parity
PR; Nod remains until replacement acceptance. A reports-only assistant is NOT the target end state (owner directive
2026-12-10): ticket detail and propose need a Flow transport the boundary accepts (new code, separate PR), and execute
and approve stay refused for Flow by design.

The constants are the ACC names of :mod:`ai_call_center.nod_mcp`. ``tests/test_flow_pilot.py`` (Frappe) asserts they
still equal those names, so a rename there fails CI.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

MANAGEMENT_AGENT = "ACC Management Assistant"  # Pilot: temporary restrictions (see the module docstring)

ASK_MODE = "Ask"
CALL_TOOL = "call_api"  # Frappe Flow's built-in call_api (frappe/call_api)
REPORT_TOOL = "run_report"  # Frappe Flow's built-in run_report (frappe/run_report)

QUERY_REPORT = "frappe.desk.query_report.run"

TEAM_QUEUE = "AI Team Queue"  # the supervisor's own-team ticket queue (native scope: ai_team_queue.py)
OPERATIONS_KPIS = "AI Operations KPIs"
STAFFING = "AI Staffing Suggestion"

PILOT_AGENTS: Mapping[str, Mapping[str, Any]] = {
	MANAGEMENT_AGENT: {
		"role": "AI Operations Manager",
		"targets": frozenset({QUERY_REPORT}),
		"reports": frozenset({TEAM_QUEUE, OPERATIONS_KPIS, STAFFING}),
	},
}


def refusal(agent: str | None, approval_mode: str | None, tool: Any, args: Any) -> str | None:
	"""The refusal reason for one Flow tool run in a session of ``agent`` in ``approval_mode``, or None.

	None also covers every session that is not a pilot agent's: those are left to the ACC allowlist. Pure: the caller
	supplies the session's agent and mode, and the tool call.
	"""
	spec = PILOT_AGENTS.get(agent) if isinstance(agent, str) else None
	if spec is None:
		return None
	if approval_mode != ASK_MODE:
		return "flow_pilot_ask_required"
	if tool == REPORT_TOOL:
		return _report_refusal(spec, args)
	if tool != CALL_TOOL:
		return "flow_pilot_tool_not_allowed"
	if not isinstance(args, dict):
		return "flow_arguments_invalid"
	method = args.get("method")
	if not isinstance(method, str) or method not in spec["targets"]:
		return "flow_pilot_target_not_allowed"
	if method == QUERY_REPORT:
		inner = args.get("args")
		return _report_refusal(spec, {} if inner is None else inner)
	return None


def _report_refusal(spec: Mapping[str, Any], args: Any) -> str | None:
	"""A report run is allowed only for a report in the agent's own set (the ACC filter rules still apply in the gate)."""
	if not isinstance(args, dict):
		return "flow_arguments_invalid"
	report = args.get("report_name")
	if not isinstance(report, str) or report not in spec["reports"]:
		return "flow_pilot_report_not_allowed"
	return None


# --- model pinning (owner directive 2026-12-10: OpenRouter only, no silent re-routing) ------------------------------------
PROVIDER = "custom_openai"  # Flow Provider "OpenAI-compatible endpoint"; Flow stores the model as ``custom_openai/<id>``
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"  # fixed; not configurable
DEFAULT_MODEL = "anthropic/claude-haiku-5.5"  # OpenRouter id (FLOW-MODEL-RECOMMENDATIONS.md, 2026-12-10)
FALLBACK_MODEL = "openai/gpt-oss-120b"
APPROVED_OPENROUTER_MODELS: tuple[str, ...] = (DEFAULT_MODEL, FALLBACK_MODEL)
# What Flow stores in ``Flow Model.model_id`` and what ``flow_guard.FLOW_APPROVED_MODELS`` compares (``_apply_provider``
# prefixes the provider, ``frappe/flow/doctype/flow_model/flow_model.py:_apply_provider``).
APPROVED_MODEL_IDS: frozenset[str] = frozenset(f"{PROVIDER}/{model}" for model in APPROVED_OPENROUTER_MODELS)

MODEL_NOT_APPROVED = "flow_pilot_model_not_approved"
ENDPOINT_NOT_PINNED = "flow_pilot_endpoint_not_pinned"
PILOT_DISABLED = "flow_pilot_disabled"
NO_PROVIDER = "flow_pilot_no_provider"


def canonical_model_id(model: str) -> str:
	"""The id Flow stores for an OpenRouter model: ``custom_openai/<id>``. Idempotent, like Flow's own prefixing."""
	prefix = f"{PROVIDER}/"
	return model if model.startswith(prefix) else prefix + model


def _same_url(value: Any, expected: str) -> bool:
	return isinstance(value, str) and value.strip().rstrip("/") == expected


def model_refusal(facts: Mapping[str, Any] | None) -> str | None:
	"""The refusal reason when the model a pilot session would use is not the approved OpenRouter route, else None.

	``facts`` are read from the Flow Model and its Flow Provider by the caller: ``model_id``, ``provider``, ``enabled``,
	``base_url`` and ``has_api_key`` of the Flow Model, and ``provider_base_url`` and ``provider_enabled`` of the provider
	row. The route is pinned when ALL hold: the model id is one of :data:`APPROVED_MODEL_IDS`; its provider is
	:data:`PROVIDER`; the Flow Model's own ``base_url`` is exactly :data:`OPENROUTER_BASE_URL` (it takes precedence over
	the provider's: ``frappe/flow/lib/model.py:model_config``); the Flow Model carries no key of its own (it takes
	precedence over the provider's key); the provider row is enabled and points at OpenRouter too. ``None`` facts (the
	model is gone) are refused."""
	if not facts or not facts.get("enabled"):
		return MODEL_NOT_APPROVED
	if facts.get("model_id") not in APPROVED_MODEL_IDS or facts.get("provider") != PROVIDER:
		return MODEL_NOT_APPROVED
	if not _same_url(facts.get("base_url"), OPENROUTER_BASE_URL) or facts.get("has_api_key"):
		return ENDPOINT_NOT_PINNED
	if not facts.get("provider_enabled") or not _same_url(
		facts.get("provider_base_url"), OPENROUTER_BASE_URL
	):
		return ENDPOINT_NOT_PINNED
	return None
