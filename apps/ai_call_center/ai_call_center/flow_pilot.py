"""Council D2 pilot for Frappe Flow (OMEN only): one management assistant, installed by ``after_migrate``.

Off by default. Nothing is created unless the site config ``ai_call_center_flow_pilot_enabled`` is strictly true, and
the switch really switches it off: with the flag unset or false every migrate sets an installed pilot agent
``enabled=0``, and the gate refuses its sessions (:func:`state_refusal`) whatever the agent row says.

Inference goes through OpenRouter only, on the approved models of :mod:`ai_call_center.flow_pilot_policy` (its default
and its one fallback; the site config ``ai_call_center_flow_pilot_model`` may name the fallback, and a blank value means
the default; any other value fails closed). The route is pinned on the
Flow Model itself (provider ``custom_openai``, ``base_url`` = :data:`OPENROUTER_BASE_URL`, no key of its own, readable
only by the pilot role), because a Flow Model's own endpoint and key take precedence over its provider's
(``frappe/flow/lib/model.py:model_config``). :func:`model_refusal` re-checks that route on every pilot session start
(:func:`pin_session`), tool callback and session turn, so a session cannot be moved to another model or endpoint.

The API key is never in this code, the site config or the repository. The operator enters it in the Flow Provider's
``api_key`` Password field (Frappe's encrypted secret store), and the installer only checks that one is set.

**The pilot is held until the masking hook exists.** Activation needs ``ai_call_center.flow_mask.mask_callback_body``
(PR #55). Until it is importable the installer refuses to activate (``masking_unavailable``), switches an installed
agent off, and :func:`state_refusal` refuses its sessions, so merging this PR on its own activates nothing.

The installer fails closed. With no valid model, no key, no masking hook or missing Flow tools it creates nothing and
switches an installed agent off. When configured it creates or updates, idempotently, and re-applies the fixed values
on every migrate:

* Flow Provider ``custom_openai`` (OpenAI-compatible) with the OpenRouter base URL, and no key written;
* Flow Model ``ACC Pilot Model`` on that provider, pinned to OpenRouter and to the pilot role. It is inserted disabled
  and enabled afterwards: Flow's ``FlowModel.after_insert`` creates the built-in Assistant (every built-in tool, no
  roles) for the first enabled chat model, and this pilot must not activate it. The built-in Assistant is also switched
  off if it is enabled (it is refused at admission regardless: ``flow_guard.FLOW_ALLOWED_AGENTS`` does not list it);
* one Flow Agent, ``ACC Management Assistant``: not Public, enabled, the two Nod roles (``AI Team Supervisor`` and
  ``AI Operations Manager``, FLOW-PARITY T10; each Flow Model and Agent role list is exactly these two), tools
  ``frappe/call_api`` and ``frappe/run_report`` only, no knowledge base, skills or sub-agents, and no Flow Trigger.

There is one agent and no agent-to-agent routing. Ask-only is not stored on the agent (Approval Mode is a Flow Session
field). It is enforced at the gate by :mod:`ai_call_center.flow_pilot_policy`. The fixed tool set, the roles and the
reports (the team queue and the two MIS reports) are enforced there too (C14).

**Pilot: temporary restrictions** — the Flow parity PR adds ticket detail, propose action and the customer and booking
context (``ticket_context``) to the three reports; the pilot stays synthetic-data only and the Nod client was retired on
2026-12-10 and this assistant replaces it. Reports-only was never the end state (owner directive 2026-12-10).
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe.utils import get_datetime

from ai_call_center import flow_guard, flow_pilot_policy, nod_mcp

ENABLED_KEY = "ai_call_center_flow_pilot_enabled"
MODEL_KEY = "ai_call_center_flow_pilot_model"  # an approved OpenRouter model id; blank means the default

PROVIDER = (
	flow_pilot_policy.PROVIDER
)  # Flow Provider: "OpenAI-compatible endpoint" (flow_provider.json options)
OPENROUTER_BASE_URL = flow_pilot_policy.OPENROUTER_BASE_URL  # the only endpoint the pilot uses
KEY_FIELD = (
	"api_key"  # the Flow Provider Password field the operator fills in; this module only checks it is set
)
NO_PROVIDER_ERROR = "no model provider configured"
MODEL_TITLE = "ACC Pilot Model"
PILOT_TOOLS = ("frappe/call_api", "frappe/run_report")  # frappe.flow.tools.builtins.builtin_name(slug)
MAX_ITERATIONS = 8
ASSISTANT_AGENT = "frappe/Flow"  # frappe.flow.assistant.ASSISTANT_AGENT_NAME: Flow's built-in Assistant

AGENTS: dict[str, dict[str, Any]] = {
	flow_pilot_policy.MANAGEMENT_AGENT: {
		"roles": flow_pilot_policy.PILOT_AGENTS[flow_pilot_policy.MANAGEMENT_AGENT]["roles"],
		"description": (
			"Pilot (Council D2): management assistant for operations management. Pilot: temporary restrictions - "
			"synthetic data only; ticket detail, propose action and customer and booking context run on the Flow "
			"parity transport; the Nod client was retired on 2026-12-10 "
			"and this assistant replaces it."
		),
		"instructions": (
			"You answer questions for operations management with three reports: AI Team Queue (the open tickets "
			"of the requesting user's own teams), AI Operations KPIs and AI Staffing Suggestion, and with the "
			"ticket detail of one ticket the user may read. A supervisor may ask you to propose reassigning a "
			"ticket or requesting a customer callback. A proposal only asks a manager to decide: you cannot "
			"approve or execute anything. For one ticket you may also read its customer and booking context "
			"(ticket_context): whether a customer is on file, the contact preference, the last ticket activity "
			"date and the next appointment, and nothing else.\n"
			"Argument names. Use exactly the names below; a call with any other argument name is refused. With "
			"the call_api tool, put the path in method and the arguments in args.\n"
			"Use the run_report tool with exactly these arguments: report_name, filters, limit.\n"
			"Call frappe.desk.query_report.run with exactly these arguments: report_name, filters.\n"
			"Filters of AI Team Queue: status_category, team, priority.\n"
			"Filters of AI Operations KPIs: from_date, to_date, grouping.\n"
			"Filters of AI Staffing Suggestion: to_date, shift_minutes, target_utilization.\n"
			"Call ai_call_center.api.management_read.ticket_detail with exactly these arguments: ticket_id.\n"
			"Call ai_call_center.api.management_read.ticket_context with exactly these arguments: ticket_id.\n"
			"Call ai_call_center.api.management.request_action with exactly these arguments: action, target_id, "
			"args, reason, expected_version, idempotency_key.\n"
			"In request_action: action is reassign_ticket or request_callback; target_id is the ticket id; "
			"expected_version is the version value that ticket_detail returned for that ticket, copied exactly, "
			"so read the ticket detail first; idempotency_key is a new short unique key of your own (letters, "
			"digits and hyphens, at most 64 characters), a new one for every new proposal; reason is one short "
			"sentence without phone numbers, e-mail addresses or customer names; args depends on the action.\n"
			"Action reassign_ticket: args has exactly these keys: assignee.\n"
			"Action request_callback: args has exactly these keys: none.\n"
			"For request_callback, args is an empty object. For reassign_ticket, assignee is one agent alias "
			"from the assignable list that ticket_detail returned for that same ticket, copied exactly. An agent "
			"alias is agent- followed by ten letters; assigned_to lists the current assignees as aliases. An "
			"alias names no person: never present one as a name, never guess or invent an assignee, and never use "
			"an e-mail address, a user id or a person's name as the assignee. If assignable is empty, say that no "
			"eligible agent is available and do not call request_action. If the user names a person instead of an "
			"alias, say that you can assign only by alias and list the aliases in assignable.\n"
			"Pilot: temporary restrictions. Typed contact details and customer names are refused before they reach "
			"you, and the Nod client was retired on 2026-12-10 and this assistant replaces it. "
			"Refer to tickets by id, never by customer name."
		),
	},
}


def ensure_pilot_config() -> dict[str, str]:
	"""``after_migrate``: install or refresh the pilot agent when it is enabled, held-open conditions are met and a
	provider is set. Returns its status. Every status other than ``configured`` leaves an installed agent switched off."""
	if not nod_mcp.flag_enabled(ENABLED_KEY):
		return _switch_off({"status": "disabled"})
	if not frappe.db.exists("DocType", "Flow Agent"):
		return {"status": "flow_not_installed"}
	if flow_guard.flow_masking_hook() is None:
		return _switch_off({"status": flow_guard.MASKING_UNAVAILABLE})  # pilot hold: PR #55 has not merged
	model = _configured_model()
	if model is None:
		return _switch_off({"status": "model_not_approved"})
	_upsert_provider()
	if not _provider_key_set():
		return _no_provider()
	missing = [tool for tool in PILOT_TOOLS if not frappe.db.exists("Flow Tool", tool)]
	if missing:
		# An agent without its tools is not the pilot: refuse to create a partial one.
		return _switch_off({"status": "flow_tools_missing", "tools": ", ".join(missing)})
	_upsert_model(model)
	_switch_off_assistant()
	for title, spec in AGENTS.items():
		_upsert_agent(title, spec)
	return {"status": "configured"}


def _configured_model() -> str | None:
	"""The approved OpenRouter model id the site selects: the default when the config is blank, else only an approved id
	(with or without Flow's ``custom_openai/`` prefix). Anything else is None, so the pilot is not configured."""
	value = str(frappe.conf.get(MODEL_KEY) or "").strip()
	if not value:
		return flow_pilot_policy.DEFAULT_MODEL
	value = value.removeprefix(f"{PROVIDER}/")
	return value if value in flow_pilot_policy.APPROVED_OPENROUTER_MODELS else None


def _switch_off(result: dict[str, str]) -> dict[str, str]:
	"""Set an installed pilot agent ``enabled=0`` (never left live on an invalid configuration) and return ``result``."""
	if frappe.db.exists("DocType", "Flow Agent"):
		for title in AGENTS:
			if frappe.db.exists("Flow Agent", title):
				doc = frappe.get_doc("Flow Agent", title)
				doc.enabled = 0
				doc.save(ignore_permissions=True)
	return result


def _no_provider() -> dict[str, str]:
	"""Fail closed: no model provider, no pilot. An agent installed earlier is switched off, not left live."""
	return _switch_off({"status": "no_model_provider", "error": NO_PROVIDER_ERROR})


def _provider_key_set() -> bool:
	"""Whether the operator has stored an OpenRouter key on the provider. The value is only tested, never kept or shown."""
	if not frappe.db.exists("Flow Provider", PROVIDER):
		return False
	return bool(frappe.get_doc("Flow Provider", PROVIDER).get_password(KEY_FIELD, raise_exception=False))


def _upsert_provider() -> None:
	"""The OpenAI-compatible provider row, pointed at OpenRouter. No key is written (the operator sets it in Desk)."""
	doc = (
		frappe.get_doc("Flow Provider", PROVIDER)
		if frappe.db.exists("Flow Provider", PROVIDER)
		else frappe.new_doc("Flow Provider", provider=PROVIDER)
	)
	wanted = {"enabled": 1, "base_url": OPENROUTER_BASE_URL}
	if not doc.is_new() and _same(doc, wanted):
		return  # an unchanged row is not saved: a save moves ``modified``, which the session pin watches
	doc.update(wanted)
	doc.save(ignore_permissions=True)


def _same(doc: Any, wanted: dict[str, Any]) -> bool:
	"""Whether ``doc`` already holds every wanted value (blank and missing text are equal)."""
	return all((doc.get(key) or "") == (value or "") for key, value in wanted.items())


def _upsert_model(model: str) -> None:
	"""The pilot Flow Model, pinned: provider, canonical id, OpenRouter ``base_url`` on the model itself and the pilot role
	only. No key is written, and none is cleared here: a model-level key is refused at the gate (:func:`model_refusal`)."""
	values: dict[str, Any] = {
		"embedding": 0,
		"provider": PROVIDER,
		"model_id": flow_pilot_policy.canonical_model_id(model),
		"base_url": OPENROUTER_BASE_URL,
		"extra_params": None,  # (a JSON column rejects "") no extra parameter can re-route the request (flow_pilot_policy.ALLOWED_EXTRA_PARAMS)
	}
	roles = [{"role": role} for role in dict.fromkeys(r for title in AGENTS for r in AGENTS[title]["roles"])]
	if frappe.db.exists("Flow Model", MODEL_TITLE):
		doc = frappe.get_doc("Flow Model", MODEL_TITLE)
		wanted = {**values, "enabled": 1}
		if _same(doc, wanted) and {r.role for r in doc.get("roles") or []} == {r["role"] for r in roles}:
			return  # unchanged: not saved, so ``modified`` (watched by the session pin) only moves on a real change
		doc.update(wanted)
		doc.set("roles", roles)
		doc.save(ignore_permissions=True)
		return
	doc = frappe.new_doc("Flow Model", title=MODEL_TITLE)
	# Inserted disabled: FlowModel.after_insert bootstraps the built-in Assistant for an enabled chat model.
	doc.update({**values, "enabled": 0})
	doc.set("roles", roles)
	doc.insert(ignore_permissions=True)
	doc.enabled = 1
	doc.save(ignore_permissions=True)


def _switch_off_assistant() -> None:
	"""Flow's built-in Assistant must not be live on this site. It is created for the first enabled chat model (not by
	:func:`_upsert_model`, which enables the model after insert) or by Flow's own migrate, and ACC admission refuses its
	sessions anyway; this keeps the agent row off as well."""
	if frappe.db.exists("Flow Agent", ASSISTANT_AGENT) and frappe.db.get_value(
		"Flow Agent", ASSISTANT_AGENT, "enabled"
	):
		frappe.db.set_value("Flow Agent", ASSISTANT_AGENT, "enabled", 0)


def _upsert_agent(title: str, spec: dict[str, Any]) -> None:
	"""The pilot agent, set to the fixed configuration. Nothing outside this list is kept (tools, roles, the rest)."""
	if frappe.db.exists("Flow Agent", title):
		doc = frappe.get_doc("Flow Agent", title)
	else:
		doc = frappe.new_doc("Flow Agent", title=title)
	doc.update(
		{
			"enabled": 1,
			"public": 0,  # C11: never a Public agent
			"description": spec["description"],
			"instructions": spec["instructions"],
			"model": MODEL_TITLE,
			"max_iterations": MAX_ITERATIONS,
		}
	)
	doc.set("tools", [{"tool": tool} for tool in PILOT_TOOLS])  # C14: fixed tool set
	doc.set("roles", [{"role": role} for role in spec["roles"]])  # the two Nod roles, and no Flow grant (C12)
	doc.set("knowledge_bases", [])  # no knowledge base in the pilot
	doc.set("skills", [])
	doc.set("sub_agents", [])
	if doc.is_new():
		doc.insert(ignore_permissions=True)
	else:
		doc.save(ignore_permissions=True)


def pilot_agent_names() -> list[str]:
	"""The pilot agent titles (their Flow Agent names). Used by the tests and the after_migrate check."""
	return sorted(AGENTS)


# --- run-time checks, applied by flow_guard (callback gate, session turns) and pin_session --------------------------------


def state_refusal() -> str | None:
	"""Why the pilot may not run right now, or None. Checked on every session start, tool callback and session turn, so
	the flag, the provider key and the masking hook are not only install-time conditions: a session that was started
	earlier stops at its next callback or turn once the pilot is switched off or its key is removed."""
	if not nod_mcp.flag_enabled(ENABLED_KEY):
		return flow_pilot_policy.PILOT_DISABLED
	if not _provider_key_set():
		return flow_pilot_policy.NO_PROVIDER
	if flow_guard.flow_masking_hook() is None:
		return flow_guard.MASKING_UNAVAILABLE
	return aux_model_refusal()


def aux_model_refusal() -> str | None:
	"""The pilot needs ``Flow Settings.small_model`` (the helper: titles, suggested replies, the Auto reviewer) and
	``Flow Knowledge Settings.embedding_model`` EMPTY. Each is a separate inference route with its own credentials that the
	pinned session model does not cover, so any value is refused at session start, callback and turn."""
	if not (
		frappe.db.exists("DocType", "Flow Settings")
		and frappe.db.exists("DocType", "Flow Knowledge Settings")
	):
		return None
	return flow_pilot_policy.aux_model_refusal(
		frappe.db.get_single_value("Flow Settings", "small_model"),
		frappe.db.get_single_value("Flow Knowledge Settings", "embedding_model"),
	)


def _model_facts(name: Any) -> dict[str, Any] | None:
	"""What :func:`flow_pilot_policy.model_refusal` needs, read from the Flow Model named ``name`` and its provider."""
	if not isinstance(name, str) or not name or not frappe.db.exists("Flow Model", name):
		return None
	doc = frappe.get_doc("Flow Model", name)
	provider = (
		frappe.db.get_value("Flow Provider", doc.provider, ["enabled", "base_url", "modified"], as_dict=True)
		if doc.provider and frappe.db.exists("Flow Provider", doc.provider)
		else None
	)
	return {
		"enabled": doc.enabled,
		"model_id": doc.model_id,
		"provider": doc.provider,
		"base_url": doc.base_url,
		"has_api_key": bool(doc.get_password("api_key", raise_exception=False)),
		"provider_enabled": bool(provider and provider.enabled),
		"provider_base_url": provider.base_url if provider else None,
		"extra_params": doc.get("extra_params"),
		"modified": get_datetime(doc.modified) if doc.get("modified") else None,
		"provider_modified": get_datetime(provider.modified)
		if provider and getattr(provider, "modified", None)
		else None,
	}


def model_refusal(session_model: Any, agent: str, session_created: Any = None) -> str | None:
	"""The refusal reason when the model a session of ``agent`` uses (the session's own, else the agent's) is not the
	approved OpenRouter route (:func:`flow_pilot_policy.model_refusal`), or when its row was modified after the session
	was created (``session_created``), else None."""
	name = session_model or frappe.db.get_value("Flow Agent", agent, "model")
	return flow_pilot_policy.model_refusal(_model_facts(name), session_created)


def run_refusal(agent: str, session_model: Any, session_created: Any = None) -> str | None:
	"""The state and model checks for a session of the pilot ``agent``: used on a tool callback and on a session turn."""
	return state_refusal() or model_refusal(session_model, agent, session_created)


def prepared_report_refusal(tool: Any, args: Any) -> str | None:
	"""Reports a pilot run may name must be live: a Report with ``prepared_report`` set is refused. It would be served from
	a cached Prepared Report (so the report function, and its subject placeholder, would not run) or dispatched to a
	background job that delivers without the HTTP gate. Refusing is simpler and safer than masking at delivery."""
	name = flow_pilot_policy.report_name_of(tool, args)
	if name and frappe.db.get_value("Report", name, "prepared_report"):
		return flow_pilot_policy.PREPARED_REPORT_REFUSED
	return None


def validate_flow_model(doc: Any, method: str | None = None) -> None:
	"""``validate`` doc_event on Flow Model (hooks.py): a model that carries an approved pilot model id may not be saved
	with Extra Params outside the allowlist (empty), for a new model and an edited one alike (``before_validate`` is
	not used: Frappe runs the controller's ``validate`` first, so Flow's own normalisation and JSON parsing have run
	when this hook sees the prefixed model id and the parsed Extra Params)."""
	if doc.get("model_id") not in flow_pilot_policy.APPROVED_MODEL_IDS:
		return
	reason = flow_pilot_policy.extra_params_refusal(doc.get("extra_params"))
	if reason is None:
		return
	flow_guard._refuse(
		flow_guard.FlowSessionRefused,
		flow_guard.FLOW_SESSION_AUDIT_ACTION,
		actor=frappe.session.user or "Guest",
		details={"refusal": reason, "doctype": "Flow Model"},
		result_code=reason,
	)


def refuse_model_change(doc: Any, method: str | None = None) -> None:
	"""``validate`` doc_event on Flow Session: the model of an existing pilot session may not be changed by a document
	save (the daemon holds the route it was started with; it is kept consistent by refusing mutation, not by
	synchronising). ``FlowSession.set_model`` and ``rewind`` write with ``db_set`` and are refused at the request
	(:func:`flow_guard.refuse_flow_session_turn`)."""
	if doc.get("agent") not in AGENTS or doc.is_new() or not doc.has_value_changed("model"):
		return
	flow_guard._refuse(
		flow_guard.FlowSessionRefused,
		flow_guard.FLOW_SESSION_AUDIT_ACTION,
		actor=frappe.session.user or "Guest",
		details={"refusal": flow_pilot_policy.SESSION_FROZEN, "field": "model"},
		result_code=flow_pilot_policy.SESSION_FROZEN,
	)


def pin_session(doc: Any, method: str | None = None) -> None:
	"""``before_insert`` doc_event on Flow Session (hooks.py, after ``flow_guard.admit_flow_session``): a session of the pilot
	agent is refused at its start, before any daemon session or model turn, when the pilot is off, held or unconfigured, or
	when the model it would use (the one chosen at ``create_session(model=...)``, else the agent's) is not the pinned
	OpenRouter route. Sessions of other agents are left to ``admit_flow_session``, which refuses them."""
	agent = doc.get("agent")
	if agent not in AGENTS:
		return
	doc.approval_mode = (
		"Ask"  # the pilot is Ask-only; Flow's default is Auto (a native field, set before insert)
	)
	reason = run_refusal(agent, doc.get("model"))
	if reason is None:
		return
	flow_guard._refuse(
		flow_guard.FlowSessionRefused,
		flow_guard.FLOW_SESSION_AUDIT_ACTION,
		actor=doc.get("owner") or frappe.session.user or "Guest",
		details={"refusal": reason},
		result_code=reason,
	)
