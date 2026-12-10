"""Frappe Flow origin guards (I2, docs/12 §2; R4 controls C1, C3, C10).

Frappe Flow (framework v16.60+, beta) runs its agents in a separate harness. When an agent calls a tool, the harness
POSTs to ``/api/method/frappe.flow.daemon.callback.callback`` with its ``X-Harness-Token``. Frappe Flow then runs the
tool as the session owner: ``frappe.set_user(session.owner)`` followed by ``tool(**args, ctx=ctx)``. The generic
``call_api`` tool runs any whitelisted method in-process with ``frappe.call`` (``frappe/flow/tools/builtins.py``).
Every Flow tool call therefore runs inside that one HTTP request, so the request path is the only reliable marker.

This module is the ACC side of that marker. It does not import Flow, so it works on Frappe 16.56 with no Flow app
installed; tests simulate the marker (see ``tests/test_flow_guard.py``).

* :func:`is_flow_origin` (C3 detection): the current HTTP request is a Flow harness tool callback.
  :func:`refuse_flow_origin` is called by ``management.approve_action`` and ``management.execute_action``. Approval
  is possible only from a native Desk request, and execution is not reachable from an agent.
* :func:`gate` (C1): run from :func:`ai_call_center.boundary.enforce` on the callback request, before Flow dispatches the
  tool. For a Nod record role holder (``AI Team Supervisor``, ``AI Operations Manager``), the callback may only call
  the methods in :data:`ai_call_center.nod_mcp.TARGETS` (the same table the MCP gate uses), with the same report
  filter rules. Every other tool is refused, default-deny. ``execute`` is always refused for these roles.
  Refusals are audited (``flow.tool_refused``) with the tool and method names, never the arguments.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

import frappe

from ai_call_center import boundary, nod_access, nod_mcp

FLOW_CALLBACK_METHOD = "frappe.flow.daemon.callback.callback"  # frappe/flow/daemon/lifecycle.py:136-138
_FLOW_CALLBACK_PATH = re.compile(r"/api(?:/v[12])?/method/frappe\.flow\.daemon\.callback\.callback/?")
_FUNCTION_PATH = re.compile(r"\w+(\.\w+)+")  # frappe/flow/tools/builtins.py is_function_path
FLOW_AUDIT_ACTION = "flow.tool_refused"
UNKNOWN_NAME = "(unknown)"

# Built-in Flow tools a Nod record role holder may run through Flow. Reads only, and run_report is checked against
# the MIS/Team report allowlist. Everything else (create/update/delete, run_action on records, execute, search over
# knowledge bases, files, memory, web, sub-agents, screen reads, secrets, custom tools) is refused (C4/C7/C8).
FLOW_NOD_READ_TOOLS = frozenset(
	{"find_doctypes", "describe", "find_apis", "describe_api", "read_records", "run_report"}
)
# Tools that call a whitelisted method: only a method in nod_mcp.TARGETS, by its dotted path (C1).
FLOW_NOD_CALL_TOOLS = frozenset({"call_api", "run_action"})


class FlowOriginRefused(boundary.Forbidden):
	"""A call that originates from Flow (an agent or a session) reached a method that only a native Desk call may use."""

	code = "flow_origin_refused"


class FlowToolRefused(boundary.Forbidden):
	"""A Flow tool call by a Nod record role holder that is outside the Nod allowlist (C1)."""

	code = "flow_tool_refused"


# --- detection (C3) -----------------------------------------------------------------------------------


def is_flow_origin() -> bool:
	"""Whether the current request is a Flow harness tool callback, the only route by which Flow runs ACC code.

	Robust for the callback as Flow 16.65.0 dispatches it (see the I2 report for file:line): the path is
	``/api/method/frappe.flow.daemon.callback.callback``, and every tool, nested ``call_api`` included, runs inside
	that request. A native Desk or MCP request, or any other route, is not a Flow origin.

	TODO(flow-marker): Flow sets no marker of its own on ``frappe.local``. If a later Flow version runs tools in a
	background job (no HTTP request), this returns False for them. Re-check against the Flow version pinned in
	``deploy/pins.json`` before a pilot, and add a marker then. Do not treat a missing request as a native call.
	"""
	request = getattr(frappe.local, "request", None)
	if request is None:
		return False
	if _FLOW_CALLBACK_PATH.fullmatch(getattr(request, "path", "") or ""):
		return True
	form = getattr(frappe.local, "form_dict", None)
	return isinstance(form, dict) and form.get("cmd") == FLOW_CALLBACK_METHOD


def refuse_flow_origin() -> None:
	"""C3: refuse the calling method when the request originates from Flow. Called first by approve/execute."""
	if is_flow_origin():
		raise FlowOriginRefused("flow_origin_refused")


# --- allowlist (C1) -------------------------------------------------------------------------------------


def refusal_for(roles: Iterable[str], tool: Any, args: Any) -> str | None:
	"""The refusal reason for one Flow tool call run as a user with ``roles``, or None when it may run.

	Pure (no database, no request): :func:`gate` supplies the owner's roles and the tool call. Only Nod record role
	holders are restricted; any other user's Flow calls are left to Frappe's permissions and ACC's hooks.
	"""
	if not set(roles) & set(nod_access.NOD_RECORD_ROLES):
		return None
	if not isinstance(tool, str):
		return "flow_tool_not_allowed"
	if tool in FLOW_NOD_READ_TOOLS:
		if tool != "run_report":
			return None
		if not isinstance(args, dict):
			return "flow_arguments_invalid"
		filters = args.get("filters")
		refusal = nod_mcp.report_refusal(
			{"report_name": args.get("report_name"), "filters": {} if filters is None else filters}
		)
		return refusal["reason"] if refusal else None
	if tool not in FLOW_NOD_CALL_TOOLS:
		return "flow_tool_not_allowed"  # default-deny: execute, writes, KB search, files, memory, web, sub-agents, ...
	if not isinstance(args, dict):
		return "flow_arguments_invalid"
	method = args.get("method") if tool == "call_api" else args.get("action")
	if not isinstance(method, str) or not _FUNCTION_PATH.fullmatch(method) or method not in nod_mcp.TARGETS:
		return "flow_target_not_allowed"  # a record action (run_action) or any method outside TARGETS
	inner = args.get("args")
	if inner is None:
		inner = {}  # no arguments at all; anything present but not an object is refused below
	if not isinstance(inner, dict):
		return "flow_arguments_invalid"
	if method == nod_mcp.QUERY_REPORT:
		refusal = nod_mcp.report_refusal(inner)  # the same report/filter rules as the MCP gate
		return refusal["reason"] if refusal else None
	return None


def _session_owner(session_id: Any) -> str | None:
	"""The owner of a Flow Session, or None when Flow is not installed or the session is unknown (Flow refuses those)."""
	if not isinstance(session_id, str) or not frappe.db.exists("DocType", "Flow Session"):
		return None
	return frappe.db.get_value("Flow Session", session_id, "owner") or None


def gate() -> None:
	"""Run from ``boundary.enforce`` on every request. Acts only on a Flow tool callback, before Flow dispatches it."""
	if not boundary._has_request() or not is_flow_origin():
		return
	payload = frappe.local.form_dict
	if not isinstance(payload, dict) or payload.get("callback_type") != "tool":
		return  # run_ended and unknown callbacks carry no tool call
	owner = _session_owner(payload.get("session_id"))
	if owner is None:
		return
	tool, args = payload.get("tool"), payload.get("args")
	reason = refusal_for(frappe.get_roles(owner), tool, args)
	if reason is None:
		return
	method = None
	if isinstance(args, dict) and tool == "call_api":
		method = args.get("method")
	elif isinstance(args, dict) and tool == "run_action":
		method = args.get("action")
	_refuse_tool(reason, owner=owner, tool=tool, method=method)


def _refuse_tool(reason: str, *, owner: str, tool: Any, method: Any) -> None:
	"""Audit the refusal in its own transaction (the request is failing), then refuse. Names only, never arguments."""
	known_method = isinstance(method, str) and method in nod_mcp.TARGETS
	details = {
		"tool": tool if isinstance(tool, str) and len(tool) <= 60 else UNKNOWN_NAME,
		"method": method if known_method else None,
		"refusal": reason,
	}
	boundary._commit_audit(
		lambda: boundary.log_action(
			action=FLOW_AUDIT_ACTION,
			actor=owner,
			result_code=reason,
			outcome="denied",
			reason=reason,
			details=details,
		)
	)
	raise FlowToolRefused(reason)
