"""Frappe Flow origin guards (I2 + I2b; docs/12 §2.7; R4 C1-C3, C10-C14; Council D2).

Frappe Flow (framework v16.60+, beta) runs its agents in a separate harness. Flow runs a tool in one of two ways, and
the guards cover both (Frappe v16.65.0, ``frappe/flow/daemon/callback.py``):

* **Callback (HTTP).** The harness POSTs to ``/api/method/frappe.flow.daemon.callback.callback`` with its
  ``X-Harness-Token`` (``_authenticate``), then ``tool_callback`` runs the tool as the session owner
  (``frappe.set_user(session.owner)``). A tool that is not a background tool runs inside that request. The generic
  ``call_api`` tool runs any whitelisted method in-process with ``frappe.call`` (``frappe/flow/tools/builtins.py``).
* **Background job.** A tool with ``background`` set (``run_report`` on prepared reports) is queued by ``_enqueue``
  as ``frappe.enqueue("frappe.flow.daemon.callback.run_background_tool", ...)``. The job runs in an RQ worker with no
  HTTP request, so the request path alone cannot identify it. :func:`mark_flow_background_job` marks it through the
  ``before_job`` hook, and :func:`refuse_flow_job` refuses the in-process ACC path while the mark is set.

Frappe Flow sets no marker of its own on ``frappe.local``. So ACC's marker is the request (callback) or the job
method (background job). A header, an outer URL check or a role match alone is not enough to identify every Flow
tool run; the boundary also refuses the operations Flow must never reach (approve, execute) on both paths.

**What the gate covers, and what it does not.** The callback gate sees **client tools only**: the tools Flow runs inside
Frappe through the callback (``FlowAgent.client_tools``, ``frappe/flow/doctype/flow_agent/flow_agent.py:207-253``). The
daemon-side tools (``web_fetch``, ``web_search``, ``subagent``, ``read``, ``grep``: ``SERVER_TOOL_SLUGS``,
``frappe/flow/tools/builtins.py:35-36``, and every Flow Tool of ``type = Server``) run in the Flow daemon and never call
back to Frappe, so **no request-time gate can see or refuse them**. They are controlled by configuration instead, and
the controls fail closed: :func:`validate_flow_agent` refuses to save an agent that ACC principals can use and that
enables one of them, :func:`admit_flow_session` refuses to start a session of such an agent for an ACC principal, and
:func:`assert_flow_controls` flags existing agents in that state.

This module does not import Flow, so it works on Frappe 16.56 with no Flow app installed. Tests simulate the markers
(``tests/test_flow_guard.py``).

* :func:`is_flow_origin` (C3 detection): the current request dispatches the Flow harness callback by any route, or the
  current job is a Flow background tool. :func:`refuse_flow_origin` is called by ``management.approve_action`` and
  ``execute_action``.
* :func:`refuse_flow_job` (C3, background): run from ``boundary._authorized_request`` for the in-process path.
* :func:`refuse_guest_flow_api` (C11): the guest Flow API (``frappe/flow/api/guest.py``) is refused at the boundary on
  every route that can dispatch it (:func:`dispatched_names`).
* :func:`gate` (C1, C13, C14): run from :func:`ai_call_center.boundary.enforce` on the callback. The callback is
  accepted on its one canonical route only, and only with the harness token. A **client** tool run by a principal with
  an ACC role may use only the Flow built-ins ``run_report`` and ``call_api`` (checked by type and origin, not by
  name) for the ACC reports, and nothing else; every other client tool is refused server-side (default deny). Tool runs
  of Flow Triggers are refused. An allowed report is refused with ``masking_unavailable`` until the Flow masking hook
  (:func:`flow_masking_hook`, PR #55) exists. A Flow Trigger session is refused for every owner when it starts
  (:func:`admit_flow_session`), before any model turn.
* **Pilot-only admission, default deny (owner directive 2026-12-10).** No unmasked customer data may reach an external AI
  provider, and that includes a Flow user without an ACC role (a System Manager, any Flow User). So **every** Flow Session
  of **every** owner is refused unless its agent is in :data:`FLOW_ALLOWED_AGENTS` and its owner holds
  one of :data:`FLOW_PILOT_ROLES` (:func:`admission_refusal`). :func:`admit_flow_session` (``before_insert``) applies it to a new
  session, before any daemon session or model turn; :func:`gate` applies it again to the callback of an existing session
  (``flow_session_not_admitted``), which covers the tool callbacks of sessions created before the guard, and
  :func:`refuse_flow_session_turn` applies it to a typed turn, an approval answer, a browser screen result or a compaction
  on an existing session (``run``, ``resume``, ``screen_result``, ``compact`` of ``frappe.flow.api.api``) before Flow
  dispatches it. The allowed set is the one pilot agent (PR #52); the pilot stays held until the masking hook exists, is
  off with its flag, and its model route is pinned to OpenRouter (:mod:`ai_call_center.flow_pilot`). **What is enforced is exactly this**: a new session, a tool callback, and those four API methods. An in-flight
  run, server-side code that calls ``FlowSession.chat`` directly, the daemon-side tools an old session started with, and a
  row written with raw SQL are NOT covered: ``flow_sessions_not_admitted`` must be empty (a cutover precondition), every
  pre-existing session ended before the pilot opens, and the embedding model empty with no knowledge sources. Other residuals (docs/12 §2.7): text the pilot types or attaches, a Server Script that calls the Flow API in-process, and a model switch inside a run that is already in flight. Knowledge ingestion has no session: :func:`refuse_flow_knowledge_source` and
  :func:`refuse_flow_embedding_model` default-deny new sources and embedding models; existing ones are cutover items.
* :func:`audit_report_read`: one names-only success row for a report served to a Flow tool run.
* :func:`validate_flow_agent`, :func:`admit_flow_session`, :func:`assert_flow_controls` (C11-C13): the configuration
  controls. :func:`assert_flow_controls` runs ``after_migrate``, flags and never changes. See its docstring.
"""

from __future__ import annotations

import importlib
import json
import re
from collections.abc import Callable, Iterable, Mapping
from hmac import compare_digest
from typing import Any

import frappe
from frappe.rate_limiter import rate_limit
from frappe.utils import get_datetime

from ai_call_center import (
    boundary,
    flow_mask,
    flow_names,
    flow_pilot_policy,
    flow_transport,
    flow_turn,
    nod_access,
    nod_mcp,
)

FLOW_CALLBACK_METHOD = "frappe.flow.daemon.callback.callback"  # frappe/flow/daemon/lifecycle.py:136-138
FLOW_CALLBACK_MODULE = "frappe.flow.daemon.callback"
FLOW_BACKGROUND_METHOD = (
	"frappe.flow.daemon.callback.run_background_tool"  # frappe/flow/daemon/callback.py (_enqueue)
)
FLOW_GUEST_MODULE = "frappe.flow.api.guest"
FLOW_GUEST_PREFIX = f"{FLOW_GUEST_MODULE}."  # frappe/flow/api/guest.py: start, send, entries, can_stream
FLOW_GUEST_METHODS = frozenset(
	{"start", "send", "entries", "can_stream"}
)  # frappe/flow/api/guest.py:38,49,60,67
FLOW_USER_ROLE = "Flow User"  # frappe/flow/permissions.py FLOW_USER_ROLE
FLOW_SECRET_KEY = "flow_server_secret"  # frappe/flow/daemon/callback.py:_authenticate
FLOW_HARNESS_HEADER = "X-Harness-Token"  # frappe/flow/daemon/callback.py:_authenticate
# The one route the harness uses (``callback_url``: lifecycle.py:136-138). The callback on any other route is refused.
_FLOW_CANONICAL_ROUTE = re.compile(r"/api/method/frappe\.flow\.daemon\.callback\.callback/?")
# Frappe's method routes (frappe/api/__init__.py:91-96 mounts the v1 rules at /api and /api/v1, the v2 rules at /api/v2).
# DOTALL, like werkzeug's ``path`` converter: a newline in a path never hides a method name.
_METHOD_ROUTE = re.compile(r"/api(/v1|/v2)?/method/(.*)", re.DOTALL)
_FUNCTION_PATH = re.compile(r"\w+(\.\w+)+")  # frappe/flow/tools/builtins.py is_function_path
FLOW_AUDIT_ACTION = "flow.tool_refused"
FLOW_JOB_AUDIT_ACTION = "flow.job_refused"
FLOW_GUEST_AUDIT_ACTION = "flow.guest_api_refused"
FLOW_CALLBACK_AUDIT_ACTION = "flow.callback_refused"
FLOW_SESSION_AUDIT_ACTION = "flow.session_refused"
FLOW_REPORT_AUDIT_ACTION = "flow.report_read"
FLOW_REPORT_READ_REASON = "flow_report_read"
# R11 / I10: a per-user budget for Flow tool callbacks by an ACC principal, in Frappe's native rate limiter. Counted ONCE
# per callback, at the entry of :func:`gate` (:func:`_within_flow_rate_limit`): every callback is a charge, a refused one
# and a ``confirm`` included. Site config ``ai_call_center_flow_rate_limit`` overrides the default. The default is
# deliberately low: a manager asks a handful of questions a minute, and a runaway agent should stop early.
DEFAULT_FLOW_RATE_LIMIT = 30  # tool callbacks per user per window
FLOW_RATE_LIMIT_SECONDS = 60
FLOW_RATE_LIMIT_ENDPOINT = "ai_call_center.flow"
UNKNOWN_NAME = "(unknown)"
MAX_TICKET_IDS = 50

# Every role ACC defines (seed/01_role.json, seed/07_ai_automation.json). A principal holding any of them is restricted.
ACC_ROLES = frozenset(
	{
		nod_access.SUPERVISOR_ROLE,
		nod_access.MANAGER_ROLE,
		"AI Receptionist",
		"AI Trusted Runtime",
		"AI Automation",
		"AI Test Inbox",
	}
)
# The methods a Flow ``call_api`` may reach (FLOW-PARITY T2): the ACC report runner, ``ticket_detail`` and ``request_action``.
# Flow keeps its OWN target table, separate from ``nod_mcp.TARGETS`` (so nothing here widens MCP), but each row IS Nod's row
# (same verb, roles, keyed and report flags), so the two cannot drift. Flow's ``call_api`` runs a covered ACC method inside the
# callback request, where the boundary has no authorized request for it (``boundary._authorized_request`` refuses it with
# ``route_not_authorized``) unless :func:`gate` minted a ``flow`` route authorization for exactly this call (T5, T6, T7).
# ``execute_action`` is a TARGET for MCP only, and ``approve_action`` is not a target at all: neither is in this table, so neither
# is reachable from Flow, with the execute policy on or off. ``ticket_context`` is a Flow-ONLY target (T2, SEC-40): its row is
# the supervisor read row of ``ticket_detail`` and it is NOT in ``nod_mcp.TARGETS``, so Nod MCP can neither list nor call it.
FLOW_TARGETS: dict[str, nod_mcp.Target] = {
	**{
		target: nod_mcp.TARGETS[target]
		for target in (nod_mcp.QUERY_REPORT, nod_mcp.TICKET_DETAIL, nod_mcp.REQUEST_ACTION)
	},
	flow_transport.TICKET_CONTEXT: nod_mcp.Target("GET", (nod_access.SUPERVISOR_ROLE,)),
}
FLOW_ACC_TARGETS = frozenset(FLOW_TARGETS)
FLOW_ACC_REPORT_TOOL = "run_report"
FLOW_CALL_TOOL = "call_api"
# The Flow built-ins an ACC principal may use, with the import path of the genuine tool (``_ensure_tool``:
# frappe/flow/lib/agent.py:173-210 writes each built-in as the Flow Tool ``frappe/<name>``, type Imported, system
# generated, import path ``<module>.<attribute>``).
FLOW_BUILTIN_IMPORTS = {
	FLOW_ACC_REPORT_TOOL: "frappe.flow.tools.builtins.run_report",
	FLOW_CALL_TOOL: "frappe.flow.tools.builtins.call_api",
}
# The largest ``limit`` a Flow ``run_report`` may ask for: the largest report the ACC team queue ever returns
# (``ai_team_queue.MAX_ROWS``; asserted equal by the tests). A larger value is clamped, never refused.
FLOW_REPORT_MAX_LIMIT = 500
# Flow's own tool names, the only tool names an audit row may carry (``BUILTIN_TOOLS``: frappe/flow/tools/builtins.py:1280-1305).
# Any other name is attacker- or administrator-chosen free text and is recorded as ``(unknown)``.
FLOW_BUILTIN_TOOL_NAMES = frozenset(
	{
		"find_doctypes",
		"describe",
		"find_apis",
		"describe_api",
		"read_records",
		"run_report",
		"read",
		"grep",
		"subagent",
		"web_fetch",
		"web_search",
		"search_docs",
		"search_knowledge",
		"search_attachments",
		"read_attachment",
		"update_memory",
		"load_skill",
		"create",
		"update",
		"delete",
		"run_action",
		"call_api",
		"execute",
		"read_screen",
		"request_secret",
	}
)
# The daemon-side Flow built-ins (``SERVER_TOOL_SLUGS``: frappe/flow/tools/builtins.py:35-36). They run in the Flow
# daemon and never call back, so no gate can see them. Flow Tool names are ``frappe/<slug>`` (``builtin_name``).
DAEMON_TOOL_SLUGS = frozenset({"read", "grep", "subagent", "web_fetch", "web_search"})
DAEMON_TOOL_NAMES = frozenset(f"frappe/{slug}" for slug in DAEMON_TOOL_SLUGS)
SERVER_TOOL_TYPE = "Server"  # Flow Tool ``type`` option (frappe/flow/doctype/flow_tool/flow_tool.json:49-58)
# A Flow Trigger run is a Flow Session with ``source = "Trigger"`` (``flow_session.json:52-58``, options ``Manual`` and
# ``Trigger``). ``triggers.fire`` (frappe/flow/triggers/triggers.py:70-117, a worker job) calls ``Agent.run(...,
# source="Trigger")`` (:110-112), and ``new_session`` (frappe/flow/lib/session.py:72-84) inserts the session with that
# ``source`` (:78) before it creates the daemon session.
FLOW_TRIGGER_SOURCE = "Trigger"
FLOW_TRIGGER_REFUSAL = "flow_trigger_refused"
# Masking contract (docs/12 §2.7; PR #55 provides the hook). Until the hook below is importable, every Flow report path
# for an ACC principal is refused with ``MASKING_UNAVAILABLE``.
FLOW_MASKING_MODULE = "ai_call_center.flow_mask"
FLOW_MASKING_FUNCTION = "mask_callback_body"
MASKING_UNAVAILABLE = "masking_unavailable"
# Pilot-only session admission, default deny (owner directive 2026-12-10: no unmasked customer data reaches an external
# AI provider; MASKING-AND-FLOW-EGRESS-PLAN part 2). A Flow Session is admitted only when its agent is in
# ``FLOW_ALLOWED_AGENTS`` AND its owner holds one of ``FLOW_PILOT_ROLES``. Both sets were EMPTY in PR #45 (no Flow session admitted
# for anyone, System Managers included); PR #52 adds the one pilot agent and its approved models, and nothing else in this
# module's admission changes. They are code constants on purpose: a site setting could be edited by the same
# administrators the control is meant to bind. Literal strings, equal to ``flow_pilot_policy`` (a root test pins that).
FLOW_PILOT_ROLES: tuple[str, ...] = nod_access.NOD_RECORD_ROLES  # the two Nod roles (FLOW-PARITY T11, C-1)
FLOW_ALLOWED_AGENTS: frozenset[str] = frozenset({"ACC Management Assistant"})
# The provider MODEL IDs (``Flow Model.model_id``: Flow stores ``custom_openai/<OpenRouter id>``) the owner approved, never
# the Flow Model's document name (its title: ``flow_model.json`` ``autoname: field:title``). Checked by
# :func:`_models_outside_approved_set`. The pilot's default and its one fallback (``flow_pilot_policy.APPROVED_MODEL_IDS``).
FLOW_APPROVED_MODELS: frozenset[str] = frozenset(
	{"custom_openai/anthropic/claude-haiku-5.5", "custom_openai/openai/gpt-oss-120b"}
)
# Knowledge ingestion sends source content to the embedding provider with no session (round 4, Sol 2): a Flow Knowledge
# Source of a ``source_type`` outside this set cannot be created or saved, and an embedding model whose model id is not in
# ``FLOW_APPROVED_MODELS`` cannot be configured. Empty: no knowledge source and no embedding model for anyone.
FLOW_ALLOWED_KNOWLEDGE_SOURCE_TYPES: frozenset[str] = frozenset()
# The Flow session-turn API (``frappe/flow/api/api.py``): the four methods that send content to the daemon, and so to the
# model provider, for a session that already exists: ``run`` (typed turn, attachments, memory), ``resume`` (approval answers),
# ``screen_result`` (what the browser panel shows) and ``compact`` (summary run).
FLOW_API_MODULE = "frappe.flow.api.api"
FLOW_API_PREFIX = f"{FLOW_API_MODULE}."
FLOW_TURN_METHODS: frozenset[str] = frozenset({"run", "resume", "screen_result", "compact"})
# Session-state mutations refused outright for a PILOT session (round 4): ``set_model`` (db_set of the model and a daemon
# config push) and ``rewind`` (the daemon transcript changes its effective model). The daemon route is held consistent
# with the database by refusing mutation, not by synchronising it (docs/12 §2.7).
FLOW_PILOT_FROZEN_METHODS: frozenset[str] = frozenset({"set_model", "rewind"})
# T20 (FLOW-PARITY-DESIGN §1.2b): the two no-text methods that are not frozen. On a PILOT session they pass the same admission
# checks as a turn, then the method table; on any other session they are left alone, as ``set_model`` and ``rewind`` are.
FLOW_PILOT_GUARDED_METHODS: frozenset[str] = frozenset({"abort", "cancel_pending"})
_ADMISSION_METHODS: frozenset[str] = FLOW_TURN_METHODS | FLOW_PILOT_FROZEN_METHODS | FLOW_PILOT_GUARDED_METHODS
FLOW_KNOWLEDGE_AUDIT_ACTION = "flow.knowledge_refused"
FLOW_KNOWLEDGE_SOURCE_REFUSAL = "flow_knowledge_source_refused"
FLOW_EMBEDDING_MODEL_REFUSAL = "flow_embedding_model_refused"
# ``frappe.get_roles("Administrator")`` returns every role, so the role check would admit it. The pilot is a named
# manager, never Administrator or Guest: both are refused whatever the roles say.
FLOW_NEVER_ADMITTED_OWNERS = frozenset({"Administrator", "Guest"})
# A tuple constant: the root suite parses this module under Python 3.12, which has no ``except A, B``.
_FINGERPRINT_ERRORS = (TypeError, ValueError, RecursionError)
FLOW_SESSION_NOT_ADMITTED = "flow_session_not_admitted"
FLOW_SHARED_SESSION_REFUSAL = (
	"flow_shared_session_refused"  # T12: a turn on the assistant's session by a non-owner
)
FLOW_AGENT_SCOPE_REFUSAL = "flow_agent_scope_refused"


class FlowOriginRefused(boundary.Forbidden):
	"""A call that originates from Flow (an agent, a Flow session or a Flow background job) reached a method that only
	a native Desk call may use."""

	code = "flow_origin_refused"


class FlowToolRefused(boundary.Forbidden):
	"""A Flow tool run by an ACC principal (or a Flow Trigger run) that is outside the fixed ACC tool set (C1, C14)."""

	code = "flow_tool_refused"


class FlowGuestApiRefused(boundary.Forbidden):
	"""A call to the guest Flow API (C11). Refused for every caller, signed in or not."""

	code = "flow_guest_api_refused"


class FlowRateLimited(boundary.RateLimited):
	"""An ACC principal's Flow tool runs exceeded the per-user budget (I10, R11). Refused before any other rule is read."""

	code = "flow_rate_limited"


class FlowCallbackRefused(boundary.Forbidden):
	"""The Flow callback reached by a route other than the canonical one, or without the harness token."""

	code = "flow_callback_refused"


class FlowSessionRefused(boundary.Forbidden):
	"""A Flow session that pilot-only admission refuses (:func:`admission_refusal`): an owner without the pilot role, an
	agent outside the allowed set, an agent that enables daemon-side tools or sub-agents, or a Flow Trigger session."""

	code = "flow_session_refused"


class FlowKnowledgeRefused(boundary.Forbidden):
	"""A Flow Knowledge Source, or an embedding model, that is not explicitly allowed (round 4): ingestion sends source
	content to the embedding provider with no session."""

	code = "flow_knowledge_refused"


class FlowResultShapeRefused(boundary.Forbidden):
	"""A successful Flow tool result that the T17 shape check withheld: the callback answers the code-only error body, and
	the audit row is a refusal, never the X-08 success row of a read (S-2)."""

	code = flow_transport.ERROR_RESULT_SHAPE


# --- detection (C3, C11) --------------------------------------------------------------------------------


def _request_path(request: Any) -> str:
	"""The request path as a string (empty when there is none or it is not text)."""
	path = getattr(request, "path", "")
	return path if isinstance(path, str) else ""


def _with_overrides(names: set[str]) -> frozenset[str]:
	"""``names`` plus each name's ``override_whitelisted_methods`` replacement (an unresolvable override adds nothing)."""
	names.discard("")
	for name in tuple(names):
		try:
			names.add(str(frappe.override_whitelisted_method(name)))
		except Exception:
			continue  # an override that cannot be resolved dispatches nothing
	return frozenset(names)


def _winning_cmd_names() -> frozenset[str]:
	"""The ``cmd`` the request dispatches (and its override), or empty when no truthy ``cmd`` wins. Frappe v16.65.0
	(``frappe/app.py:121-135``) runs a truthy ``cmd`` on ANY path before the API router, so the path and an MCP target are
	then never dispatched (Sol #45 post-merge, medium)."""
	form = getattr(frappe.local, "form_dict", None)
	cmd = form.get("cmd") if isinstance(form, dict) else None
	if isinstance(cmd, str) and cmd:
		return _with_overrides({cmd})
	return frozenset()


def dispatched_names() -> frozenset[str]:
	"""Every method name the current HTTP request can dispatch, as written and after Frappe's own override.

	Mirrors Frappe v16.65.0 routing, so no route reaches a method without being seen here:

	* ``cmd``: ``frappe/app.py:121-131`` dispatches a truthy ``cmd`` form or query value on ANY path, before the API router.
	* ``/api/method/<path:method>`` and ``/api/v1/method/...`` (v1, ``frappe/api/v1.py:35-39,147``): the first path
	  segment is the method, and further segments are ignored (``/api/method/<m>/anything`` dispatches ``<m>``).
	* ``/api/v2/method/<method>`` (v2, ``frappe/api/v2.py:31-54,310``): the method, or ``<doctype>/<method>`` (a doctype
	  controller module, never a Flow function; its first segment is still returned, so the check stays conservative).
	* ``/api/v2/mcp`` ``call_method`` (``frappe/mcp/tools/methods.py:call_method`` calls ``v2.handle_rpc_call``): the
	  method the tool call names.

	Both the requested name and its ``override_whitelisted_methods`` replacement are returned. Empty with no request."""
	request = getattr(frappe.local, "request", None)
	if request is None:
		return frozenset()
	names: set[str] = set()
	form = getattr(frappe.local, "form_dict", None)
	if isinstance(form, dict):
		cmd = form.get("cmd")
		if isinstance(cmd, str) and cmd:
			names.add(cmd)
	path = _request_path(request)
	if path in (boundary.MCP_PATH, f"{boundary.MCP_PATH}/"):
		target = boundary._mcp_target(form)
		if target:
			names.add(target)
	elif match := _METHOD_ROUTE.fullmatch(path):
		raw = match.group(2)
		if match.group(1) == "/v2":
			parts = [part for part in raw.split("/") if part]
			if parts:
				names.add(parts[0])
		else:
			names.add(raw.split("/")[0])
	return _with_overrides(names)


def _flow_function(name: str) -> str | None:
	"""``"callback"`` or ``"guest"`` when ``name`` resolves to the Flow harness callback or a guest Flow API method, else
	None. By name, and for any other Flow-namespaced name by the function it actually resolves to, so a re-export of
	either function under another module path is still recognised."""
	if name == FLOW_CALLBACK_METHOD:
		return "callback"
	if name.startswith(FLOW_GUEST_PREFIX):
		return "guest"
	if not name.startswith("frappe.flow."):
		return None
	try:
		fn = frappe.get_attr(name)
	except Exception:
		return None
	module, function = getattr(fn, "__module__", ""), getattr(fn, "__name__", "")
	if module == FLOW_GUEST_MODULE:
		return "guest"
	if module == FLOW_CALLBACK_MODULE and function == "callback":
		return "callback"
	return None


def _flow_callback_request() -> bool:
	"""The current HTTP request dispatches the Flow harness tool callback, by any route (path, version alias, ``cmd``,
	trailing segments or MCP ``call_method``)."""
	return any(_flow_function(name) == "callback" for name in dispatched_names())


def _turn_method_of(name: str) -> str | None:
	"""The Flow session-turn method (:data:`FLOW_TURN_METHODS`) that ``name`` dispatches, else None. By name, and for any
	other Flow-namespaced name by the function it resolves to (a re-export of the same function)."""
	watched = FLOW_TURN_METHODS | FLOW_PILOT_FROZEN_METHODS
	if name.startswith(FLOW_API_PREFIX):
		suffix = name[len(FLOW_API_PREFIX) :]
		return suffix if suffix in watched else None
	if not name.startswith("frappe.flow."):
		return None
	try:
		fn = frappe.get_attr(name)
	except Exception:
		return None
	function = getattr(fn, "__name__", "")
	if getattr(fn, "__module__", "") == FLOW_API_MODULE and function in watched:
		return str(function)
	return None


def _flow_turn_method() -> str | None:
	"""The Flow session-turn method the current request dispatches (any route: path, version alias, ``cmd`` or MCP
	``call_method``), as one of the fixed labels in :data:`FLOW_TURN_METHODS`, else None.

	When a truthy ``cmd`` wins it is classified alone, before the path or an MCP target: those are never dispatched, so an
	ignored Flow target must not make an unrelated command's arguments (a legacy top-level ``session``) look like a turn.
	The callback and guest checks keep the wider :func:`dispatched_names` (conservative)."""
	winning = _winning_cmd_names()
	for name in sorted(winning or dispatched_names()):
		method = _turn_method_of(name)
		if method is not None:
			return method
	return None


def _turn_arguments(form: Any) -> Any:
	"""The arguments the dispatched method receives: ``form_dict``, or for MCP ``call_method`` the call's own ``args``
	(Frappe swaps them into ``form_dict`` for the call: ``frappe/mcp/tools/methods.py:call_method``).

	A truthy ``cmd`` wins on every path (``frappe/app.py:121-135`` dispatches it before the API router, so even a request
	to ``/api/v2/mcp`` never reaches the MCP handler): the method then receives the top-level ``form_dict``, whatever MCP
	call the body also carries (R4-1)."""
	if isinstance(form, dict) and isinstance(form.get("cmd"), str) and form["cmd"]:
		return form
	path = _request_path(getattr(frappe.local, "request", None))
	if path in (boundary.MCP_PATH, f"{boundary.MCP_PATH}/"):
		call = boundary.mcp_call(form)
		if call is not None and call.tool == boundary.MCP_CALL_TOOL:
			return call.args
	return form


def _flow_api_method() -> str | None:
	"""T20: the Flow API method (``frappe/flow/api/api.py``) the current request dispatches, by any route (path, version
	alias, ``cmd`` or MCP ``call_method``), as its function name; None when the request dispatches no function of that
	module, :data:`flow_turn.AMBIGUOUS` when it dispatches two different ones. A winning ``cmd`` is classified alone, as in
	:func:`_flow_turn_method`. By name, and for any other Flow-namespaced name by the function it resolves to."""
	found: set[str] = set()
	for name in _winning_cmd_names() or dispatched_names():
		if name.startswith(FLOW_API_PREFIX):
			found.add(name[len(FLOW_API_PREFIX) :])
		elif name.startswith("frappe.flow."):
			try:
				fn = frappe.get_attr(name)
			except Exception:
				continue
			if getattr(fn, "__module__", "") == FLOW_API_MODULE:
				found.add(str(getattr(fn, "__name__", "")))
	if not found:
		return None
	return next(iter(found)) if len(found) == 1 else flow_turn.AMBIGUOUS


def _pinned_model_name() -> str:
	"""The one Flow Model a pilot session may use (``flow_pilot.MODEL_TITLE``): ``set_model`` and ``create_session`` refuse any
	other (T20). Imported late, as ``flow_pilot`` imports this module."""
	from ai_call_center import flow_pilot

	return str(flow_pilot.MODEL_TITLE)


def _turn_row_refusal(method: str, form: Any, caller: str, *, verified: bool) -> str | None:
	"""T20, then T18, then T19, for ``method`` on a pilot session: the row rule of :mod:`ai_call_center.flow_turn` (readable
	declared fields, no-text methods, ``screen_result``, feedback comment, model), then contact data in the typed text, then the
	caller's own customer and contact names. The first refusal wins. None when the turn may go on to Flow."""
	verdict = flow_turn.turn_verdict(
		method, form if isinstance(form, dict) else {}, pinned_model=_pinned_model_name(), verified=verified
	)
	if verdict.reason is not None:
		return verdict.reason
	if not verdict.texts:
		return None
	return flow_turn.contact_refusal(verdict.texts) or flow_names.name_refusal(verdict.texts, caller)


def _flow_run_session(run_name: str) -> str | None:
	"""The session a Flow Run belongs to, or None when Flow or the run is absent (Flow refuses those itself)."""
	if not frappe.db.exists("DocType", "Flow Run"):
		return None
	value = frappe.db.get_value("Flow Run", run_name.strip(), "session")
	return value if isinstance(value, str) and value else None


def _run_pilot_scope(session_id: Any, agent: Any = None) -> bool | None:
	"""Whether the session ``session_id`` is a pilot-agent session: True or False, or None when it is not a known session.
	``agent`` names an agent instead (``create_session``); it is compared without case or padding, as the database does."""
	if isinstance(agent, str):
		wanted = agent.strip().casefold()
		return any(wanted == pilot.casefold() for pilot in flow_pilot_policy.PILOT_AGENTS)
	if not isinstance(session_id, str) or not session_id.strip():
		return None
	session = _session(session_id.strip())
	return None if session is None else _is_pilot_agent(session[2])


def _unwatched_scope(row: flow_turn.Row | None, form: Any) -> bool | None:
	"""T20: whether a method outside the admission set addresses a pilot session (or, for ``create_session``, a pilot
	agent): True, False, or None when it cannot be told. Read only from fields the method itself resolves."""
	if not isinstance(form, dict):
		return None
	if row is not None and row.scope == flow_turn.SCOPE_NONE:
		return False
	if row is not None and row.scope == flow_turn.SCOPE_AGENT:
		agent = form.get("agent")
		return _run_pilot_scope(None, agent) if isinstance(agent, str) and agent.strip() else False
	if row is not None and row.scope == flow_turn.SCOPE_RUN:
		run_name = form.get("run_name")
		if not isinstance(run_name, str) or not run_name.strip():
			return None
		return _run_pilot_scope(_flow_run_session(run_name))
	known = _run_pilot_scope(form.get("session"))
	if known is not None or row is not None:
		return known
	agent = form.get("agent")  # an unlisted method: any hint of a pilot session or agent counts
	if isinstance(agent, str) and agent.strip() and _run_pilot_scope(None, agent):
		return True
	run_name = form.get("run_name")
	if isinstance(run_name, str) and run_name.strip():
		return _run_pilot_scope(_flow_run_session(run_name))
	return None


def _refuse_unwatched_method(method: str, form: Any, caller: str) -> None:
	"""T20 for a Flow API method outside the admission set (:data:`FLOW_TURN_METHODS`, the frozen and the guarded two): read
	endpoints, ``create_session``, ``submit_feedback``, ``attach_file``, ... A listed method that has no rule to check is
	admitted without any lookup. An unlisted or ambiguous one is refused ``flow_turn_unreadable`` unless it addresses a known
	non-pilot session; a listed one is checked only on a pilot session or pilot agent."""
	row = flow_turn.TABLE.get(method)
	if row is not None and not row.checked:
		return
	pilot = _unwatched_scope(row, form)
	if row is None:
		if pilot is False:
			return  # a known session of another agent: left to Flow, as before
		reason: str | None = flow_turn.UNREADABLE
	else:
		if pilot is not True:
			return  # not a pilot session or pilot agent (or unknown: Flow refuses it itself)
		reason = _turn_row_refusal(method, form, caller, verified=True)
	if reason is None:
		return
	_refuse_turn(reason, method, caller)


def refuse_flow_session_turn() -> None:
	"""Round 4 (PR #45 review R3, Sol 1 / Opus R3-1): refuse a typed turn, an approval answer, a browser screen result or a
	compaction on a Flow Session that would not pass admission today, before Flow dispatches it.

	``admit_flow_session`` runs when a session is inserted, and the callback backstop in :func:`gate` stops only tool
	callbacks. A session that already exists is otherwise served by ``frappe.flow.api.api.run`` (text, attachments, memory
	block), ``resume``, ``screen_result`` (what the open Desk form shows: the browser posts it straight to the daemon, no
	callback) and ``compact``, which check only Flow's own agent and model access. This is the request-level hook (the
	same ``auth_hooks`` entry, ``boundary.enforce``, as the callback gate): when the request dispatches one of those four
	methods, the session it names is refused unless its owner AND the caller both pass :func:`admission_refusal` for its
	agent, and a Trigger session is always refused. Audited as ``flow.session_refused`` (reason, method label and violation count only).

	T20 (FLOW-PARITY-DESIGN Revision 3.5, :mod:`ai_call_center.flow_turn`): on a session of the pilot agent every Flow API
	method (``frappe/flow/api/api.py``) is also checked against one closed per-method table, after the checks above: the
	declared input fields must be readable, ``screen_result``, a non-empty feedback comment and a model other than the pinned
	one are refused, an unlisted or ambiguous method is ``flow_turn_unreadable``, and the typed text (the ``run`` message, every
	string leaf of the ``resume`` answers) goes through T18 (contact data and attachments) and T19 (the caller's own customer
	and contact names). Methods outside the admission set (reads, ``create_session``, ``submit_feedback``, ...) are looked up
	only when their row has a rule to check. Each refusal is the same names-only audit row, before Flow dispatches anything.

	Not covered (docs/12 §2.7): server-side Python that calls ``FlowSession.chat`` directly (in Flow v16.65 the guest
	API, which is refused at the boundary; ``new_session`` and the code-defined ``Agent.run`` helper, which insert a new
	session first; and the server-side ``FlowAgent.run(session=...)`` continuation helper, ``flow_agent.py:408-433``,
	which can call ``chat`` on an existing session), and a session that is already running a turn (an in-flight run
	continues; its tool callbacks and next turn are refused only while it fails admission)."""
	method = _flow_turn_method()
	caller = frappe.session.user
	if not caller or caller == "Guest":
		return  # Frappe itself refuses a Guest call to a method that is not allow_guest
	table_method = _flow_api_method()  # T20: every Flow API method, not only the watched ones
	ambiguous = table_method == flow_turn.AMBIGUOUS
	if method is None:
		method = table_method
	if method is None:
		return
	form = _turn_arguments(getattr(frappe.local, "form_dict", None))
	if method not in _ADMISSION_METHODS:
		_refuse_unwatched_method(method, form, caller)
		return
	session_id = form.get("session") if isinstance(form, dict) else None
	if not isinstance(session_id, str) or not session_id.strip():
		return  # Flow refuses a missing or non-text session itself, before any daemon call
	session = _session(session_id.strip())
	if session is None:
		if method == "compact":  # T20: a compaction on a session the guard cannot classify is never admitted
			_refuse_turn(flow_turn.UNREADABLE, method, caller)
		return  # an unknown session: Flow refuses it itself
	owner, source, agent = session
	frozen = method in FLOW_PILOT_FROZEN_METHODS
	if (frozen or method in FLOW_PILOT_GUARDED_METHODS) and not _is_pilot_agent(agent):
		return  # set_model / rewind / abort / cancel_pending: pilot sessions only; other agents are left alone as before
	reason: str | None = FLOW_TRIGGER_REFUSAL if source == FLOW_TRIGGER_SOURCE else None
	count = 0
	if reason is None and frozen:
		reason = flow_pilot_policy.SESSION_FROZEN
	if reason is None:
		# The owner (whose memory, tools and context the turn carries) and the caller (whose text and screen it carries)
		# must each be admitted: a shared session cannot be used to type into a pilot session from a non-pilot account.
		refusal = admission_refusal(owner, agent)
		if refusal is None and caller != owner:
			refusal = admission_refusal(caller, agent)
		if refusal is not None:
			reason, count = refusal
		elif shared_session_refusal(owner, caller, agent):
			reason = FLOW_SHARED_SESSION_REFUSAL  # T12 (parity part A): one localized statement; the turn table is part B's
	if reason is None:
		reason = _pilot_turn_refusal(
			session_id.strip(), agent
		)  # Council D2 pilot: on, unheld, model route pinned and unchanged since the session started
	if reason is None and _is_pilot_agent(agent):
		# T20, T18, T19 (Revision 3.5): the session is a verified pilot session here, so the method table applies. A request
		# that dispatches two different Flow methods cannot be classified and is refused.
		reason = (
			flow_turn.UNREADABLE if ambiguous else _turn_row_refusal(method, form, caller, verified=True)
		)
	if reason is None:
		return
	_refuse_turn(reason, method, caller, count)


def _refuse_turn(reason: str, method: str, caller: str, count: int = 0) -> None:
	"""Audit (reason, method label and violation count only; never an argument) and refuse a session turn."""
	details: dict[str, Any] = {"refusal": reason, "method": flow_turn.label(method)}
	if count:
		details["count"] = count
	_refuse(FlowSessionRefused, FLOW_SESSION_AUDIT_ACTION, actor=caller, details=details, result_code=reason)


def shared_session_refusal(owner: Any, caller: Any, agent: Any) -> bool:
	"""T12: whether a turn on a session of a pilot agent comes from someone other than the session owner. A shared session of
	the assistant is refused outright (SEC-34): the callback cannot see the caller (it runs as the owner), so the rule sits at
	the turn, and it is stricter than "non-report targets only" because the tool the model will pick is unknown at turn time."""
	return _is_pilot_agent(agent) and caller != owner


def _canonical_callback_route() -> bool:
	"""The callback reached the one route the harness uses: ``/api/method/frappe.flow.daemon.callback.callback``, no
	``cmd`` and no MCP. ``X-Harness-Token`` is checked separately (:func:`_harness_token_valid`)."""
	path = _request_path(getattr(frappe.local, "request", None))
	form = getattr(frappe.local, "form_dict", None)
	has_cmd = isinstance(form, dict) and bool(form.get("cmd"))
	return bool(_FLOW_CANONICAL_ROUTE.fullmatch(path)) and not has_cmd


def _harness_token_valid() -> bool:
	"""Whether the request carries the Flow harness secret: the check Flow makes in ``_authenticate``
	(``frappe/flow/daemon/callback.py:101-105``), made here first so ACC never reads or attributes anything for a request
	that has not proven it is the harness."""
	secret = frappe.conf.get(FLOW_SECRET_KEY) or ""
	headers = getattr(getattr(frappe.local, "request", None), "headers", None)
	given = headers.get(FLOW_HARNESS_HEADER, "") if headers is not None else ""
	if not isinstance(secret, str) or not secret or not isinstance(given, str):
		return False
	return compare_digest(given.encode(), secret.encode())


def flow_job_origin() -> bool:
	"""The current background job is a Flow background tool run (marked by :func:`mark_flow_background_job`)."""
	job = getattr(frappe.local, "job", None)
	return bool(job) and bool(job.get("flow_origin"))


def is_flow_origin() -> bool:
	"""Whether the current call is a Flow tool run: the harness callback request (by any route), or a Flow background
	tool job.

	Both are needed. Flow runs ``run_report`` on prepared reports in an RQ job
	(``frappe.flow.daemon.callback.run_background_tool``, enqueued from the callback), and that job has no request.
	A native Desk, MCP or REST request, or any other job, is not a Flow origin.
	"""
	return _flow_callback_request() or flow_job_origin()


def refuse_flow_origin() -> None:
	"""C3: refuse the calling method when the call originates from Flow. Called first by approve and execute."""
	if is_flow_origin():
		raise FlowOriginRefused("flow_origin_refused")


def mark_flow_background_job(method: str | None = None, **_ignored: Any) -> None:
	"""``before_job`` hook (hooks.py): mark a Flow background tool job, before its method runs.

	Frappe calls every ``before_job`` hook with the job's method name, after it set ``frappe.local.job`` for this job
	(``frappe/utils/background_jobs.py`` ``_execute_job``). The mark lives on that job record, so it ends with the job
	and does not leak into a later job or into the caller of a synchronous job. Any other job is left unmarked.
	"""
	if method != FLOW_BACKGROUND_METHOD:
		return
	job = getattr(frappe.local, "job", None)
	if job is None:
		frappe.local.job = frappe._dict(method=method, flow_origin=True)
		return
	job["flow_origin"] = True


def refuse_flow_job(method_name: str) -> None:
	"""C3 (background): the in-process ACC path refuses a Flow background job. Called by ``boundary._authorized_request``
	when there is no HTTP request. Audited in its own transaction, names only, before any read."""
	if not flow_job_origin():
		return
	_refuse(
		FlowOriginRefused,
		FLOW_JOB_AUDIT_ACTION,
		actor=frappe.session.user or "Guest",
		details={"method": _short(method_name), "job": FLOW_BACKGROUND_METHOD},
		result_code=FlowOriginRefused.code,
	)


# --- guest Flow API (C11) ----------------------------------------------------------------------------


def _guest_api_method() -> str | None:
	"""The guest Flow API method this request dispatches, as a stable label: its name when it is one of the four
	published methods, ``(unknown)`` for any other guest-module function, None when the request is not that API."""
	label: str | None = None
	for name in sorted(dispatched_names()):
		if _flow_function(name) != "guest":
			continue
		suffix = name[len(FLOW_GUEST_PREFIX) :] if name.startswith(FLOW_GUEST_PREFIX) else ""
		if suffix in FLOW_GUEST_METHODS:
			return suffix
		label = UNKNOWN_NAME
	return label


def refuse_guest_flow_api() -> None:
	"""C11: refuse every call to ``frappe.flow.api.guest`` (start, send, entries, can_stream), for every caller, on every
	route that dispatches it (:func:`dispatched_names`: the v1, v2 and legacy ``cmd`` forms and ``call_method``).

	Flow's guest chat runs tools as Guest without asking for approval, so it is closed at the boundary, not by
	configuration. The ``public`` flag on a Flow Agent is then inert for these calls (see :func:`assert_flow_controls`).
	The audit row carries the method name only when it is one of the four published ones (never free text from the path).
	"""
	if not boundary._has_request():
		return
	method = _guest_api_method()
	if method is None:
		return
	_refuse(
		FlowGuestApiRefused,
		FLOW_GUEST_AUDIT_ACTION,
		actor=frappe.session.user or "Guest",
		details={"method": method},
		result_code=FlowGuestApiRefused.code,
	)


# --- allowlist (C1, C14) ------------------------------------------------------------------------------


def refusal_for(roles: Iterable[str], tool: Any, args: Any) -> str | None:
	"""The refusal reason for one Flow **client** tool run as a user with ``roles``, or None when it may run.

	Pure (no database, no request): :func:`gate` supplies the owner's roles and the tool call. Only principals with an
	ACC role are restricted here (a non-ACC owner is refused earlier: :func:`gate` calls :func:`admission_refusal` for every
	session, so a session of an owner without the pilot role never reaches this function).
	Only client tools reach the callback at all; the daemon-side tools (``web_fetch``, ``web_search``, ``subagent``,
	``read``, ``grep``, Server-type tools) never call back, so this function never sees them (module docstring).

	For an ACC principal, the only tools that may run are the two Flow built-ins ``run_report`` (an ACC report, with an
	optional integer ``limit``) and ``call_api`` to the ACC report runner :data:`FLOW_ACC_TARGETS`. Every other tool
	name, including ``ticket_detail`` and ``request_action`` through ``call_api``, ``run_action``, ``execute``,
	generic reads, create, update, delete, dispatch, scripts, attachments, knowledge search, secrets, memory and
	external tools, is refused: default deny. That ``tool`` is the genuine built-in of that name, and that the report
	runner is the function Frappe would execute, is checked by :func:`execution_refusal`.
	"""
	if not set(roles) & ACC_ROLES:
		return None
	if not isinstance(tool, str):
		return "flow_tool_not_allowed"
	if tool == FLOW_ACC_REPORT_TOOL:
		if not isinstance(args, dict):
			return "flow_arguments_invalid"
		if set(args) - (nod_mcp.REPORT_ARGUMENTS | {"limit"}):
			return "report_argument_not_allowed"  # fail closed on any extra key, as on the call_api path
		if "limit" in args:
			limit = args["limit"]
			if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
				return "report_limit_invalid"
		filters = args.get("filters")
		refusal = nod_mcp.report_refusal(
			{"report_name": args.get("report_name"), "filters": {} if filters is None else filters}
		)
		return refusal["reason"] if refusal else None
	if tool != FLOW_CALL_TOOL:
		return "flow_tool_not_allowed"  # default-deny: every other built-in and external tool
	if not isinstance(args, dict):
		return "flow_arguments_invalid"
	if set(args) - {"method", "args"}:
		return "flow_arguments_invalid"  # T3: the outer shape is exactly {method, args}; an outer idempotency_key is refused
	method = args.get("method")
	if not isinstance(method, str) or not _FUNCTION_PATH.fullmatch(method) or method not in FLOW_ACC_TARGETS:
		return "flow_target_not_allowed"  # approve, execute, a record method, or any other method
	inner = args.get("args")
	if inner is None:
		inner = {}  # no arguments at all; anything present but not an object is refused below
	if not isinstance(inner, dict):
		return "flow_arguments_invalid"
	if FLOW_TARGETS[method].report:
		refusal = nod_mcp.report_refusal(inner)  # the same report and filter rules as the MCP gate
		return refusal["reason"] if refusal else None
	fields = _target_fields(method)
	if fields is None:
		return "flow_target_replaced"  # the target does not resolve to its registered ACC method
	allowed = set(fields) | ({flow_transport.IDEMPOTENCY_KEY} if FLOW_TARGETS[method].keyed else set())
	if set(inner) - allowed:
		return "flow_arguments_invalid"  # default deny: an unknown key, or a key on an unkeyed read
	return None


def _target_fields(target: str) -> frozenset[str] | None:
	"""The declared argument names of a non-report Flow target (its ``boundary.REGISTRY`` spec, T3), or None when the name does
	not resolve to the registered method of that name. No database and no request."""
	try:
		spec = boundary.REGISTRY.get(frappe.get_attr(target))
	except Exception:
		return None
	return frozenset(spec.fields) if spec is not None and spec.name == target else None


def _call_name(flow_tool_name: str) -> str:
	"""What the model (and the callback's ``tool`` argument) calls a Flow Tool: ``tool_call_name``
	(``frappe/flow/tools/builtins.py:49``): ``frappe/read`` is ``read``, ``crm/read_records`` is ``crm__read_records``."""
	return flow_tool_name.removeprefix("frappe/").replace("/", "__")


def tool_identity_refusal(tool_rows: Iterable[Mapping[str, Any]], tool: str) -> str | None:
	"""Pure: ``flow_tool_identity_refused`` unless every enabled Flow Tool of the agent that answers to the call name
	``tool`` is Flow's own built-in of that name, and there is one.

	Flow resolves a callback by the call name alone (``frappe/flow/daemon/callback.py:115``), so a Script or Imported
	Flow Tool, or a Server tool, that answers to ``run_report`` or ``call_api`` would pass a name check and run other
	code. The genuine built-in is identified by its origin: the Flow Tool ``frappe/<name>``, type ``Imported``, system
	generated, with the built-in's import path. ``tool_rows`` are the agent's Flow Tools (``name``, ``type``,
	``import_path``, ``is_system_generated``)."""
	expected_path = FLOW_BUILTIN_IMPORTS.get(tool)
	if expected_path is None:
		return "flow_tool_identity_refused"
	matches = [row for row in tool_rows if _call_name(str(row.get("name") or "")) == tool]
	if not matches:
		return "flow_tool_identity_refused"
	for row in matches:
		genuine = (
			row.get("name") == f"frappe/{tool}"
			and row.get("type") == "Imported"
			and row.get("import_path") == expected_path
			and bool(row.get("is_system_generated"))
		)
		if not genuine:
			return "flow_tool_identity_refused"
	return None


def resolved_target_refusal(target: str) -> str | None:
	"""``flow_target_replaced`` unless ``target`` resolves, as Frappe would dispatch it, to the function ACC expects.

	The same collision checks the Nod MCP gate makes (``nod_mcp._authorize_call``): an ``override_whitelisted_methods``
	replacement, an API Server Script of the same name (Flow's ``_call_api`` checks both before it dispatches:
	``frappe/flow/tools/builtins.py:1079-1093``), or a name that resolves to a different function. The report runner
	:data:`nod_mcp.QUERY_REPORT` must be ``frappe.desk.query_report.run``; any other :data:`FLOW_TARGETS` member must be a
	``boundary.REGISTRY`` key whose ``spec.name`` equals the target (T4), so a function with another body under that
	name, or a non-ACC function, is refused."""
	try:
		if str(frappe.override_whitelisted_method(target)) != target:
			return "flow_target_replaced"
		if target in nod_mcp.server_script_names():
			return "flow_target_replaced"
		fn = frappe.get_attr(target)
		if target == nod_mcp.QUERY_REPORT:
			from frappe.desk import query_report

			return None if fn is query_report.run else "flow_target_replaced"
		if target in FLOW_TARGETS:
			spec = boundary.REGISTRY.get(fn)
			return None if spec is not None and spec.name == target else "flow_target_replaced"
	except Exception:
		return "flow_target_replaced"  # fail closed: a target that cannot be resolved is not the expected one
	return "flow_target_replaced"


def _agent_tool_rows(agent: str) -> list[dict[str, Any]]:
	"""The enabled Flow Tools of one Flow Agent (``Flow Agent Tool.tool``: frappe/flow/doctype/flow_agent_tool/
	flow_agent_tool.json:12), with the fields that identify a tool: name, type, import path, system-generated flag."""
	names = frappe.get_all("Flow Agent Tool", filters={"parent": agent, "parentfield": "tools"}, pluck="tool")
	if not names:
		return []
	return list(
		frappe.get_all(
			"Flow Tool",
			filters={"name": ["in", names], "enabled": 1},
			fields=["name", "type", "import_path", "is_system_generated"],
		)
	)


def validated_target(tool: Any, args: Any) -> str:
	"""The ACC target a tool call :func:`refusal_for` allowed reaches: the ``call_api`` method, else the report runner
	(``run_report``). Read from the same parsed arguments ``refusal_for`` validated, never from a second read of
	``form_dict`` (T4b)."""
	if tool == FLOW_CALL_TOOL and isinstance(args, dict) and isinstance(args.get("method"), str):
		return str(args["method"])
	return nod_mcp.QUERY_REPORT


def execution_refusal(agent: Any, tool: str, target: str = nod_mcp.QUERY_REPORT) -> str | None:
	"""The database-backed checks for a tool :func:`refusal_for` allowed: it is the genuine Flow built-in of its name
	(:func:`tool_identity_refusal`), and the target it reaches is the function Frappe would execute
	(:func:`resolved_target_refusal`). ``target`` is the validated target (:func:`validated_target`); a report tool reaches
	the ACC report runner."""
	if not isinstance(agent, str) or not agent:
		return "flow_tool_identity_refused"
	refusal = tool_identity_refusal(_agent_tool_rows(agent), tool)
	if refusal is not None:
		return refusal
	return resolved_target_refusal(target)


def _session(session_id: Any) -> tuple[str, str | None, str | None] | None:
	"""The owner, source and agent of a Flow Session, or None when Flow is not installed or the session is unknown (Flow
	refuses those itself). ``session_id`` is already known to be a non-empty string."""
	if not isinstance(session_id, str) or not frappe.db.exists("DocType", "Flow Session"):
		return None
	row = frappe.db.get_value("Flow Session", session_id, ["owner", "source", "agent"], as_dict=True)
	if not row or not row.owner:
		return None
	return row.owner, row.source, row.agent


def _session_policy(session_id: Any) -> tuple[str | None, str | None]:
	"""The approval mode and the model of a Flow Session, or (None, None) when Flow or the session is absent."""
	if not isinstance(session_id, str) or not frappe.db.exists("DocType", "Flow Session"):
		return None, None
	row = frappe.db.get_value("Flow Session", session_id, ["approval_mode", "model"], as_dict=True)
	return (row.approval_mode, row.model) if row else (None, None)


def _session_created(session_id: Any) -> Any:
	"""The creation time of a Flow Session (the moment its model route was pinned), or None when unknown."""
	if not isinstance(session_id, str) or not frappe.db.exists("DocType", "Flow Session"):
		return None
	value = frappe.db.get_value("Flow Session", session_id, "creation")
	return get_datetime(value) if value else None


def _is_pilot_agent(agent: Any) -> bool:
	return isinstance(agent, str) and agent in flow_pilot_policy.PILOT_AGENTS


def _pilot_refusal(session_id: Any, agent: Any, tool: Any, args: Any) -> str | None:
	"""Council D2 pilot (``flow_pilot``, ``flow_pilot_policy``), on top of the ACC allowlist: for a session of the pilot
	agent only (None for any other agent, with no lookup): the pilot is on, its key and the masking hook exist and the
	model route is the pinned OpenRouter one (:func:`ai_call_center.flow_pilot.run_refusal`), and then C14: Ask only, fixed
	targets, the pilot's report set (:func:`flow_pilot_policy.refusal`)."""
	if not _is_pilot_agent(agent):
		return None
	from ai_call_center import flow_pilot

	mode, model = _session_policy(session_id)
	return (
		flow_pilot.run_refusal(str(agent), model, _session_created(session_id))
		or flow_pilot_policy.refusal(str(agent), mode, tool, args)
		or flow_pilot.prepared_report_refusal(tool, args)
	)


def _pilot_turn_refusal(session_id: str, agent: Any) -> str | None:
	"""The same state and model-route checks for a typed turn, an approval answer, a screen result or a compaction on a
	session of the pilot agent (:func:`refuse_flow_session_turn`). None for any other agent."""
	if not _is_pilot_agent(agent):
		return None
	from ai_call_center import flow_pilot

	return flow_pilot.run_refusal(str(agent), _session_policy(session_id)[1], _session_created(session_id))


def _clamp_report_limit(tool: str, args: Any) -> None:
	"""Clamp a ``run_report`` ``limit`` to :data:`FLOW_REPORT_MAX_LIMIT`, in the request's own arguments, before Flow
	dispatches them (the callback runs with this same ``form_dict``). Only lowers a value."""
	if tool == FLOW_ACC_REPORT_TOOL and isinstance(args, dict):
		limit = args.get("limit")
		if isinstance(limit, int) and not isinstance(limit, bool) and limit > FLOW_REPORT_MAX_LIMIT:
			args["limit"] = FLOW_REPORT_MAX_LIMIT


def _force_live_report(tool: str, args: Any) -> None:
	"""Make a Flow-served report call live-only: set ``ignore_prepared_report`` in the arguments of a ``call_api`` to the
	report runner (``frappe.desk.query_report.run`` otherwise serves a cached Prepared Report without calling the report's
	``execute``, so the subject placeholder would not run). The built-in ``run_report`` already passes it. Belt and braces
	with the pilot's refusal of prepared reports (:func:`ai_call_center.flow_pilot.prepared_report_refusal`)."""
	if tool != FLOW_CALL_TOOL or not isinstance(args, dict) or args.get("method") != nod_mcp.QUERY_REPORT:
		return  # only the report runner takes the flag: another target's arguments are bound to its own field set (T3, T7)
	inner = args.get("args")
	if isinstance(inner, dict):
		inner["ignore_prepared_report"] = True


def flow_masking_hook() -> Callable[..., Any] | None:
	"""The Flow output masking hook, or None while it is not available (fail closed).

	The contract PR #55 plugs into: the module :data:`FLOW_MASKING_MODULE` (``ai_call_center.flow_mask``) exports the
	callable :data:`FLOW_MASKING_FUNCTION` (``mask_callback_body(body: bytes | str | None) -> tuple[bytes, int]``), the
	function that masks the body of a Flow harness callback response. This module only checks that it is importable and
	callable; the wiring that applies it to every callback response is PR #55's. Nothing is imported at module load, so
	the check sees the hook as it is when a report is requested. Any import failure is "unavailable"."""
	try:
		hook = getattr(importlib.import_module(FLOW_MASKING_MODULE), FLOW_MASKING_FUNCTION, None)
	except Exception:
		return None
	return hook if callable(hook) else None


def gate() -> None:
	"""Run from ``boundary.enforce`` on every request. Acts only on a request that dispatches a Flow session turn
	(:func:`refuse_flow_session_turn`) or the Flow harness callback, before Flow dispatches it. Callback order: route,
	harness token, payload shape, session, Trigger refusal, admission backstop (:func:`admission_refusal`, every owner),
	then the tool policy. Nothing about a claimed session is read or recorded until the request has proven it is the
	harness."""
	frappe.local.flow_report_read = None
	frappe.local.flow_correlation_id = None  # one correlation id per request (AUD-04), made on first use
	if not boundary._has_request():
		return
	refuse_flow_session_turn()  # round 4: a turn on an existing session (run, resume, screen_result, compact)
	if not _flow_callback_request():
		return
	if not _canonical_callback_route():
		_refuse_callback("flow_callback_route_refused")
	if not _harness_token_valid():
		_refuse_callback("flow_callback_unauthenticated")
	payload = frappe.local.form_dict
	if not isinstance(payload, dict) or payload.get("callback_type") != "tool":
		return  # run_ended and unknown callbacks carry no tool call
	session_id = payload.get("session_id")
	tool, args = payload.get("tool"), payload.get("args")
	if not isinstance(session_id, str) or not session_id:
		# Fail closed: a session that cannot be named is never left unchecked (Frappe's lookup can still resolve some
		# non-string filters to a real session).
		_refuse_tool("flow_arguments_invalid", owner=None, tool=tool, method=None)
	session = _session(session_id)
	if session is None:
		return  # an unknown string session id: Flow refuses it itself
	owner, source, agent = session
	roles = frappe.get_roles(owner)
	method = args.get("method") if isinstance(args, dict) and tool == FLOW_CALL_TOOL else None
	if set(roles) & ACC_ROLES and not _within_flow_rate_limit(owner):
		# I10 / R11, the one counting point (council 2026-12-10, M-3): after the route, token, payload shape and session
		# owner are known, before any other refusal. A callback that is refused below was counted here already, and a
		# ``confirm`` is a callback like any other. Audited with names only, before any other rule is read.
		_refuse_tool("flow_rate_limited", owner=owner, tool=tool, method=method, error=FlowRateLimited)
	if source == "Trigger":
		# C13: Flow Triggers are not used while ACC is installed. Refused at run time whatever their configuration.
		_refuse_tool("flow_trigger_refused", owner=owner, tool=tool, method=None)
	# Backstop (owner directive 2026-12-10): a callback is served only for a session that would pass admission today,
	# whoever owns it. This covers a session created before the guard existed (``admit_flow_session`` runs at insert only)
	# and a session whose agent or owner changed since. Default deny: no session of a non-pilot owner or a non-allowed
	# agent reaches any tool, ACC role or not.
	admission = admission_refusal(owner, agent, roles)
	if admission is not None:
		_refuse_tool(admission[0], owner=owner, tool=tool, method=None)
	user_context = payload.get("user_context")
	if user_context is not None and not isinstance(user_context, dict):
		_refuse_tool("flow_arguments_invalid", owner=owner, tool=tool, method=None)
	if user_context and user_context.get("agent") not in (None, agent):
		# A sub-agent's call (callback.py:54-59). The pilot has no sub-agents, so none may run for an ACC principal.
		_refuse_tool("flow_subagent_refused", owner=owner, tool=tool, method=None)
	reason = refusal_for(roles, tool, args)
	if reason is None:
		reason = execution_refusal(agent, str(tool), validated_target(tool, args))
	if reason is None:
		# Council D2 pilot (flow_pilot, flow_pilot_policy): the pilot is on and unheld, its model route is pinned to
		# OpenRouter, and the call is Ask-only, fixed targets, the pilot's reports. A no-op for any other agent.
		reason = _pilot_refusal(session_id, agent, tool, args)
	if reason is None and flow_masking_hook() is None:
		# Every call that reaches this point serves an ACC report (``run_report`` or ``call_api`` to the report runner),
		# and its rows go to the harness and the inference provider. Unmasked is never allowed (PR #45 review R2, Sol 1).
		reason = MASKING_UNAVAILABLE
	if reason is None:
		# T5: principal rules for every ACC tool call, and for a ``call_api`` to a non-report target the Nod target rules and
		# a single-use authorization bound to the validated arguments. Last, so a call refused above keeps its own reason.
		reason = _authorize_flow_call(owner, roles, tool, args, payload.get("mode"))
	if reason is not None:
		_refuse_tool(reason, owner=owner, tool=tool, method=method)
	_clamp_report_limit(str(tool), args)
	_force_live_report(str(tool), args)
	# ``mode = confirm`` only builds the approval prompt: no data is served, so no read is expected. Only a report tool
	# marks a read for the ``flow.report_read`` row; ``ticket_detail`` and ``request_action`` write their own rows (T15).
	if payload.get("mode") in (None, "execute") and _is_report_call(tool, args):
		frappe.local.flow_report_read = _report_read_intent(owner, str(tool), args)


def flow_correlation_id() -> str:
	"""The one correlation id of the current Flow callback request (AUD-04): the same value on the gate refusal row, the
	minted ``AIRequest`` (and so the method's audit row) and the code-only error body. Made on first use per request."""
	value = getattr(frappe.local, "flow_correlation_id", None)
	if not isinstance(value, str) or not value:
		value = boundary._correlation_id()
		frappe.local.flow_correlation_id = value
	return value


def _is_report_call(tool: Any, args: Any) -> bool:
	"""``run_report``, or ``call_api`` to the ACC report runner: the calls that serve a report."""
	return tool == FLOW_ACC_REPORT_TOOL or (
		tool == FLOW_CALL_TOOL and isinstance(args, dict) and args.get("method") == nod_mcp.QUERY_REPORT
	)


def _authorize_flow_call(owner: str, roles: Iterable[str], tool: Any, args: Any, mode: Any) -> str | None:
	"""T5: the Flow equivalent of ``nod_mcp._authorize_call``. Runs for every ACC tool call that passed the checks above.
	Returns a refusal reason, or None (with ``frappe.local.ai_request`` set when an authorization was minted).

	(a) The principal rules of Nod (Administrator, AI roles, ``Agent`` / ``Agent Manager`` holders, protected-field readers,
	a disabled account) run for EVERY ACC tool call, the two report forms and a ``confirm`` included.
	(b) For a ``call_api`` to a non-report target: ``resolve_target``, ``target_refusal`` (static consistency, role, key) and
	``boundary.authorize`` on the :data:`FLOW_TARGETS` row and the validated inner arguments, with Nod's refusal codes.
	An authorization is minted only for an explicit ``execute`` callback, or for an UNKEYED read whose ``mode`` is absent
	(Flow's own ``tool_callback`` treats an absent ``mode`` as ``execute``). A keyed target (``request_action``) with no
	``mode`` is refused ``flow_pilot_ask_required`` (R3-2): a proposal needs an explicit ``execute`` in an Ask session. A
	``confirm`` or any other ``mode`` mints nothing. This function never counts the rate limit (R2-3)."""
	reason = nod_mcp.principal_refusal(owner, set(roles), check_enabled=True)
	if reason is not None:
		return reason
	if tool != FLOW_CALL_TOOL or not isinstance(args, dict):
		return None
	target = args.get("method")
	if not isinstance(target, str) or target not in FLOW_TARGETS or FLOW_TARGETS[target].report:
		return None  # reports run on the native report permission, after the principal rules above
	row = FLOW_TARGETS[target]
	inner = args.get("args") if args.get("args") is not None else {}
	resolved = nod_mcp.resolve_target(target)
	if isinstance(resolved, nod_mcp.TargetRefusal):
		return "flow_target_replaced"
	_fn, spec = resolved
	checked = nod_mcp.target_refusal(row, spec, owner, inner)
	if isinstance(checked, nod_mcp.TargetRefusal):
		return checked.reason
	_role, _report, key = checked
	if spec is None:
		return "flow_target_replaced"
	try:
		role = boundary.authorize(owner, spec)  # the method's own role check and state rules
	except boundary.BoundaryError as error:
		return error.reason
	if row.keyed and mode is None:
		return "flow_pilot_ask_required"  # R3-2: no authorization without an explicit execute
	if mode != "execute" and not (mode is None and not row.keyed):
		return None  # ``confirm`` and any other mode mint nothing (SEC-20, SEC-26)
	try:
		fingerprint = boundary.flow_args_fp(inner)
	except _FINGERPRINT_ERRORS:
		return "flow_arguments_invalid"
	frappe.local.ai_request = boundary.AIRequest(
		method=target,
		route="flow",
		canonical=True,
		correlation_id=flow_correlation_id(),
		principal=owner,
		role=role,
		spec=spec,
		authorized=True,
		idempotency_key=key,
		extra={"tool": FLOW_CALL_TOOL, "target": target, "args_fp": fingerprint},
	)
	return None


def flow_rate_limit() -> int:
	"""The per-user Flow tool-callback budget per window: site config ``ai_call_center_flow_rate_limit``, else the default."""
	return int(frappe.conf.get("ai_call_center_flow_rate_limit") or DEFAULT_FLOW_RATE_LIMIT)


@rate_limit(
	limit=lambda: flow_rate_limit(),
	seconds=FLOW_RATE_LIMIT_SECONDS,
	user_based=True,
	ip_based=False,
	endpoint=FLOW_RATE_LIMIT_ENDPOINT,
)
def _count_flow_tool_run() -> None:
	"""Native frappe.rate_limiter counter: one budget per ACC principal across every Flow tool callback."""


def _within_flow_rate_limit(owner: str) -> bool:
	"""Count one Flow tool callback against the owner's budget. False when the budget is spent. The counter is keyed by the
	session user, and the gate runs before Flow sets the owner, so ``frappe.session.user`` is the owner for the count and the
	previous user is restored. ``frappe.set_user`` is NOT used (Opus review of PR #55, F-2): in Frappe 16.65 it also replaces
	``frappe.local.form_dict`` with an empty dict and resets ``session.sid`` and ``session.data``, and the gate runs before the
	handler, so Flow's ``callback()`` would receive no arguments and the clamp and live-only changes of this gate would be
	lost. Only the user name is changed, and only for the count. This is the only counter on the Flow route."""
	session = frappe.session
	previous = session.user
	session.user = owner
	try:
		_count_flow_tool_run()
	except frappe.RateLimitExceededError:
		return False
	finally:
		session.user = previous
	return True


def _callback_error_code(response: Any, parsed: Any) -> str | None:
	"""Whether a Flow callback response is an error, and its code: ``None`` when it is not (B-2). Whatever the HTTP status, an
	error is any of: HTTP status 400 or more, ``is_error`` true, a framework error field in the body
	(:func:`flow_mask.has_error_signal`), ``req.error`` set on the current request, or a request that was dispatched and
	never completed (``extra["dispatched"]`` without ``extra["completed"]``). The code is ``req.error.code`` when set, else
	``tool_error``."""
	req = boundary.current_request()
	error = getattr(req, "error", None)
	extra = getattr(req, "extra", None)
	dispatched_only = isinstance(extra, dict) and bool(extra.get("dispatched")) and not extra.get("completed")
	if error is None and not dispatched_only and not flow_mask.has_error_signal(parsed, response.status_code):
		return None
	code = getattr(error, "code", None)
	return code if isinstance(code, str) else flow_mask.DEFAULT_ERROR_CODE


def _result_shape_failed(parsed: Any) -> bool:
	"""T17: whether a successful ``run`` of an ACC tool in this callback is NOT the published field set of its producer
	(:mod:`ai_call_center.flow_transport`, §2.2). A key allowlist check, no rewriting. Only a tool callback in execute mode
	(Flow's default when ``mode`` is absent) is checked: a ``confirm`` prompt carries only the model's own arguments, and every
	other callback type carries no tool result. Fail closed: any error while checking is a shape failure."""
	try:
		form = getattr(frappe.local, "form_dict", None)
		if not isinstance(form, dict) or form.get("callback_type") != "tool":
			return False
		if form.get("mode") not in (None, "execute"):
			return False
		return flow_transport.result_shape_refusal(parsed, form.get("tool"), form.get("args"))
	except Exception:
		return True


def mask_callback_response(response: Any) -> None:
	"""I10 / G-49 and B-2: what a Flow harness callback response carries when it leaves the server, and so what reaches the
	model provider. Run from ``boundary.after_request`` for every request; acts only on the Flow callback.

	* An error (:func:`_callback_error_code`) leaves as the code-only body (:func:`flow_mask.error_body`: code and
	  correlation id, nothing else), never as raw exception text. The HTTP status is kept.
	* Any other body is masked (:func:`flow_mask.mask_callback_body`).

	Never raises: a body that cannot be classified or masked is replaced by a fixed error body (``flow_mask.FAILED_BODY``)."""
	if response is None or not _flow_callback_request():
		return
	try:
		body = response.get_data()
		try:
			parsed = json.loads(body or b"null")
		except Exception:
			parsed = None  # not JSON: the masker below fails closed on it
		code = _callback_error_code(response, parsed)
		report_withheld = False
		if code is None and _result_shape_failed(parsed):
			code = flow_transport.ERROR_RESULT_SHAPE  # T17
			if (current := boundary.current_request()) is not None:
				current.error = FlowResultShapeRefused()  # after_request audits a refusal, not a success
			else:
				report_withheld = True
		if code is not None:
			correlation_id = (
				getattr(boundary.current_request(), "correlation_id", None) or flow_correlation_id()
			)
			response.set_data(flow_mask.error_body(code, correlation_id))
			if report_withheld:
				# A report mints no request, so its row is written here, after the body:
				# a failed audit cannot change the body.
				_audit_withheld_report(correlation_id)
			return
		masked, _count = flow_mask.mask_callback_body(body)
		response.set_data(masked)
	except Exception:
		# MSK-11 at the hook (Opus review of PR #55, N-4): whatever fails above (reading the body, classifying it, the
		# correlation id), a Flow body never leaves as it was. ``set_data`` is the last resort; if it fails too, the
		# exception reaches ``boundary.after_request``, which logs type and frames only.
		response.set_data(flow_mask.FAILED_BODY)


def _report_read_intent(owner: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
	"""What :func:`audit_report_read` records once the report was served: names only (report, filter key names)."""
	inner = args.get("args") if tool == FLOW_CALL_TOOL and isinstance(args.get("args"), dict) else args
	report = inner.get("report_name") if isinstance(inner, dict) else None
	filters = inner.get("filters") if isinstance(inner, dict) else None
	return {
		"owner": owner,
		"tool": tool if tool in FLOW_BUILTIN_TOOL_NAMES else UNKNOWN_NAME,
		"report": report if report in nod_mcp.REPORT_FILTERS else UNKNOWN_NAME,
		"filters": sorted(k for k in (filters or {}) if isinstance(k, str) and len(k) <= 40)
		if isinstance(filters, dict)
		else [],
	}


def _audit_withheld_report(correlation_id: str) -> None:
	"""T17 on a report (S-2): ``_authorize_flow_call`` mints no request for a report, so ``after_request`` has no error to
	audit. This writes the one ``flow_result_shape`` refusal row in its own transaction, names only (tool and report), and
	drops the pending report-read intent, so no read row is written for a result that was never served.
	Never raises."""
	intent = getattr(frappe.local, "flow_report_read", None) or {}
	frappe.local.flow_report_read = None
	details = {
		"tool": intent.get("tool", UNKNOWN_NAME),
		"report": intent.get("report", UNKNOWN_NAME),
		"refusal": flow_transport.ERROR_RESULT_SHAPE,
	}
	try:
		boundary._commit_audit(
			lambda: boundary.log_action(
				action=FLOW_AUDIT_ACTION,
				actor=intent.get("owner") or frappe.session.user or "Guest",
				result_code=flow_transport.ERROR_RESULT_SHAPE,
				outcome="denied",
				reason=flow_transport.ERROR_RESULT_SHAPE,
				details=details,
				correlation_id=correlation_id,
			)
		)
	except Exception as exc:
		# Type + frames only (E2E-21); the response is already built and an audit failure does not change it.
		frappe.logger("ai_call_center.boundary").error(
			f"flow withheld report audit failed\n{boundary.sanitized_traceback(exc)}"
		)


def _refuse_callback(reason: str) -> None:
	"""A callback refused before anything about it was read: the route or the harness token is wrong. The row carries
	the HTTP caller (``Guest`` when not signed in) and the reason, never a claimed session, owner, tool or argument."""
	_refuse(
		FlowCallbackRefused,
		FLOW_CALLBACK_AUDIT_ACTION,
		actor=frappe.session.user or "Guest",
		details={"refusal": reason},
		result_code=reason,
	)


def _refuse_tool(
	reason: str,
	*,
	owner: str | None,
	tool: Any,
	method: Any,
	error: type[boundary.BoundaryError] = FlowToolRefused,
) -> None:
	"""Audit the refusal in its own transaction (the request is failing), then refuse. Names only, never arguments.
	The tool label is recorded only when it is one of Flow's own built-in names, the method only when it is an ACC
	target; anything else is ``(unknown)``/None (a model- or caller-chosen string is never persisted). ``owner`` is
	the session owner of a session already resolved after the harness token was checked, or None."""
	# A fixed ACC target name only: Nod's rows and Flow's own (``ticket_context`` is Flow-only, so it is not in ``nod_mcp.TARGETS``).
	known_method = isinstance(method, str) and (method in nod_mcp.TARGETS or method in FLOW_TARGETS)
	details = {
		"tool": tool if isinstance(tool, str) and tool in FLOW_BUILTIN_TOOL_NAMES else UNKNOWN_NAME,
		"method": method if known_method else None,
		"refusal": reason,
	}
	actor = owner or frappe.session.user or "Guest"
	_refuse(
		error,
		FLOW_AUDIT_ACTION,
		actor=actor,
		details=details,
		result_code=reason,
		correlation_id=flow_correlation_id(),
	)


def _refuse(
	error: type[boundary.BoundaryError],
	action: str,
	*,
	actor: str,
	details: dict[str, Any],
	result_code: str,
	correlation_id: str | None = None,
) -> None:
	"""Write the refusal's audit row in its own transaction, then raise ``error`` with the same stable reason code. A
	``correlation_id`` (the tool refusals pass the request's, AUD-04) is recorded on the row when given."""
	extra: dict[str, Any] = {} if correlation_id is None else {"correlation_id": correlation_id}
	boundary._commit_audit(
		lambda: boundary.log_action(
			action=action,
			actor=actor,
			result_code=result_code,
			outcome="denied",
			reason=result_code,
			details=details,
			**extra,
		)
	)
	raise error(result_code)


def _short(name: Any) -> str | None:
	"""A method name for an audit row: a short string, or None (never arguments)."""
	return name if isinstance(name, str) and len(name) <= 160 else None


# --- successful report reads (Sol 5, Opus N4) -----------------------------------------------------------


def _report_rows(response: Any) -> list[Any] | None:
	"""The row list of a served report, from the callback's final answer: ``{"message": {"content": <json text>,
	"is_error": false}}`` where the text is the ``run_report`` result (``rows``) or the ``call_api`` result
	(``result.result`` rows). None when it cannot be read."""

	try:
		body = json.loads(response.get_data(as_text=True) or "null")
		message = body["message"]
		if message.get("is_error") is not False:
			return None
		content = json.loads(message["content"])
	except Exception:
		return None
	if not isinstance(content, dict):
		return None
	rows = content.get("rows")
	if rows is None and isinstance(content.get("result"), dict):
		rows = content["result"].get("result")
	return rows if isinstance(rows, list) else None


def audit_report_read(response: Any) -> None:
	"""``after_request``: write one names-only success row for a report served to a Flow tool run. Never raises, and never
	changes the response. Written only for a call :func:`gate` allowed (the marker it set) that Flow answered with a
	result, not an error. The row carries the owner, tool, report and filter key names, the exact row count and, for the
	team queue, the ticket ids (at most :data:`MAX_TICKET_IDS`); never a field value or a subject (X-08, §2.6).

	This records the read; it does not mask it. Masking of Flow report rows is PR #55 (docs/12 §2.7)."""
	intent = getattr(frappe.local, "flow_report_read", None)
	if not intent:
		return
	frappe.local.flow_report_read = None
	try:
		if response is None or response.status_code >= 400:
			return
		rows = _report_rows(response)
		if rows is None and not _served_ok(response):
			return
		details: dict[str, Any] = {
			"route": "flow_callback",
			"read": "report",
			"tool": intent["tool"],
			"report": intent["report"],
			"filters": intent["filters"],
			"row_count": len(rows) if rows is not None else "unknown",
		}
		if rows is not None and intent["report"] == "AI Team Queue":
			ids = [str(r["ticket"]) for r in rows if isinstance(r, dict) and r.get("ticket") is not None]
			details["ticket_ids"] = ids[:MAX_TICKET_IDS]
			details["ticket_ids_truncated"] = len(ids) > MAX_TICKET_IDS

		def write() -> None:
			boundary.log_action(
				action=FLOW_REPORT_AUDIT_ACTION,
				actor=intent["owner"],
				result_code="ok",
				outcome="success",
				reason=FLOW_REPORT_READ_REASON,
				details=details,
			)

		boundary._commit_audit(write)
	except Exception as exc:
		# Type + frames only (E2E-21); the response is already built and an audit failure does not change it.
		frappe.logger("ai_call_center.boundary").error(
			f"flow report audit failed\n{boundary.sanitized_traceback(exc)}"
		)


def _served_ok(response: Any) -> bool:
	"""Whether the callback's final answer is a non-error tool result (so a report may have been served)."""

	try:
		message = json.loads(response.get_data(as_text=True) or "null")["message"]
	except Exception:
		return False
	return isinstance(message, dict) and message.get("is_error") is False


# --- configuration controls (C11-C13, daemon-side tools; doc_events, after_migrate) ---------------------


def flow_trigger_violations(triggers: Iterable[str]) -> list[str]:
	"""C13: the enabled Flow Triggers while ACC is installed. Pure; the names are sorted."""
	return sorted(set(triggers))


def public_agent_violations(agents: Iterable[str]) -> list[str]:
	"""C11: the Flow Agents marked ``public`` (the guest API's agents). Pure; the names are sorted."""
	return sorted(set(agents))


def flow_user_profile_violations(profiles: dict[str, Iterable[str]]) -> list[str]:
	"""C12: the Role Profiles that include the Flow User role. ``profiles`` maps a profile name to its roles. Pure."""
	return sorted(name for name, roles in profiles.items() if FLOW_USER_ROLE in set(roles))


def daemon_tool_violations(tool_types: Mapping[str, str | None]) -> list[str]:
	"""The tools in ``tool_types`` (Flow Tool name -> ``type``) that run in the Flow daemon and so never pass the callback
	gate: the daemon built-ins (:data:`DAEMON_TOOL_NAMES`) and every Flow Tool of ``type = Server``. Pure; sorted."""
	return sorted(
		name for name, kind in tool_types.items() if name in DAEMON_TOOL_NAMES or kind == SERVER_TOOL_TYPE
	)


def agent_scope_violations(tool_types: Mapping[str, str | None], sub_agents: Iterable[str]) -> list[str]:
	"""Why an agent cannot be used by an ACC principal: its daemon-side tools, and ``(sub-agents)`` when it has any."""
	found = daemon_tool_violations(tool_types)
	if any(True for _ in sub_agents):
		found.append("(sub-agents)")
	return found


def agent_reaches_acc(public: bool, roles: Iterable[str], acc_holder_has_role: bool = False) -> bool:
	"""Whether an ACC principal can use a Flow Agent (``has_role_permission``: frappe/flow/permissions.py:92-96).

	True for a public agent, for an agent with no roles (open to every Flow User), for one whose roles include an ACC
	role or ``Flow User`` (ACC principals need it to use Flow at all), and when a holder of an ACC role also holds one
	of its roles (``acc_holder_has_role``, read from the database). False only for an agent restricted to roles no ACC
	principal holds."""
	role_set = set(roles)
	return bool(public or not role_set or role_set & (ACC_ROLES | {FLOW_USER_ROLE}) or acc_holder_has_role)


def _tool_types(tool_names: Iterable[str]) -> dict[str, str | None]:
	"""Flow Tool name -> ``type`` for the named tools. A name with no Flow Tool row maps to None."""
	names = sorted(set(tool_names))
	if not names:
		return {}
	found = {
		row.name: row.type
		for row in frappe.get_all("Flow Tool", filters={"name": ["in", names]}, fields=["name", "type"])
	}
	return {name: found.get(name) for name in names}


def _acc_holder_has_role(roles: Iterable[str]) -> bool:
	"""Whether any user holding an ACC role also holds one of ``roles`` (Has Role rows of Users)."""
	wanted = sorted(set(roles))
	if not wanted:
		return False
	holders = frappe.get_all(
		"Has Role", filters={"role": ["in", sorted(ACC_ROLES)], "parenttype": "User"}, pluck="parent"
	)
	if not holders:
		return False
	return bool(
		frappe.db.exists(
			"Has Role", {"role": ["in", wanted], "parenttype": "User", "parent": ["in", sorted(set(holders))]}
		)
	)


def validate_flow_agent(doc: Any, method: str | None = None) -> None:
	"""``validate`` doc_event on Flow Agent (hooks.py): refuse to save an enabled agent that an ACC principal can use and
	that enables a daemon-side tool (``web_fetch``, ``web_search``, ``subagent``, ``read``, ``grep``, or any Server-type Flow
	Tool) or has sub-agents.

	Those tools run in the Flow daemon and never call back, so the callback gate cannot see them (module docstring). A
	``web_fetch`` after a report run is an exfiltration channel and a sub-agent is multi-agent orchestration, which the
	owner's scope excludes. The check is on the saved configuration, so it fails closed: it also refuses a disabled tool
	row, which an administrator could enable later without saving the agent.

	Not applied to the system sync of **any** code-defined (system-generated) agent: ``Agent.sync`` saves every agent that
	an installed app defines in code, with ``ignore_permissions`` (``frappe/flow/lib/agent.py:119-146``), and the built-in
	Assistant is one of them (it is saved with every built-in tool and no roles on every migrate). Refusing such a save
	would fail ``bench migrate``, so these agents are covered the other way: :func:`admit_flow_session` refuses their
	sessions for ACC principals and :func:`assert_flow_controls` flags them."""
	if not doc.get("enabled"):
		return
	if doc.flags.get("ignore_permissions") and doc.get("is_system_generated"):
		return
	roles = [row.role for row in doc.get("roles") or []]
	if not agent_reaches_acc(bool(doc.get("public")), roles, _acc_holder_has_role(roles)):
		return
	tools = [row.tool for row in doc.get("tools") or [] if row.get("tool")]
	sub_agents = [row.agent for row in doc.get("sub_agents") or [] if row.get("agent")]
	violations = agent_scope_violations(_tool_types(tools), sub_agents)
	if violations:
		frappe.throw(
			"This Flow Agent can be used by AI Call Center roles, so it cannot enable tools the Flow gate cannot see "
			f"or sub-agents: {', '.join(violations)}. Remove them, or restrict the agent to roles no AI Call Center "
			"user holds.",
			title="Flow Agent not allowed",
		)


def admission_refusal(owner: Any, agent: Any, roles: Iterable[str] | None = None) -> tuple[str, int] | None:
	"""Pilot-only admission, default deny: ``(reason, violation_count)`` when a Flow Session of ``agent`` owned by ``owner``
	would NOT be admitted today, else None. Used by :func:`admit_flow_session` (a new session) and by :func:`gate` (the
	callback of a session that may pre-date the guard), so both ask the same question.

	Admitted only when ALL hold (every owner, System Managers included; no exemption, and an allowlisted System Manager is still refused):

	* the owner is a named user, never ``Administrator`` or ``Guest`` (:data:`FLOW_NEVER_ADMITTED_OWNERS`);
	* the agent is in :data:`FLOW_ALLOWED_AGENTS` (the one pilot agent);
	* the owner holds one of :data:`FLOW_PILOT_ROLES` (the two Nod roles);
	* the owner is on the pilot-account allowlist (site config ``ai_call_center_flow_pilot_accounts``; empty admits
	  nobody) and holds neither ``System Manager`` nor ``Administrator`` (:func:`flow_pilot_policy.account_refusal`);
	* the agent enables no daemon-side tool, Server tool or sub-agent (:func:`_agent_violations`, kept from round 1).

	* the owner is a Nod principal in the sense of :func:`ai_call_center.nod_mcp.principal_refusal` (T11; its reason code is
	  returned as it is).

	Reasons: :data:`FLOW_SESSION_NOT_ADMITTED` for the first three, :data:`FLOW_AGENT_SCOPE_REFUSAL` (with the number of
	violations, never their names) for the last. ``roles`` may supply the owner's roles when the caller already read them."""
	if not isinstance(owner, str) or not owner or owner in FLOW_NEVER_ADMITTED_OWNERS:
		return FLOW_SESSION_NOT_ADMITTED, 0
	if not isinstance(agent, str) or agent not in FLOW_ALLOWED_AGENTS:
		return FLOW_SESSION_NOT_ADMITTED, 0
	held = set(frappe.get_roles(owner) if roles is None else roles)
	if not held & set(FLOW_PILOT_ROLES):
		return FLOW_SESSION_NOT_ADMITTED, 0
	# Self-grant control (docs/12 §2.7): the role alone does not bind a System Manager, who can grant it to themself.
	allowlist = flow_pilot_policy.pilot_accounts(frappe.conf.get(flow_pilot_policy.PILOT_ACCOUNTS_KEY))
	if flow_pilot_policy.account_refusal(owner, held, allowlist):
		return FLOW_SESSION_NOT_ADMITTED, 0
	# T11: the same principal rules as Nod (Administrator, AI roles, ``Agent`` / ``Agent Manager``, protected-field readers,
	# a disabled account), with Nod's reason codes. Applied at the session start, at every turn (owner and caller) and in the
	# callback backstop, so a role change mid-session refuses the next turn and the next callback.
	principal = nod_mcp.principal_refusal(owner, held, check_enabled=True)
	if principal is not None:
		return principal, 0
	violations = _agent_violations(agent)
	if violations:
		return FLOW_AGENT_SCOPE_REFUSAL, len(violations)
	return None


def admit_flow_session(doc: Any, method: str | None = None) -> None:
	"""``before_insert`` doc_event on Flow Session (hooks.py): the one place every Flow Session is admitted, **default
	deny for every owner** (owner directive 2026-12-10: no unmasked customer data reaches an external AI provider).

	A session is admitted only when :func:`admission_refusal` finds nothing: its agent is in :data:`FLOW_ALLOWED_AGENTS`,
	its owner holds one of :data:`FLOW_PILOT_ROLES`, and the agent enables no daemon-side tool or sub-agent. Every other session
	(a System Manager, a Flow User without the pilot role, Guest, Administrator, any other agent) raises
	:class:`FlowSessionRefused` with a ``flow.session_refused`` audit row (names only). The allowed set is the one pilot agent (PR #52); the pilot is further pinned by :func:`ai_call_center.flow_pilot.pin_session`.

	Why this is the one place (Frappe v16.65.0): the only code that inserts a Flow Session is ``new_session``
	(``frappe/flow/lib/session.py:72-83``: ``frappe.get_doc({"doctype": "Flow Session", ...}).insert(ignore_permissions=
	True)``), and it creates the daemon session only afterwards (``client.create_session``, ``:84-85``). It serves
	``create_session`` (``api/api.py:111-126``), ``Agent.run`` and ``Agent.new_session`` (``doctype/flow_agent/
	flow_agent.py:389-433``, ``lib/agent.py:148-159``), Triggers (``triggers/triggers.py:110-112``) and the guest API
	(``api/guest.py:43``). A REST or Desk insert reaches the same hook (``flow_session.py:66-67``). ``insert`` runs
	``before_insert`` first, so a refused start contacts neither the daemon nor any provider. Not covered: a session row
	written without the Document API (raw SQL), and a session that already exists (its tool callbacks and its API turns
	are refused by :func:`gate` / :func:`refuse_flow_session_turn`; :func:`assert_flow_controls` lists it).

	A session with ``source = "Trigger"`` is refused first, with its own reason, for every owner (PR #45 review R2): a
	trigger renders the target document into its prompt and starts inference before any tool callback. It runs in a worker
	job (``triggers.py:37-39,67``), so only that job fails, never the save of the document that fired it."""
	owner = doc.get("owner") or frappe.session.user
	if doc.get("source") == FLOW_TRIGGER_SOURCE:
		_refuse(
			FlowSessionRefused,
			FLOW_SESSION_AUDIT_ACTION,
			actor=owner or "Guest",
			details={"refusal": FLOW_TRIGGER_REFUSAL},
			result_code=FLOW_TRIGGER_REFUSAL,
		)
	refusal = admission_refusal(owner, doc.get("agent"))
	if refusal is None:
		return
	reason, count = refusal
	details: dict[str, Any] = {"refusal": reason}
	if count:
		details["count"] = count
	_refuse(
		FlowSessionRefused,
		FLOW_SESSION_AUDIT_ACTION,
		actor=owner or "Guest",
		details=details,
		result_code=reason,
	)


# --- Flow Session and Flow Run: owner-only for a pilot session (T16, SEC-30) ---------------------------------------
# Verified against Frappe v16.65.0 (``frappe/flow/permissions.py``, the DocPerms of Flow Session and Flow Run): Flow User
# reads sessions through ``has_session_permission`` / ``session_query_conditions`` (owner only), but three paths are wider:
# an owner may open a session to every Flow user (``general_access = "Everyone"``), may share it with a user (a DocShare,
# which grants read past every ``has_permission`` hook), and a System Manager reads Trigger and Guest sessions. A pilot
# session holds ticket metadata in its transcript and its Flow Run rows, so for a session of a pilot agent ONLY the owner
# (and Administrator) may read it. A Flow Session Message is a child row of its session and needs no row of its own.
FLOW_SESSION_DOCTYPES = ("Flow Session", "Flow Run")
PILOT_SESSION_SHARE_REFUSAL = "flow_pilot_session_share_refused"


def _pilot_session_facts(doc: Any) -> tuple[str | None, str | None]:
	"""``(agent, owner)`` of the Flow Session a Flow Session or Flow Run document belongs to, or ``(None, None)``."""
	doctype = getattr(doc, "doctype", None)
	if doctype == "Flow Session":
		return doc.get("agent"), doc.get("owner")
	if doctype == "Flow Run" and doc.get("session"):
		session = _session(doc.get("session"))
		return (session[2], session[0]) if session else (None, None)
	return None, None


def pilot_session_has_permission(
	doc: Any, ptype: str | None = None, user: str | None = None, **_ignored: Any
) -> bool:
	"""``has_permission`` hook of Flow Session and Flow Run (hooks.py; it can only deny, and Frappe treats any falsy hook
	result as a denial, so it returns True for everything it does not restrict). A document of a pilot agent's session is
	allowed only for its owner and Administrator, whatever Flow's own rule says (Everyone access, Trigger and Guest rules)."""
	agent, owner = _pilot_session_facts(doc)
	if not _is_pilot_agent(agent) or not owner:
		return True  # not a pilot session; or a new document with no owner yet (admission, not this hook, decides a start)
	user = user or frappe.session.user
	return user == "Administrator" or user == owner


def pilot_session_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""``permission_query_conditions`` hook of Flow Session and Flow Run (ANDed with Flow's own): the rows of a pilot agent's
	sessions are listed only for their owner. Administrator is unrestricted."""
	user = user or frappe.session.user
	if user == "Administrator":
		return ""
	agents = ", ".join(frappe.db.escape(name) for name in sorted(flow_pilot_policy.PILOT_AGENTS))
	me = frappe.db.escape(user)
	if doctype == "Flow Run":
		return (
			"`tabFlow Run`.`session` not in (select `name` from `tabFlow Session` "
			f"where `agent` in ({agents}) and `owner` != {me})"
		)
	return f"(`tabFlow Session`.`agent` not in ({agents}) or `tabFlow Session`.`owner` = {me})"


def refuse_pilot_session_share(doc: Any, method: str | None = None) -> None:
	"""``DocShare`` ``validate`` hook: a DocShare grants read past every ``has_permission`` hook, so a share of a pilot
	agent's Flow Session (to a user or to everyone) is refused when it is created. Revoking one (no right granted) goes
	through. Shares that already exist are listed by :func:`assert_flow_controls` (``flow_pilot_session_shares``)."""
	if doc.get("share_doctype") != "Flow Session":
		return
	if not any(frappe.utils.cint(doc.get(right)) for right in ("read", "write", "share", "submit")):
		return
	agent = frappe.db.get_value("Flow Session", doc.get("share_name"), "agent")
	if _is_pilot_agent(agent):
		_refuse(
			FlowSessionRefused,
			FLOW_SESSION_AUDIT_ACTION,
			actor=frappe.session.user or "Guest",
			details={"refusal": PILOT_SESSION_SHARE_REFUSAL},
			result_code=PILOT_SESSION_SHARE_REFUSAL,
		)


def _pilot_session_shares() -> list[str]:
	"""Existing shares of a pilot agent's Flow Sessions, as sorted ``"<owner> on <agent> -> <user or everyone>"``."""
	agents = sorted(flow_pilot_policy.PILOT_AGENTS)
	sessions = {
		row.name: row
		for row in frappe.get_all(
			"Flow Session", filters={"agent": ["in", agents]}, fields=["name", "owner", "agent"]
		)
	}
	if not sessions:
		return []
	shares = frappe.get_all(
		"DocShare",
		filters={"share_doctype": "Flow Session", "share_name": ["in", sorted(sessions)]},
		fields=["share_name", "user", "everyone"],
	)
	found = {
		f"{sessions[row.share_name].owner} on {sessions[row.share_name].agent} -> "
		f"{'everyone' if row.everyone else row.user}"
		for row in shares
	}
	everyone = frappe.get_all(
		"Flow Session",
		filters={"agent": ["in", agents], "general_access": "Everyone"},
		fields=["owner", "agent"],
	)
	found |= {f"{row.owner} on {row.agent} -> everyone (general access)" for row in everyone}
	return sorted(found)


def flow_model_extra_params_violations() -> list[str]:
	"""Flow Models that carry an approved pilot model id and Extra Params outside the allowlist (empty), by name."""
	rows = frappe.get_all(
		"Flow Model",
		filters={"model_id": ["in", sorted(FLOW_APPROVED_MODELS)]},
		fields=["name", "extra_params"],
	)
	return sorted(row.name for row in rows if flow_pilot_policy.extra_params_refusal(row.get("extra_params")))


def refuse_flow_knowledge_source(doc: Any, method: str | None = None) -> None:
	"""``before_insert`` and ``before_validate`` doc_events on Flow Knowledge Source (hooks.py): default deny (round 4, Sol 2).

	Knowledge ingestion is a path to the embedding provider that has no Flow Session: a System Manager creates a source
	(``frappe/flow/doctype/flow_knowledge_source/flow_knowledge_source.json``), ``after_insert`` and ``on_update`` queue
	``ingest_source``, and the worker passes the source content to ``embed_texts`` (``frappe/flow/knowledge/ingest.py:148-159,
	276-283``). Admission of sessions cannot see it. So **creating or saving** a source whose ``source_type`` is not in
	:data:`FLOW_ALLOWED_KNOWLEDGE_SOURCE_TYPES` (empty) is refused with ``flow.knowledge_refused`` (reason only), before
	Flow's own validation and before any ingestion is queued. Deleting a source is not refused (that is the cutover step).
	``before_validate`` is skipped by ``flags.ignore_validate``; ``before_insert`` is not, so a new source is refused either
	way. Existing sources, a resync of one and already queued jobs are cutover items (:func:`assert_flow_controls`)."""
	source_type = doc.get("source_type")
	if isinstance(source_type, str) and source_type in FLOW_ALLOWED_KNOWLEDGE_SOURCE_TYPES:
		return
	_refuse(
		FlowKnowledgeRefused,
		FLOW_KNOWLEDGE_AUDIT_ACTION,
		actor=frappe.session.user or "Guest",
		details={"refusal": FLOW_KNOWLEDGE_SOURCE_REFUSAL, "doctype": "Flow Knowledge Source"},
		result_code=FLOW_KNOWLEDGE_SOURCE_REFUSAL,
	)


def refuse_flow_embedding_model(doc: Any, method: str | None = None) -> None:
	"""``before_validate`` doc_event on Flow Knowledge Settings (hooks.py): refuse to configure ANY embedding model, default deny
	(round 4, Sol 2; round 4 of #52: the pilot keeps it empty, an approved chat model id on another endpoint was no control).

	Every embedding call (``embed_texts``: knowledge ingestion, knowledge search, memory vectors, chat attachment indexing)
	needs ``Flow Knowledge Settings.embedding_model`` (``frappe/flow/knowledge/embedder.py:_embedding_config``), and saving
	one also sends a probe to its provider (``probe_dimension``, in Flow's own ``validate``, which runs after this hook's
	``before_validate``). Leaving it empty, or clearing it, is always allowed. An embedding model already set is a cutover
	item (``flow_model_configuration``)."""
	model = doc.get("embedding_model")
	if not model:
		return
	_refuse(
		FlowKnowledgeRefused,
		FLOW_KNOWLEDGE_AUDIT_ACTION,
		actor=frappe.session.user or "Guest",
		details={"refusal": FLOW_EMBEDDING_MODEL_REFUSAL, "doctype": "Flow Knowledge Settings"},
		result_code=FLOW_EMBEDDING_MODEL_REFUSAL,
	)


def _agent_violations(agent: str) -> list[str]:
	"""The daemon-side tools and ``(sub-agents)`` an agent's saved configuration enables, whoever can use it."""
	names = frappe.get_all("Flow Agent Tool", filters={"parent": agent, "parentfield": "tools"}, pluck="tool")
	sub_agents = frappe.get_all("Flow Agent Sub Agent", filters={"parent": agent}, pluck="agent")
	return agent_scope_violations(_tool_types(names), sub_agents)


def shadowing_tool_violations(tools: Iterable[Mapping[str, Any]]) -> list[str]:
	"""The Flow Tools that answer to the call name of a Flow built-in the gate allows (``run_report``, ``call_api``) but
	are not that built-in (Opus N3). Pure; the Flow Tool names, sorted."""
	found = set()
	for tool in tools:
		name = str(tool.get("name") or "")
		call_name = _call_name(name)
		if call_name not in FLOW_BUILTIN_IMPORTS:
			continue
		if tool_identity_refusal([tool], call_name) is not None:
			found.add(name)
	return sorted(found)


def assert_flow_controls() -> dict[str, list[str]]:
	"""``after_migrate`` (hooks.py): flag the configuration that would break the ACC Flow controls. Returns the findings.

	Why flag and not change: a Flow Trigger, a Public agent, a Flow User role or a tool on an agent is an
	administrator's decision recorded on the site, and migrate must not silently rewrite it. The runtime controls do not
	depend on this check: the guest API is refused at the boundary (C11), every Flow Trigger session is refused when it
	starts and its tool runs at the gate (C13), the fixed ACC client tool set is enforced at the gate (C14), and
	sessions of ACC principals on agents with daemon-side tools are refused at their start
	(:func:`admit_flow_session`). A finding is logged as an Error Log row with the names, so an operator sees it on
	every migrate until the configuration is fixed.

	``flow_agents_with_daemon_tools`` lists every enabled agent an ACC principal can use that enables a daemon-side tool
	or has sub-agents. Flow's own system-generated Assistant is always in it while ACC principals can use it; it is
	refused at the session start, not at its save (see :func:`validate_flow_agent`).

	``flow_sessions_on_noncompliant_agents`` lists the **existing** Flow Sessions owned by an ACC principal on such an
	agent (``"<owner> on <agent>"``), which :func:`admit_flow_session` cannot reach because it runs at insert. The guard
	must be deployed before Flow is enabled for ACC users; a finding here means an operator must end those sessions.
	Nothing is deleted or modified.

	Pilot-only admission findings (owner directive 2026-12-10; findings only, nothing is deleted, disabled or changed):

	* ``flow_sessions_not_admitted``: every existing Flow Session that would not pass :func:`admission_refusal` today,
	  as ``"<owner> on <agent>"`` (one entry per owner and agent), and every existing **Trigger** session, as
	  ``"<owner> on <agent> (Trigger)"``, whoever owns it (the insert hook and the gate refuse a Trigger session first).
	  :func:`admit_flow_session` runs at insert only, and a session keeps the tools it started with, so these are cutover items
	  for an operator. **An empty list is a precondition of the pilot-only guarantee**, not an optional runbook step.
	* ``flow_agents_outside_allowed_set``: every enabled Flow Agent not in :data:`FLOW_ALLOWED_AGENTS`, which includes
	  Flow's own built-in Assistant while the set is empty.
	* ``flow_user_holders_without_pilot_role``: users holding ``Flow User`` without any of :data:`FLOW_PILOT_ROLES`.
	* ``flow_system_manager_pilot_holders``: users holding ``System Manager`` together with a :data:`FLOW_PILOT_ROLES` role or
	  ``Flow User``, by user name only. They are never admitted (the self-grant control), so each is a role grant to remove.
	* ``flow_model_configuration``: ``Flow Settings.small_model`` (the helper model: titles, suggested replies over the whole
	  transcript, the Auto reviewer) and ``Flow Knowledge Settings.embedding_model`` when EITHER is set at all. The pilot
	  requires both empty: each is a separate inference route with its own credentials, so an approved id is no control.
	* ``flow_model_extra_params``: every Flow Model with an approved pilot model id and non-empty Extra Params (merged into
	  the model request by the harness; the pilot allows none).
	* ``flow_models_outside_approved_set``: every **enabled** Flow Model whose provider model id is outside
	  :data:`FLOW_APPROVED_MODELS`, as its document name (the models a pilot session could still pick: ``set_model``).
	* ``flow_knowledge_sources``: every ``Flow Knowledge Source`` row (its content is embedded by the embedding provider).
	* ``flow_pilot_session_shares`` (T16): every DocShare, and every ``Everyone`` general access, of a pilot agent's Flow
	  Session. New ones are refused (:func:`refuse_pilot_session_share`) and reads are owner-only
	  (:func:`pilot_session_has_permission`), so a finding is a share to remove, not a live exposure.

	Does nothing when Flow is not installed on the site.
	"""
	if not frappe.db.exists("DocType", "Flow Trigger"):
		return {}
	findings: dict[str, list[str]] = {
		"enabled_flow_triggers": flow_trigger_violations(
			frappe.get_all("Flow Trigger", filters={"enabled": 1}, pluck="name")
		),
		"public_flow_agents": public_agent_violations(
			frappe.get_all("Flow Agent", filters={"public": 1}, pluck="name")
		),
		"flow_user_holders": sorted(
			set(
				frappe.get_all(
					"Has Role", filters={"role": FLOW_USER_ROLE, "parenttype": "User"}, pluck="parent"
				)
			)
		),
		"role_profiles_with_flow_user": flow_user_profile_violations(_role_profiles_with_flow_user()),
		"flow_agents_with_daemon_tools": _agents_with_daemon_tools(),
		"flow_sessions_on_noncompliant_agents": _acc_sessions_on_noncompliant_agents(),
		"flow_sessions_not_admitted": _sessions_not_admitted(),
		"flow_agents_outside_allowed_set": _agents_outside_allowed_set(),
		"flow_user_holders_without_pilot_role": _flow_user_holders_without_pilot_role(),
		"flow_system_manager_pilot_holders": _system_manager_pilot_holders(),
		"flow_model_configuration": _unapproved_model_configuration(),
		"flow_model_extra_params": flow_model_extra_params_violations(),
		"flow_models_outside_approved_set": _models_outside_approved_set(),
		"flow_knowledge_sources": sorted(frappe.get_all("Flow Knowledge Source", pluck="name")),
		"flow_pilot_session_shares": _pilot_session_shares(),
		"flow_tools_shadowing_builtins": shadowing_tool_violations(
			frappe.get_all("Flow Tool", fields=["name", "type", "import_path", "is_system_generated"])
		),
	}
	flagged = {key: names for key, names in findings.items() if names}
	if flagged:
		frappe.log_error(
			title="ACC Flow controls: review required after migrate",
			message="\n".join(f"{key}: {', '.join(names)}" for key, names in flagged.items()),
		)
	return findings


def _agents_with_daemon_tools() -> list[str]:
	"""The enabled Flow Agents an ACC principal can use that enable a daemon-side tool or have sub-agents. Sorted names."""
	found = []
	for agent in frappe.get_all("Flow Agent", filters={"enabled": 1}, fields=["name", "public"]):
		roles = frappe.get_all(
			"Has Role", filters={"parent": agent.name, "parenttype": "Flow Agent"}, pluck="role"
		)
		if not agent_reaches_acc(bool(agent.public), roles, _acc_holder_has_role(roles)):
			continue
		tools = frappe.get_all(
			"Flow Agent Tool", filters={"parent": agent.name, "parentfield": "tools"}, pluck="tool"
		)
		sub_agents = frappe.get_all("Flow Agent Sub Agent", filters={"parent": agent.name}, pluck="agent")
		if agent_scope_violations(_tool_types(tools), sub_agents):
			found.append(agent.name)
	return sorted(found)


def _acc_sessions_on_noncompliant_agents() -> list[str]:
	"""The existing Flow Sessions owned by an ACC principal on an agent that enables a daemon-side tool or has
	sub-agents, as sorted ``"<owner> on <agent>"`` pairs (one entry per owner and agent, not per session).

	:func:`admit_flow_session` runs only when a session is inserted, so a session that already existed before the guard
	was deployed keeps the tools it started with (``frappe/flow/lib/session.py:107-116``), and the callback gate cannot see
	its daemon-side ones (module docstring). A session on an agent whose configuration is non-compliant *now* is listed
	too. This lists them so an operator can end them. It never deletes or changes a session."""
	bad = sorted(name for name in frappe.get_all("Flow Agent", pluck="name") if _agent_violations(name))
	if not bad:
		return []
	rows = frappe.get_all(
		"Flow Session", filters={"agent": ["in", bad]}, fields=["owner", "agent"], distinct=True
	)
	is_acc: dict[str, bool] = {}
	found = set()
	for row in rows:
		if row.owner not in is_acc:
			is_acc[row.owner] = bool(set(frappe.get_roles(row.owner)) & ACC_ROLES)
		if is_acc[row.owner]:
			found.add(f"{row.owner} on {row.agent}")
	return sorted(found)


def _sessions_not_admitted() -> list[str]:
	"""The existing Flow Sessions that would not be admitted today (:func:`admission_refusal`), as sorted
	``"<owner> on <agent>"`` pairs, plus every Trigger session as ``"<owner> on <agent> (Trigger)"`` (the insert hook and
	the gate refuse a Trigger session before admission, so an eligible owner and agent do not clear it). Reads only; a
	session is never deleted or changed."""
	rows = frappe.get_all("Flow Session", fields=["owner", "agent", "source"], distinct=True)
	found = set()
	for row in rows:
		if row.get("source") == FLOW_TRIGGER_SOURCE:
			found.add(f"{row.owner} on {row.agent} (Trigger)")
		elif admission_refusal(row.owner, row.agent) is not None:
			found.add(f"{row.owner} on {row.agent}")
	return sorted(found)


def _agents_outside_allowed_set() -> list[str]:
	"""The enabled Flow Agents that are not in :data:`FLOW_ALLOWED_AGENTS`. Sorted names."""
	return sorted(
		name
		for name in frappe.get_all("Flow Agent", filters={"enabled": 1}, pluck="name")
		if name not in FLOW_ALLOWED_AGENTS
	)


def _flow_user_holders_without_pilot_role() -> list[str]:
	"""The users that hold ``Flow User`` but none of :data:`FLOW_PILOT_ROLES`. Sorted names."""
	holders = set(
		frappe.get_all("Has Role", filters={"role": FLOW_USER_ROLE, "parenttype": "User"}, pluck="parent")
	)
	if not holders:
		return []
	pilots: set[str] = set()
	for role in FLOW_PILOT_ROLES:
		pilots |= set(
			frappe.get_all("Has Role", filters={"role": role, "parenttype": "User"}, pluck="parent")
		)
	return sorted(holders - pilots)


def _system_manager_pilot_holders() -> list[str]:
	"""The users holding ``System Manager`` together with a :data:`FLOW_PILOT_ROLES` role or ``Flow User``. Sorted user names only."""

	def holders(role: str) -> set[str]:
		return set(frappe.get_all("Has Role", filters={"role": role, "parenttype": "User"}, pluck="parent"))

	managers = holders("System Manager")
	if not managers:
		return []
	pilot_holders: set[str] = set()
	for role in FLOW_PILOT_ROLES:
		pilot_holders |= holders(role)
	return sorted(managers & (pilot_holders | holders(FLOW_USER_ROLE)))


def _unapproved_model_configuration() -> list[str]:
	"""The helper (``Flow Settings.small_model``) and embedding (``Flow Knowledge Settings.embedding_model``) models when
	either is set, as ``"<doctype>.<field>: <Flow Model name>"``. The pilot requires both empty (default deny): they are
	separate inference routes with their own credentials, which the pinned session model does not cover."""
	found = []
	for doctype, field in (("Flow Settings", "small_model"), ("Flow Knowledge Settings", "embedding_model")):
		value = frappe.db.get_single_value(doctype, field)
		if value:
			found.append(f"{doctype}.{field}: {value}")
	return sorted(found)


def _models_outside_approved_set() -> list[str]:
	"""The enabled Flow Models (document names) whose provider model id is not in :data:`FLOW_APPROVED_MODELS`. Sorted.
	A pilot session can pick any enabled, readable Flow Model (``set_model``), so this lists what #52 must disable or pin."""
	rows = frappe.get_all("Flow Model", filters={"enabled": 1}, fields=["name", "model_id"])
	return sorted(row.name for row in rows if row.get("model_id") not in FLOW_APPROVED_MODELS)


def _role_profiles_with_flow_user() -> dict[str, list[str]]:
	"""Each Role Profile name with its roles, for the Flow User check. Only profiles that hold the role are read."""
	holders = frappe.get_all(
		"Has Role", filters={"role": FLOW_USER_ROLE, "parenttype": "Role Profile"}, pluck="parent"
	)
	return {name: [FLOW_USER_ROLE] for name in set(holders)}
