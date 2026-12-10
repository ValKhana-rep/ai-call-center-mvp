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

Frappe Flow sets no marker of its own on ``frappe.local``. So ACC's marker is the request path (callback) or the job
method (background job). A header, an outer URL check or a role match alone is not enough to identify every Flow
tool run; the boundary also refuses the operations Flow must never reach (approve, execute) on both paths.

This module does not import Flow, so it works on Frappe 16.56 with no Flow app installed. Tests simulate the markers
(``tests/test_flow_guard.py``).

* :func:`is_flow_origin` (C3 detection): the current request is a Flow harness callback, or the current job is a Flow
  background tool. :func:`refuse_flow_origin` is called by ``management.approve_action`` and ``execute_action``.
* :func:`refuse_flow_job` (C3, background): run from ``boundary._authorized_request`` for the in-process path.
* :func:`refuse_guest_flow_api` (C11): the guest Flow API (``frappe/flow/api/guest.py``) is refused at the boundary.
* :func:`gate` (C1, C13, C14): run from :func:`ai_call_center.boundary.enforce` on the callback. A Flow tool run by a
  principal with an ACC role may use only the fixed ACC tools in :data:`FLOW_ACC_TARGETS`, the ACC reports, and
  nothing else; every other built-in tool is refused server-side (default deny). Tool runs of Flow Triggers are refused.
* :func:`assert_flow_controls` (C11-C13): run ``after_migrate``. It flags, and never changes, the configuration that
  breaks these controls. See its docstring for the reason.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

import frappe

from ai_call_center import boundary, nod_access, nod_mcp

FLOW_CALLBACK_METHOD = "frappe.flow.daemon.callback.callback"  # frappe/flow/daemon/lifecycle.py:136-138
FLOW_BACKGROUND_METHOD = "frappe.flow.daemon.callback.run_background_tool"  # frappe/flow/daemon/callback.py (_enqueue)
FLOW_GUEST_PREFIX = "frappe.flow.api.guest."  # frappe/flow/api/guest.py: start, send, entries, can_stream
FLOW_USER_ROLE = "Flow User"  # frappe/flow/permissions.py FLOW_USER_ROLE
_FLOW_CALLBACK_PATH = re.compile(r"/api(?:/v[12])?/method/frappe\.flow\.daemon\.callback\.callback/?")
_FLOW_GUEST_PATH = re.compile(r"/api(?:/v[12])?/method/frappe\.flow\.api\.guest\.(\w+)/?")
_FUNCTION_PATH = re.compile(r"\w+(\.\w+)+")  # frappe/flow/tools/builtins.py is_function_path
FLOW_AUDIT_ACTION = "flow.tool_refused"
FLOW_JOB_AUDIT_ACTION = "flow.job_refused"
FLOW_GUEST_AUDIT_ACTION = "flow.guest_api_refused"
UNKNOWN_NAME = "(unknown)"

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
# The fixed ACC tools a Flow tool run may call, through call_api (I2b C14). execute_action is a TARGET for MCP only,
# and approve_action is not a target at all: neither is reachable from Flow, with the execute policy on or off.
FLOW_ACC_TARGETS = frozenset({nod_mcp.TICKET_DETAIL, nod_mcp.REQUEST_ACTION, nod_mcp.QUERY_REPORT})
# The one built-in tool allowed for ACC principals: run_report, and only for the ACC reports (report_refusal below).
FLOW_ACC_REPORT_TOOL = "run_report"
FLOW_CALL_TOOL = "call_api"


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


# --- detection (C3) -----------------------------------------------------------------------------------


def _flow_callback_request() -> bool:
	"""The current HTTP request is a Flow harness tool callback (path, or the ``cmd`` alias of the same method)."""
	request = getattr(frappe.local, "request", None)
	if request is None:
		return False
	if _FLOW_CALLBACK_PATH.fullmatch(getattr(request, "path", "") or ""):
		return True
	form = getattr(frappe.local, "form_dict", None)
	return isinstance(form, dict) and form.get("cmd") == FLOW_CALLBACK_METHOD


def flow_job_origin() -> bool:
	"""The current background job is a Flow background tool run (marked by :func:`mark_flow_background_job`)."""
	job = getattr(frappe.local, "job", None)
	return bool(job) and bool(job.get("flow_origin"))


def is_flow_origin() -> bool:
	"""Whether the current call is a Flow tool run: the harness callback request, or a Flow background tool job.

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
	"""The guest Flow API method this request calls (its last name segment), or None when it is not that API."""
	request = getattr(frappe.local, "request", None)
	path = getattr(request, "path", "") or ""
	match = _FLOW_GUEST_PATH.fullmatch(path)
	if match:
		return match.group(1)
	form = getattr(frappe.local, "form_dict", None)
	cmd = form.get("cmd") if isinstance(form, dict) else None
	if isinstance(cmd, str) and cmd.startswith(FLOW_GUEST_PREFIX):
		return cmd[len(FLOW_GUEST_PREFIX) :] or UNKNOWN_NAME
	return None


def refuse_guest_flow_api() -> None:
	"""C11: refuse every call to ``frappe.flow.api.guest`` (start, send, entries, can_stream), for every caller.

	Flow's guest chat runs tools as Guest without asking for approval, so it is closed at the boundary, not by
	configuration. The ``public`` flag on a Flow Agent is then inert for these calls (see :func:`assert_flow_controls`).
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
		details={"method": _short(method)},
		result_code=FlowGuestApiRefused.code,
	)


# --- allowlist (C1, C14) ------------------------------------------------------------------------------


def refusal_for(roles: Iterable[str], tool: Any, args: Any) -> str | None:
	"""The refusal reason for one Flow tool run as a user with ``roles``, or None when it may run.

	Pure (no database, no request): :func:`gate` supplies the owner's roles and the tool call. Only principals with an
	ACC role are restricted; any other user's Flow calls are left to Frappe's permissions and the other ACC hooks.

	For an ACC principal, the only tools that may run are the fixed ACC tools: ``call_api`` to one of
	:data:`FLOW_ACC_TARGETS` (``ticket_detail``, ``request_action``, and ``frappe.desk.query_report.run`` for an ACC
	report), and ``run_report`` for an ACC report. Every other built-in tool (generic reads, create, update, delete,
	``run_action``, ``execute``, dispatch, scripts, attachments, sub-agents, knowledge search, files, web, secrets,
	memory and external tools) is refused: default deny.
	"""
	if not set(roles) & ACC_ROLES:
		return None
	if not isinstance(tool, str):
		return "flow_tool_not_allowed"
	if tool == FLOW_ACC_REPORT_TOOL:
		if not isinstance(args, dict):
			return "flow_arguments_invalid"
		if set(args) - nod_mcp.REPORT_ARGUMENTS:
			return "report_argument_not_allowed"  # fail closed on any extra key, as on the call_api path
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
		return "flow_target_not_allowed"  # approve, execute, a record method, or any method outside the ACC set
	inner = args.get("args")
	if inner is None:
		inner = {}  # no arguments at all; anything present but not an object is refused below
	if not isinstance(inner, dict):
		return "flow_arguments_invalid"
	if method == nod_mcp.QUERY_REPORT:
		refusal = nod_mcp.report_refusal(inner)  # the same report and filter rules as the MCP gate
		return refusal["reason"] if refusal else None
	return None


def _session(session_id: Any) -> tuple[str, str | None] | None:
	"""The owner and source of a Flow Session, or None when Flow is not installed or the session is unknown (Flow
	refuses those itself)."""
	if not isinstance(session_id, str) or not frappe.db.exists("DocType", "Flow Session"):
		return None
	row = frappe.db.get_value("Flow Session", session_id, ["owner", "source"], as_dict=True)
	if not row or not row.owner:
		return None
	return row.owner, row.source


def gate() -> None:
	"""Run from ``boundary.enforce`` on every request. Acts only on a Flow harness tool callback, before Flow dispatches it."""
	if not boundary._has_request() or not _flow_callback_request():
		return
	payload = frappe.local.form_dict
	if not isinstance(payload, dict) or payload.get("callback_type") != "tool":
		return  # run_ended and unknown callbacks carry no tool call
	session = _session(payload.get("session_id"))
	if session is None:
		return
	owner, source = session
	tool, args = payload.get("tool"), payload.get("args")
	if source == "Trigger":
		# C13: Flow Triggers are not used while ACC is installed. Refused at run time whatever their configuration.
		_refuse_tool("flow_trigger_refused", owner=owner, tool=tool, method=None)
	reason = refusal_for(frappe.get_roles(owner), tool, args)
	if reason is None:
		return
	method = None
	if isinstance(args, dict) and tool == FLOW_CALL_TOOL:
		method = args.get("method")
	_refuse_tool(reason, owner=owner, tool=tool, method=method)


def _refuse_tool(reason: str, *, owner: str, tool: Any, method: Any) -> None:
	"""Audit the refusal in its own transaction (the request is failing), then refuse. Names only, never arguments."""
	known_method = isinstance(method, str) and method in nod_mcp.TARGETS
	details = {
		"tool": tool if isinstance(tool, str) and len(tool) <= 60 else UNKNOWN_NAME,
		"method": method if known_method else None,
		"refusal": reason,
	}
	_refuse(FlowToolRefused, FLOW_AUDIT_ACTION, actor=owner, details=details, result_code=reason)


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
	"""A method or tool name for an audit row: a short string, or None (never arguments)."""
	return name if isinstance(name, str) and len(name) <= 160 else None


# --- configuration checks (C11-C13, after_migrate) ------------------------------------------------------


def flow_trigger_violations(triggers: Iterable[str]) -> list[str]:
	"""C13: the enabled Flow Triggers while ACC is installed. Pure; the names are sorted."""
	return sorted(set(triggers))


def public_agent_violations(agents: Iterable[str]) -> list[str]:
	"""C11: the Flow Agents marked ``public`` (the guest API's agents). Pure; the names are sorted."""
	return sorted(set(agents))


def flow_user_profile_violations(profiles: dict[str, Iterable[str]]) -> list[str]:
	"""C12: the Role Profiles that include the Flow User role. ``profiles`` maps a profile name to its roles. Pure."""
	return sorted(name for name, roles in profiles.items() if FLOW_USER_ROLE in set(roles))


def assert_flow_controls() -> dict[str, list[str]]:
	"""``after_migrate`` (hooks.py): flag the configuration that would break the ACC Flow controls. Returns the findings.

	Why flag and not change: a Flow Trigger, a Public agent or a Flow User role is an administrator's decision
	recorded on the site, and migrate must not silently rewrite it. The runtime controls do not depend on this
	check: the guest API is refused at the boundary (C11), every Flow Trigger run is refused at the gate (C13), and
	the fixed ACC tool set is enforced at the gate (C14). A finding is logged as an Error Log row with the names,
	so an operator sees it on every migrate until the configuration is fixed.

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
	}
	flagged = {key: names for key, names in findings.items() if names}
	if flagged:
		frappe.log_error(
			title="ACC Flow controls: review required after migrate",
			message="\n".join(f"{key}: {', '.join(names)}" for key, names in flagged.items()),
		)
	return findings


def _role_profiles_with_flow_user() -> dict[str, list[str]]:
	"""Each Role Profile name with its roles, for the Flow User check. Only profiles that hold the role are read."""
	holders = frappe.get_all(
		"Has Role", filters={"role": FLOW_USER_ROLE, "parenttype": "Role Profile"}, pluck="parent"
	)
	return {name: [FLOW_USER_ROLE] for name in set(holders)}
