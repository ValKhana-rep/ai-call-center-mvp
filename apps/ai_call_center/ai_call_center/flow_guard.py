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

from ai_call_center import boundary, nod_access, nod_mcp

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
	}
)
# The one method a Flow ``call_api`` may reach: the ACC report runner. The earlier targets ``ticket_detail`` and
# ``request_action`` are removed (PR #45 review R1): Flow's ``call_api`` runs a covered ACC method inside the callback
# request, where the boundary has no authorized request for it (``boundary._authorized_request`` refuses it with
# ``route_not_authorized``), so they could never run. The Flow assistant is reports-only. execute_action is a TARGET for
# MCP only, and approve_action is not a target at all: neither is reachable from Flow, with the execute policy on or off.
FLOW_ACC_TARGETS = frozenset({nod_mcp.QUERY_REPORT})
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


class FlowCallbackRefused(boundary.Forbidden):
	"""The Flow callback reached by a route other than the canonical one, or without the harness token."""

	code = "flow_callback_refused"


class FlowSessionRefused(boundary.Forbidden):
	"""A Flow session of an ACC principal on an agent that enables daemon-side tools or sub-agents."""

	code = "flow_session_refused"


# --- detection (C3, C11) --------------------------------------------------------------------------------


def _request_path(request: Any) -> str:
	"""The request path as a string (empty when there is none or it is not text)."""
	path = getattr(request, "path", "")
	return path if isinstance(path, str) else ""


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
	names.discard("")
	for name in tuple(names):
		try:
			names.add(str(frappe.override_whitelisted_method(name)))
		except Exception:
			continue  # an override that cannot be resolved dispatches nothing
	return frozenset(names)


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
	ACC role are restricted; any other user's Flow calls are left to Frappe's permissions and the other ACC hooks.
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
	method = args.get("method")
	if not isinstance(method, str) or not _FUNCTION_PATH.fullmatch(method) or method not in FLOW_ACC_TARGETS:
		return (
			"flow_target_not_allowed"  # approve, execute, ticket_detail, a record method, or any other method
		)
	inner = args.get("args")
	if inner is None:
		inner = {}  # no arguments at all; anything present but not an object is refused below
	if not isinstance(inner, dict):
		return "flow_arguments_invalid"
	refusal = nod_mcp.report_refusal(inner)  # the same report and filter rules as the MCP gate
	return refusal["reason"] if refusal else None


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
	``frappe/flow/tools/builtins.py:1079-1093``), or a name that resolves to a different function. Only the ACC report
	runner :data:`nod_mcp.QUERY_REPORT` is a Flow target, so that is the function it must be."""
	try:
		if str(frappe.override_whitelisted_method(target)) != target:
			return "flow_target_replaced"
		if target in nod_mcp.server_script_names():
			return "flow_target_replaced"
		fn = frappe.get_attr(target)
		if target == nod_mcp.QUERY_REPORT:
			from frappe.desk import query_report

			return None if fn is query_report.run else "flow_target_replaced"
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


def execution_refusal(agent: Any, tool: str) -> str | None:
	"""The database-backed checks for a tool :func:`refusal_for` allowed: it is the genuine Flow built-in of its name
	(:func:`tool_identity_refusal`), and the report runner it reaches is the function Frappe would execute
	(:func:`resolved_target_refusal`). Both Flow built-ins end in the ACC report runner."""
	if not isinstance(agent, str) or not agent:
		return "flow_tool_identity_refused"
	refusal = tool_identity_refusal(_agent_tool_rows(agent), tool)
	if refusal is not None:
		return refusal
	return resolved_target_refusal(nod_mcp.QUERY_REPORT)


def _session(session_id: Any) -> tuple[str, str | None, str | None] | None:
	"""The owner, source and agent of a Flow Session, or None when Flow is not installed or the session is unknown (Flow
	refuses those itself). ``session_id`` is already known to be a non-empty string."""
	if not isinstance(session_id, str) or not frappe.db.exists("DocType", "Flow Session"):
		return None
	row = frappe.db.get_value("Flow Session", session_id, ["owner", "source", "agent"], as_dict=True)
	if not row or not row.owner:
		return None
	return row.owner, row.source, row.agent


def _clamp_report_limit(tool: str, args: Any) -> None:
	"""Clamp a ``run_report`` ``limit`` to :data:`FLOW_REPORT_MAX_LIMIT`, in the request's own arguments, before Flow
	dispatches them (the callback runs with this same ``form_dict``). Only lowers a value."""
	if tool == FLOW_ACC_REPORT_TOOL and isinstance(args, dict):
		limit = args.get("limit")
		if isinstance(limit, int) and not isinstance(limit, bool) and limit > FLOW_REPORT_MAX_LIMIT:
			args["limit"] = FLOW_REPORT_MAX_LIMIT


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
	"""Run from ``boundary.enforce`` on every request. Acts only on a request that dispatches the Flow harness callback,
	before Flow dispatches it. Order: route, harness token, payload shape, session, then the tool policy. Nothing about
	a claimed session is read or recorded until the request has proven it is the harness."""
	frappe.local.flow_report_read = None
	if not boundary._has_request() or not _flow_callback_request():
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
	if source == "Trigger":
		# C13: Flow Triggers are not used while ACC is installed. Refused at run time whatever their configuration.
		_refuse_tool("flow_trigger_refused", owner=owner, tool=tool, method=None)
	roles = frappe.get_roles(owner)
	if not set(roles) & ACC_ROLES:
		return
	user_context = payload.get("user_context")
	if user_context is not None and not isinstance(user_context, dict):
		_refuse_tool("flow_arguments_invalid", owner=owner, tool=tool, method=None)
	if user_context and user_context.get("agent") not in (None, agent):
		# A sub-agent's call (callback.py:54-59). The pilot has no sub-agents, so none may run for an ACC principal.
		_refuse_tool("flow_subagent_refused", owner=owner, tool=tool, method=None)
	method = args.get("method") if isinstance(args, dict) and tool == FLOW_CALL_TOOL else None
	reason = refusal_for(roles, tool, args)
	if reason is None:
		reason = execution_refusal(agent, str(tool))
	if reason is None and flow_masking_hook() is None:
		# Every call that reaches this point serves an ACC report (``run_report`` or ``call_api`` to the report runner),
		# and its rows go to the harness and the inference provider. Unmasked is never allowed (PR #45 review R2, Sol 1).
		reason = MASKING_UNAVAILABLE
	if reason is not None:
		_refuse_tool(reason, owner=owner, tool=tool, method=method)
	_clamp_report_limit(str(tool), args)
	# ``mode = confirm`` only builds the approval prompt: no data is served, so no read is expected.
	if payload.get("mode") in (None, "execute"):
		frappe.local.flow_report_read = _report_read_intent(owner, str(tool), args)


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


def _refuse_tool(reason: str, *, owner: str | None, tool: Any, method: Any) -> None:
	"""Audit the refusal in its own transaction (the request is failing), then refuse. Names only, never arguments.
	The tool label is recorded only when it is one of Flow's own built-in names, the method only when it is an ACC
	target; anything else is ``(unknown)``/None (a model- or caller-chosen string is never persisted). ``owner`` is
	the session owner of a session already resolved after the harness token was checked, or None."""
	known_method = isinstance(method, str) and method in nod_mcp.TARGETS
	details = {
		"tool": tool if isinstance(tool, str) and tool in FLOW_BUILTIN_TOOL_NAMES else UNKNOWN_NAME,
		"method": method if known_method else None,
		"refusal": reason,
	}
	actor = owner or frappe.session.user or "Guest"
	_refuse(FlowToolRefused, FLOW_AUDIT_ACTION, actor=actor, details=details, result_code=reason)


def _refuse(
	error: type[boundary.Forbidden],
	action: str,
	*,
	actor: str,
	details: dict[str, Any],
	result_code: str,
) -> None:
	"""Write the refusal's audit row in its own transaction, then raise ``error`` with the same stable reason code."""
	boundary._commit_audit(
		lambda: boundary.log_action(
			action=action,
			actor=actor,
			result_code=result_code,
			outcome="denied",
			reason=result_code,
			details=details,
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


def admit_flow_session(doc: Any, method: str | None = None) -> None:
	"""``before_insert`` doc_event on Flow Session (hooks.py): refuse to start a session for an ACC principal on an agent
	that enables a daemon-side tool or has sub-agents. Closes what :func:`validate_flow_agent` cannot: an agent that was
	saved before ACC, Flow's own system-generated Assistant, and a Flow Tool changed after the agent was saved. Checked
	against the current configuration on every start. Any other principal is left to Frappe's permissions, **except for a
	Flow Trigger session**.

	A session with ``source = "Trigger"`` is refused for **every** owner, before the role check (PR #45 review R2). A
	trigger renders its prompt template with the target document's fields and ``new_session`` inserts the session, which
	starts inference, before any tool callback: the callback gate would refuse only the later tool runs, after the first
	model turn already carried the document data to the provider. The trigger runs in a worker job
	(``frappe/flow/triggers/triggers.py:37-39,67``, enqueued after the commit), so the refusal fails that job only, never
	the save of the document that fired it. The session is refused before ``client.create_session`` (``lib/session.py:
	72-84``), so no daemon session and no model turn exist."""
	owner = doc.get("owner") or frappe.session.user
	if doc.get("source") == FLOW_TRIGGER_SOURCE:
		_refuse(
			FlowSessionRefused,
			FLOW_SESSION_AUDIT_ACTION,
			actor=owner or "Guest",
			details={"refusal": FLOW_TRIGGER_REFUSAL},
			result_code=FLOW_TRIGGER_REFUSAL,
		)
	if not owner or not set(frappe.get_roles(owner)) & ACC_ROLES:
		return
	agent = doc.get("agent")
	if not agent:
		return
	violations = _agent_violations(agent)
	if violations:
		_refuse(
			FlowSessionRefused,
			FLOW_SESSION_AUDIT_ACTION,
			actor=owner,
			details={"refusal": "flow_agent_scope_refused", "count": len(violations)},
			result_code="flow_agent_scope_refused",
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


def _role_profiles_with_flow_user() -> dict[str, list[str]]:
	"""Each Role Profile name with its roles, for the Flow User check. Only profiles that hold the role are read."""
	holders = frappe.get_all(
		"Has Role", filters={"role": FLOW_USER_ROLE, "parenttype": "Role Profile"}, pluck="parent"
	)
	return {name: [FLOW_USER_ROLE] for name in set(holders)}
