"""Council D2 pilot policy for the one Frappe Flow management assistant (C11-C14): the server-side rules for it.

Pure: no ``frappe`` import, so the root suite runs it. ``flow_guard.gate`` applies :func:`refusal` to every Flow tool
run whose Flow Session names the pilot agent, on top of the ACC allowlist (``flow_guard.refusal_for``). Both must
pass. Each rule is enforced at the server, whatever the agent's configuration says:

* **Ask only (C14).** Approval Mode lives on the Flow Session and defaults to Auto, so the gate refuses any pilot tool
  run whose session is not in Ask. Auto and Auto-approve never reach the pilot agent's tools.
* **Fixed targets (Flow parity T10).** The pilot agent may call only the targets of ``flow_guard.FLOW_TARGETS`` through
  ``call_api``: the ACC report runner (and then only the ACC reports in its own set, also through ``run_report``), ticket
  detail, and request_action. ``approve_action`` and ``execute_action`` are in no set. Generic reads, writes, scripts,
  knowledge search and sub-agents are refused. The pilot's roles are the two Nod record roles (C-1).
* **One assistant.** There is one agent: no agent-to-agent routing or handoff exists.

**Pilot: temporary restrictions** — ticket detail, propose action, customer and booking reads run on the Flow transport;
the Nod client was retired on 2026-12-10 and this assistant replaces it. A reports-only assistant is NOT the target end state (owner directive
2026-12-10). Ticket detail, propose action and the customer and booking context (``ticket_context``) run on the Flow
transport of the parity PR (``flow_guard`` T1 to T17); the pilot stays synthetic-data only. Execute and approve stay refused
for Flow by design.

The constants are the ACC names of :mod:`ai_call_center.nod_mcp`. ``tests/test_flow_pilot.py`` (Frappe) asserts they
still equal those names, so a rename there fails CI.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

MANAGEMENT_AGENT = "ACC Management Assistant"  # Pilot: temporary restrictions (see the module docstring)

ASK_MODE = "Ask"
CALL_TOOL = "call_api"  # Frappe Flow's built-in call_api (frappe/call_api)
REPORT_TOOL = "run_report"  # Frappe Flow's built-in run_report (frappe/run_report)

QUERY_REPORT = "frappe.desk.query_report.run"

TICKET_DETAIL = "ai_call_center.api.management_read.ticket_detail"
TICKET_CONTEXT = "ai_call_center.api.management_read.ticket_context"
REQUEST_ACTION = "ai_call_center.api.management.request_action"
SUPERVISOR_ROLE = "AI Team Supervisor"
MANAGER_ROLE = "AI Operations Manager"

TEAM_QUEUE = "AI Team Queue"  # the supervisor's own-team ticket queue (native scope: ai_team_queue.py)
OPERATIONS_KPIS = "AI Operations KPIs"
STAFFING = "AI Staffing Suggestion"

PILOT_AGENTS: Mapping[str, Mapping[str, Any]] = {
	MANAGEMENT_AGENT: {
		"roles": (
			SUPERVISOR_ROLE,
			MANAGER_ROLE,
		),  # the two Nod record roles (``nod_access.NOD_RECORD_ROLES``)
		"targets": frozenset({QUERY_REPORT, TICKET_DETAIL, TICKET_CONTEXT, REQUEST_ACTION}),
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
EXTRA_PARAMS_REFUSED = "flow_pilot_extra_params_refused"
MODEL_CHANGED_SINCE_PIN = "flow_pilot_model_changed_since_pin"
HELPER_MODEL_SET = "flow_pilot_helper_model_set"
EMBEDDING_MODEL_SET = "flow_pilot_embedding_model_set"
SESSION_FROZEN = "flow_pilot_session_frozen"
PREPARED_REPORT_REFUSED = "flow_pilot_prepared_report_refused"
ENDPOINT_NOT_PINNED = "flow_pilot_endpoint_not_pinned"
PILOT_DISABLED = "flow_pilot_disabled"
NO_PROVIDER = "flow_pilot_no_provider"


def canonical_model_id(model: str) -> str:
	"""The id Flow stores for an OpenRouter model: ``custom_openai/<id>``. Idempotent, like Flow's own prefixing."""
	prefix = f"{PROVIDER}/"
	return model if model.startswith(prefix) else prefix + model


def _same_url(value: Any, expected: str) -> bool:
	return isinstance(value, str) and value.strip().rstrip("/") == expected


# Flow Model "Extra Params" (a JSON object) is merged by the harness into the model request AFTER the model name and
# messages (``flow/harness/.../model/litellm.py``), so a key such as ``model``, ``api_base``, ``base_url`` or ``api_key``
# could re-route an approved model row. The pilot allows no extra parameter at all: the allowlist is EMPTY on purpose
# (simplest fail-closed control; widen it only by a reviewed change). Empty, ``{}`` and blank text are fine.
ALLOWED_EXTRA_PARAMS: frozenset[str] = frozenset()


def extra_params_refusal(raw: Any) -> str | None:
	""":data:`EXTRA_PARAMS_REFUSED` unless ``raw`` (a Flow Model's Extra Params: JSON text, a dict, or empty) is empty or
	holds only keys in :data:`ALLOWED_EXTRA_PARAMS`. Text that is not a JSON object is refused (fail closed)."""
	if raw is None:
		return None
	value: Any = raw
	if isinstance(raw, str):
		if not raw.strip():
			return None
		try:
			value = json.loads(raw)
		except ValueError:
			return EXTRA_PARAMS_REFUSED
	if not isinstance(value, dict):
		return EXTRA_PARAMS_REFUSED
	if all(isinstance(key, str) and key in ALLOWED_EXTRA_PARAMS for key in value):
		return None
	return EXTRA_PARAMS_REFUSED


def aux_model_refusal(small_model: Any, embedding_model: Any) -> str | None:
	"""The helper (``Flow Settings.small_model``) and embedding (``Flow Knowledge Settings.embedding_model``) models are
	separate inference routes with their own credentials, outside the pinned session model. The pilot requires BOTH to be
	empty (default deny); any value is refused."""
	if small_model:
		return HELPER_MODEL_SET
	if embedding_model:
		return EMBEDDING_MODEL_SET
	return None


def report_name_of(tool: Any, args: Any) -> str | None:
	"""The report a ``run_report`` / ``call_api`` (report runner) call names, or None."""
	inner = args.get("args") if tool == CALL_TOOL and isinstance(args, dict) else args
	name = inner.get("report_name") if isinstance(inner, dict) else None
	return name if isinstance(name, str) else None


def model_refusal(facts: Mapping[str, Any] | None, session_created: Any = None) -> str | None:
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
	if extra_params_refusal(facts.get("extra_params")) is not None:
		return EXTRA_PARAMS_REFUSED
	# The daemon holds the route it was given at the session start. It is kept consistent by refusing mutation, not by
	# synchronising it: a model or provider row modified after the session was created is refused.
	if session_created is not None:
		for stamp in (facts.get("modified"), facts.get("provider_modified")):
			if stamp is not None and stamp > session_created:
				return MODEL_CHANGED_SINCE_PIN
	return None


# --- pilot-account allowlist (System Manager self-grant control, owner rule docs/12 §2.7) -----------------------------
# Admission by role alone does not bind a System Manager: they can grant themselves the pilot role. Admission therefore
# also needs the session owner on a named allowlist that lives in the site config (``site_config.json``, edited with
# bench, not through the Desk), the same place as the pilot's other deployment switches (``flow_pilot.ENABLED_KEY``,
# ``MODEL_KEY``). Empty or missing means nothing is admitted. A System Manager or Administrator is refused even when
# named: the allowlist is for plain pilot accounts (synthetic accounts, owner decision 8).
PILOT_ACCOUNTS_KEY = "ai_call_center_flow_pilot_accounts"  # list of user names, or one comma-separated string
FORBIDDEN_OWNER_ROLES = frozenset({"System Manager", "Administrator"})
FORBIDDEN_OWNERS = frozenset({"Administrator", "Guest"})


def pilot_accounts(raw: Any) -> frozenset[str]:
	"""The allowlisted user names in the site config value ``raw`` (a list/tuple/set of names, or one comma-separated
	string). Anything else, and every blank or non-text entry, yields nothing: the list fails closed."""
	if isinstance(raw, str):
		items: Any = raw.split(",")
	elif isinstance(raw, (list, tuple, set, frozenset)):
		items = raw
	else:
		return frozenset()
	return frozenset(item.strip() for item in items if isinstance(item, str) and item.strip())


def account_refusal(owner: Any, roles: Any, allowlist: frozenset[str]) -> bool:
	"""True when the session owner is NOT admitted by the account rules: not on ``allowlist`` (empty refuses all), or
	``Administrator``/``Guest``, or holding ``System Manager`` or ``Administrator`` as a role (even when allowlisted)."""
	if not isinstance(owner, str) or not owner or owner in FORBIDDEN_OWNERS or owner not in allowlist:
		return True
	return bool(FORBIDDEN_OWNER_ROLES & set(roles or ()))


# --- ticket subject placeholder (Council condition C-2, unanimous) ---------------------------------------------------
# The ticket ``subject`` is free text a customer can fill with a name or other identity data, and name-shaped text has no
# reliable mask. A report served to Flow therefore never carries it: the value is replaced here, where the report result
# is produced (``ai_team_queue.execute``), before the callback response is masked. The Desk and Nod views are unchanged.
SUBJECT_PLACEHOLDER = "[subject withheld]"
SUBJECT_FIELD = "subject"


def withhold_subjects(rows: Any) -> list[Any]:
	"""A copy of the report ``rows`` with every row's ``subject`` value replaced by :data:`SUBJECT_PLACEHOLDER`.

	Only a row that has the key is changed (a caller without read access to the field has no such key: nothing is added).
	The input list and its rows are never modified."""
	out: list[Any] = []
	for row in rows or ():
		if isinstance(row, Mapping) and SUBJECT_FIELD in row:
			row = {**row, SUBJECT_FIELD: SUBJECT_PLACEHOLDER}
		out.append(row)
	return out
