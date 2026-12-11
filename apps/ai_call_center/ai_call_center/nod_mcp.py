"""Nod MCP allowlist: the only MCP surface a Nod principal gets (council 2026-12-07, docs/12 §2.5).

Frappe's native MCP endpoint ``/api/v2/mcp`` (13 tools, document tools included, in v16.56.0 and v16.65.0) is closed to
every caller without a Nod record role: default deny (I3, docs/12 §2.5), see :func:`_refuse_native`. For a holder of a
Nod record role (:data:`ai_call_center.nod_access.NOD_RECORD_ROLES`) :func:`gate` replaces the native endpoint with a
default-deny allowlist, run by the boundary's ``auth_hooks`` (:func:`ai_call_center.boundary.enforce`) before any dispatch:

* credentials: one OAuth bearer token per person; an API key, a session cookie, or a cookie together with a bearer
  token is refused;
* principals: ``Administrator``, the AI service roles, holders of a protected-field role and mixed Nod and
  ``Agent`` / ``Agent Manager`` holders are refused;
* rate: a per-user budget (site config ``nod_mcp_rate_limit``, default 60 per minute) counts every attempt;
* protocol: ``initialize``, ``ping``, ``server/discover`` and ``tools/list`` are allowed, notifications never
  dispatch; every other protocol method is refused (JSON-RPC error, 403);
* tools: only ``call_method``, and only for the targets in :data:`TARGETS` (exact effective name, no override or
  Server Script substitution, the HTTP verb that Frappe will use must equal the pinned one); everything else is
  refused as an ``isError`` tool result carrying the compact ACC envelope;
* tools/list: a gated principal is answered with ``call_method`` alone, its description listing only the targets
  that currently work (:func:`call_method_definition`; council 2026-12-08, TOOLSELECT). Every other caller, Desk
  users included, is refused and never sees Frappe's native list (I3). The call enforcement above is unchanged by this;
* arguments: keyed targets need a valid ``idempotency_key`` (the arguments are the only place Nod sends one); the
  three MIS reports accept only the filter keys in :data:`REPORT_FILTERS`; Frappe's own report permission still
  decides access.

Every refusal writes one ``mcp_tool_refused`` audit row (``boundary.after_request``). A successful Nod read (the
team queue, ``ticket_detail``, the MIS reports) writes one ``success`` row with its exact row count and the ticket ids
it returned, never a field value (X-08, ``nod_read_audit``; this route only, a plain-REST report run is not audited); other authorized successes write none. The AI roles stay refused by :func:`ai_call_center.boundary.decline_non_app_request`.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, NamedTuple, NoReturn

import frappe
from frappe.mcp import protocol
from frappe.mcp.protocol import McpError
from frappe.mcp.transport import RequestContext
from frappe.rate_limiter import rate_limit
from frappe.utils import now_datetime

from ai_call_center import boundary, journal, nod_access
from ai_call_center.boundary import AIRequest, BoundaryError, NodMcpRefusal

TOOL = boundary.MCP_CALL_TOOL  # call_method: the only tool a gated principal may call
MCP_PATHS = (boundary.MCP_PATH, f"{boundary.MCP_PATH}/")  # Frappe's url map has strict_slashes=False
ALLOWED_PROTOCOL_METHODS = frozenset({"initialize", "ping", "server/discover", "tools/list"})
TOOLS_LIST = "tools/list"
# The refusal of every MCP request of a caller without a Nod record role (I3): the audit row's reason.
NATIVE_DENIED = "native_mcp_not_permitted"
# Set on ``frappe.local`` by :func:`_gate` for a gated principal's tools/list (value: the caller's roles); read by
# :func:`shape_tools_list`. Absent (None) for every other request.
TOOLS_LIST_FLAG = "nod_mcp_tools_list"
# Holders of these roles are refused in addition to the protected-field rule (council 2026-12-07).
MIXED_ROLES = frozenset({"Agent", "Agent Manager"})
DEFAULT_NOD_MCP_RATE_LIMIT = 60  # calls per user per minute (site config ``nod_mcp_rate_limit``)
RATE_LIMIT_SECONDS = 60

TICKET_DETAIL = "ai_call_center.api.management_read.ticket_detail"
REQUEST_ACTION = "ai_call_center.api.management.request_action"
EXECUTE_ACTION = "ai_call_center.api.management.execute_action"
QUERY_REPORT = "frappe.desk.query_report.run"
# The MIS reports and the filter keys each accepts (the only ``filters`` keys the gate lets through). Native report
# permission still decides who may run a report (E2E-17: supervisors stay denied the MIS reports).
REPORT_FILTERS: dict[str, frozenset[str]] = {
	"AI Team Queue": frozenset({"status_category", "team", "priority"}),
	"AI Operations KPIs": frozenset({"from_date", "to_date", "grouping"}),
	"AI Staffing Suggestion": frozenset({"to_date", "shift_minutes", "target_utilization"}),
}


@dataclass(frozen=True)
class Target:
	"""One ``call_method`` target: the HTTP verb Frappe must use for it (pinned), the roles the gate admits, whether
	its arguments carry an idempotency key, and whether it is a report run (native permissions) or an AI method."""

	verb: str
	roles: tuple[str, ...]
	keyed: bool = False
	report: bool = False


TARGETS: dict[str, Target] = {
	TICKET_DETAIL: Target("GET", (nod_access.SUPERVISOR_ROLE,)),
	REQUEST_ACTION: Target("POST", (nod_access.SUPERVISOR_ROLE,), keyed=True),
	EXECUTE_ACTION: Target("POST", (nod_access.SUPERVISOR_ROLE,), keyed=True),
	QUERY_REPORT: Target("POST", nod_access.NOD_RECORD_ROLES, report=True),
}
REPORT_ARGUMENTS = frozenset({"report_name", "filters"})
# execute_action over MCP is OFF unless the site config flag is truthy (owner/council condition, 2026-12-07). It is
# enabled only after the dev-test proof that the once-shown approval_id does not persist in Nod transcripts, traces
# or logs (docs/12 §2.5). Read at request time; reads and request_action are not affected.
EXECUTE_FLAG = "ai_call_center_nod_mcp_allow_execute"
EXECUTE_DISABLED = "mcp_execute_disabled"


def flag_enabled(key: str) -> bool:
	"""Strict and fail-closed site-config switch: only True, 1, "1" or "true" enable it; anything else (e.g. "0",
	"false", "", 2) does not. The one parser for every execute switch (I2b, docs/12 §2.7)."""
	value = frappe.conf.get(key)
	if isinstance(value, bool):
		return value
	if isinstance(value, int):
		return value == 1
	if isinstance(value, str):
		return value.strip().lower() in ("1", "true")
	return False


def execute_over_mcp_allowed() -> bool:
	"""The MCP-only execute gate (``EXECUTE_FLAG``). Over MCP, this AND the site-wide execute policy must both hold."""
	return flag_enabled(EXECUTE_FLAG)


# --- tools/list (council 2026-12-08, TOOLSELECT) -------------------------------------------------------

# The targets a gated principal can reach, in the order they are listed. A target is listed only when the caller
# holds one of its TARGETS roles (the gate's role_missing check); execute_action only while
# execute_over_mcp_allowed() is true; approve_action is never listed (it is refused for every Nod role).
LISTED_TARGETS = (QUERY_REPORT, TICKET_DETAIL, REQUEST_ACTION, EXECUTE_ACTION)


# One description line per MIS report, listed only when Frappe's own pre-run check admits the caller:
# ``query_report.get_report_doc``, the same check ``frappe.desk.query_report.run`` applies (``Report.is_permitted``
# with any ``Custom Role`` override, ``report`` permission on the reference DocType, and the disabled flag; E2E-17).
REPORT_LINES: dict[str, str] = {
	"AI Team Queue": "AI Team Queue (filters: status_category Open, Paused or Resolved; team; priority) lists the open "
	"tickets of your own teams, each with response_by and resolution_by dates, so it answers questions about tickets "
	"on your team, including overdue ones.",
	"AI Operations KPIs": "AI Operations KPIs (filters: from_date, to_date, grouping).",
	"AI Staffing Suggestion": "AI Staffing Suggestion (filters: to_date, shift_minutes, target_utilization).",
}


def _listed_reports() -> tuple[str, ...]:
	"""Run in the caller's request (after_request), so the permission checks see the caller. A refusal from the check
	drops the report; any other error propagates to :func:`shape_tools_list`, which fails closed."""
	from frappe.desk.query_report import get_report_doc

	listed = []
	messages = list(getattr(frappe.local, "message_log", None) or [])
	try:
		for report in REPORT_LINES:
			try:
				get_report_doc(report)
			except (frappe.PermissionError, frappe.DoesNotExistError, frappe.ValidationError):
				continue
			listed.append(report)
	finally:
		frappe.local.message_log = messages  # the refusal messages are not part of the tools/list reply
	return tuple(listed)


def _listed_targets(held: frozenset[str], reports: tuple[str, ...]) -> tuple[str, ...]:
	return tuple(
		t
		for t in LISTED_TARGETS
		if held & set(TARGETS[t].roles)
		and (t != EXECUTE_ACTION or execute_over_mcp_allowed())
		and (t != QUERY_REPORT or reports)
	)


def _target_lines(listed: tuple[str, ...], reports: tuple[str, ...]) -> list[str]:
	lines = []
	if QUERY_REPORT in listed:
		lines.append(
			f"- {QUERY_REPORT}: run a report. args: report_name and filters (only the filter keys listed). Reports: "
			+ " ".join(REPORT_LINES[r] for r in reports)
		)
	if TICKET_DETAIL in listed:
		lines.append(f"- {TICKET_DETAIL}: read one ticket. args: ticket_id.")
	if REQUEST_ACTION in listed:
		lines.append(
			f"- {REQUEST_ACTION} (keyed): propose an action for a person to approve; it does not change the ticket. "
			"args: action (reassign_ticket with args.assignee, or request_callback), target_id, args, reason, "
			"expected_version. Do not put contact details (phone numbers, e-mail addresses) in reason and do not "
			"repeat them in your replies: refer to the ticket instead. The server masks them in the stored reason."
		)
	if EXECUTE_ACTION in listed:
		lines.append(f"- {EXECUTE_ACTION} (keyed): run an approved proposal once. args: proposal_id, approval_id.")
	return lines


def call_method_definition(held: frozenset[str]) -> dict[str, Any]:
	"""The one tool a gated principal sees: ``call_method``, its method enum and description naming only the targets
	that work for the caller's roles. Read at request time, so the execute line follows the site flag."""
	reports = _listed_reports()
	listed = _listed_targets(held, reports)
	keyed = any(TARGETS[t].keyed for t in listed)
	description = "\n".join(
		[
			"Call one ACC operation by its dotted name in method, with its arguments in args. Any other name is refused."
			+ (
				" A keyed operation also needs idempotency_key in args: one key per logical operation, reused unchanged"
				" when retrying that same operation."
				if keyed
				else ""
			),
			*_target_lines(listed, reports),
		]
	)
	return {
		"name": TOOL,
		"description": description,
		"inputSchema": {
			"type": "object",
			"properties": {
				"method": {
					"type": "string",
					"enum": list(listed),
					"description": "The operation's dotted name.",
				},
				"args": {"type": "object", "description": "The operation's arguments, as the description lists them."},
			},
			"required": ["method"],
			"additionalProperties": False,
		},
		"annotations": {"destructiveHint": True},
	}


def shape_tools_list(response: Any) -> None:
	"""Answer a gated principal's successful ``tools/list`` with :func:`call_method_definition` alone. Run from
	``boundary.after_request`` (the transport has already built the response; the same shape as the ``isError``
	rewrite there). Only :func:`_gate` sets the flag, for a Nod principal; every other caller is refused by
	:func:`_refuse_native` before the transport runs. Never raises, and fails closed: a body that cannot be rebuilt
	becomes a JSON-RPC internal error, never the native list."""
	held = getattr(frappe.local, TOOLS_LIST_FLAG, None)
	if response is None or held is None or response.status_code != 200:
		return
	try:
		body = json.loads(response.get_data(as_text=True) or "null")
		result = body["result"]
		if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
			raise ValueError("not a tools/list result")
		result["tools"] = [call_method_definition(frozenset(held))]
		response.set_data(json.dumps(body))
	except Exception as exc:
		# Replace the body first: nothing after this point may leave the native list in place.
		ctx = getattr(frappe.local, "mcp_request", None)
		response.status_code = 500
		response.mimetype = "application/json"
		response.set_data(
			json.dumps(
				{
					"jsonrpc": "2.0",
					"id": getattr(ctx, "id", None),
					"error": {"code": protocol.INTERNAL_ERROR, "message": "Internal error"},
				}
			)
		)
		try:
			frappe.logger("ai_call_center.nod_mcp").error(
				f"nod mcp tools/list shaping failed: {type(exc).__qualname__}"
			)
		except Exception:
			pass  # diagnostics only; the reply is already the fail-closed error


# --- rate limit ------------------------------------------------------------------------------------


def nod_mcp_rate_limit() -> int:
	return int(frappe.conf.get("nod_mcp_rate_limit") or DEFAULT_NOD_MCP_RATE_LIMIT)


@rate_limit(
	limit=lambda: nod_mcp_rate_limit(),
	seconds=RATE_LIMIT_SECONDS,
	user_based=True,
	ip_based=False,
	endpoint="ai_call_center.nod_mcp",
)
def _count_nod_mcp_request() -> None:
	"""Native frappe.rate_limiter counter: one budget per Nod principal across every MCP attempt."""


# --- framing -----------------------------------------------------------------------------------------


def _label(name: str) -> str:
	"""A request-chosen name, recorded only when it is an allowlisted name (never the request's own text)."""
	return name if name in TARGETS or name in boundary.PUBLISHED_METHODS else boundary.UNRESOLVED_METHOD


def _set_frame(payload: dict[str, Any] | None) -> None:
	"""Set ``frappe.local.mcp_request`` before any refusal, so the transport frames it (``error_response``)."""
	version = frappe.get_request_header("MCP-Protocol-Version") or ""
	ctx = RequestContext(
		version=version if version in protocol.SUPPORTED_VERSIONS else protocol.LEGACY_VERSION
	)
	if payload is not None:
		request_id = payload.get("id")
		if type(request_id) in (str, int):
			ctx.id = request_id
		if isinstance(payload.get("method"), str):
			ctx.method = payload["method"]
	frappe.local.mcp_request = ctx


def _request_state(user: str, target: str | None) -> AIRequest:
	"""The request's audit state: the boundary's own MCP classification when it exists, else a new one."""
	req = boundary.current_request()
	if req is None or req.route != "mcp":
		req = AIRequest(
			method=target or "",
			route="mcp",
			canonical=False,
			correlation_id=boundary._correlation_id(),
			principal=user,
		)
		frappe.local.ai_request = req
	req.principal = user
	return req


def _refuse(
	reason: str,
	*,
	user: str | None = None,
	code: str = "policy_refused",
	status: int = 403,
	target: str | None = None,
	throttle: bool = False,
	tool: str | None = None,
	report: str | None = None,
) -> NoReturn:
	"""Refuse the request. A refused ``tools/call`` is an ``isError`` tool result (HTTP 200) carrying the ACC envelope;
	any other refusal, and a 429, is a JSON-RPC error with the given status. The audit row is written by
	``boundary.after_request`` from the refusal recorded on the request state. ``tool`` is recorded only when it is
	the ``call_method`` tool (callers pass it after the tool name check); any other refused tool records None.
	``report`` is recorded only when it is an allowlisted report name (never a filter value)."""
	ctx: RequestContext = frappe.local.mcp_request
	req = _request_state(user or frappe.session.user or "Guest", target)
	req.extra = {
		"tool": tool,
		"target": _label(target) if target else None,
		"refusal": reason,
	}
	if report in REPORT_FILTERS:
		req.extra["report"] = report
	error = NodMcpRefusal(
		reason, code=code, status=status, correlation_id=req.correlation_id, throttle=throttle
	)
	req.error = error
	if ctx.method == "tools/call" and not throttle and status < 500:
		raise error
	raise McpError(protocol.INVALID_REQUEST, reason, status=status)


# A refusal of a ``call_method`` call: only reached after the tool name check, so the tool is known to be call_method.
_refuse_call = functools.partial(_refuse, tool=TOOL)


# --- body ----------------------------------------------------------------------------------------------


class _DuplicateKey(ValueError):
	"""A JSON object repeats a key. Refused: the boundary and the dispatcher must read the same target."""


def _no_duplicate_keys(pairs: Iterable[tuple[str, Any]]) -> dict[str, Any]:
	result: dict[str, Any] = {}
	for key, value in pairs:
		if key in result:
			raise _DuplicateKey(key)
		result[key] = value
	return result


def _parse_body() -> dict[str, Any]:
	try:
		payload = json.loads(frappe.request.get_data(), object_pairs_hook=_no_duplicate_keys)
	except _DuplicateKey:
		_refuse("duplicate_json_key", code="invalid_request", status=400)
	except ValueError, UnicodeDecodeError:
		_refuse("invalid_body", code="invalid_request", status=400)
	if not isinstance(payload, dict):
		_refuse("invalid_body", code="invalid_request", status=400)
	return payload


# --- verb, target identity ---------------------------------------------------------------------


def derived_verb(fn: Any) -> str:
	"""The HTTP verb Frappe's ``request_method`` (frappe/mcp/tools/methods.py) runs ``fn`` with: GET when the
	function is whitelisted for GET and not for POST, otherwise the outer POST."""
	allowed = tuple(frappe.allowed_http_methods_for_whitelisted_func.get(fn, ()))
	return "GET" if "GET" in allowed and "POST" not in allowed else "POST"


def _server_script_names() -> frozenset[str]:
	from frappe.api import v2

	return frozenset(v2.get_server_script_map().get("_api", {}))


def server_script_names() -> frozenset[str]:
	"""The names API Server Scripts answer as whitelisted methods (shared with the Flow gate, ``flow_guard``)."""
	return _server_script_names()


def report_refusal(args: dict[str, Any]) -> dict[str, Any] | None:
	"""The refusal for a report run's arguments, or None when they pass. Pure (no framing, no audit): shared by the
	MCP gate (:func:`_gate`, through :func:`target_refusal`) and the Flow-origin gate
	(:mod:`ai_call_center.flow_guard`). A refusal is a dict of ``reason``, ``code``, ``status`` and, when the report is
	allowlisted, ``report``."""
	if set(args) - REPORT_ARGUMENTS:
		return {"reason": "report_argument_not_allowed", "code": "invalid_request", "status": 400}
	report = args.get("report_name")
	if not isinstance(report, str) or report not in REPORT_FILTERS:
		return {"reason": "report_not_allowed", "code": "policy_refused", "status": 403}
	filters = args.get("filters", {})
	if not isinstance(filters, dict):
		return {"reason": "report_filter_invalid", "code": "invalid_request", "status": 400, "report": report}
	if set(filters) - REPORT_FILTERS[report]:
		return {"reason": "report_filter_not_allowed", "code": "policy_refused", "status": 403, "report": report}
	for value in filters.values():
		if value is not None and not isinstance(value, str | int | float | bool):
			return {"reason": "report_filter_value_type", "code": "invalid_request", "status": 400, "report": report}
	return None


# --- shared target rules (FLOW-PARITY T1) -----------------------------------------------------------------------------
# Helpers that hold no execute logic and no HTTP-verb derivation, so the Flow gate (``flow_guard``) can run the same
# principal, target and role rules without sharing the MCP allowlist or the MCP execute policy. ``_authorize_call`` keeps,
# inline and in its current order, its TARGETS lookup, the derived HTTP-verb checks and the conditional EXECUTE_ACTION
# refusal; the refusal this module's MCP transport raises for each helper result is unchanged.


class TargetRefusal(NamedTuple):
	"""A refusal returned by the shared helpers: ``reason``, the envelope ``code``, the HTTP ``status`` and, for a report
	run, the allowlisted ``report`` name. Each transport raises it through its own refusal function."""

	reason: str
	code: str = "policy_refused"
	status: int = 403
	report: str | None = None


def principal_refusal(
	user: str, roles: set[str] | frozenset[str], *, check_enabled: bool = False
) -> str | None:
	"""The reason a principal is never a Nod or Flow principal, or None: ``Administrator``, an AI service role, a mixed
	Nod and ``Agent`` / ``Agent Manager`` holder, or a holder of a protected-field role (the order of ``_gate``). With
	``check_enabled`` a disabled account is refused last (``user_disabled``); MCP checks that inside
	:func:`target_refusal`, after its credential checks, so :func:`_gate` leaves it off."""
	if user == "Administrator":
		return "administrator_refused"
	if roles & boundary.AI_ROLES:
		return "ai_role_refused"
	if roles & MIXED_ROLES:
		return "mixed_role_refused"
	if nod_access.reads_protected_fields(user):
		return "nod_principal_reads_protected_fields"
	if check_enabled and not boundary._user_state(user, False)[0]:
		return "user_disabled"
	return None


def resolve_target(target: str) -> tuple[Any, boundary.MethodSpec | None] | TargetRefusal:
	"""The effective function and its ``REGISTRY`` spec (None for a native report runner) of an allowlisted ``target``:
	Frappe's override and Server Script substitution are not allowed, and the name must resolve."""
	if str(frappe.override_whitelisted_method(target)) != target:
		return TargetRefusal("override_rejected")
	if target in _server_script_names():
		return TargetRefusal("server_script_rejected")
	try:
		fn = frappe.get_attr(target)
	except Exception:
		return TargetRefusal("target_not_allowed")
	return fn, boundary.REGISTRY.get(fn)


def target_refusal(
	row: Target, spec: boundary.MethodSpec | None, user: str, args: dict[str, Any]
) -> tuple[str, str | None, str | None] | TargetRefusal:
	"""The static and per-principal rules of one target row, in the order ``_authorize_call`` applies them: the row and
	spec consistency (``row.verb in spec.http_methods`` and ``(spec is None) == row.report``; static, no HTTP verb is
	derived), no session-bound method, an enabled user, a held role, the report arguments for a report row and the
	idempotency key for a keyed row. Returns ``(role, report, key)`` or the refusal."""
	if spec is not None and row.verb not in spec.http_methods:
		return TargetRefusal("verb_drift", "method_not_allowed", 405)
	if (spec is None) != row.report:
		return TargetRefusal("verb_drift", "method_not_allowed", 405)
	# A session-bound method is never reached over MCP or Flow: its session binding would run outside the boundary's own
	# request path (council 2026-12-07, O-N1). Checked before boundary.authorize.
	if spec is not None and spec.session is not None:
		return TargetRefusal("session_bound_not_allowed")
	enabled, held = boundary._user_state(user, False)
	if not enabled:
		return TargetRefusal("user_disabled", "unauthenticated", 401)
	if not held & set(row.roles):
		return TargetRefusal("role_missing")
	role = next(r for r in row.roles if r in held)

	report: str | None = None
	if row.report:
		refusal = report_refusal(args)
		if refusal is not None:
			return TargetRefusal(refusal["reason"], refusal["code"], refusal["status"], refusal.get("report"))
		report = args["report_name"]  # refusals name the report, never its filter values

	key: str | None = None
	if row.keyed:
		raw = args.get("idempotency_key")
		if raw is None or raw == "":
			return TargetRefusal("idempotency_key_required", "invalid_request", 400)
		try:
			key = journal.validate_idempotency_key(raw)
		except BoundaryError:
			return TargetRefusal("idempotency_key_invalid", "invalid_request", 400)
	return role, report, key


# --- the gate ------------------------------------------------------------------------------------


def _request_payload() -> dict[str, Any] | None:
	"""The JSON-RPC body as a dict, or None. Framing only: it names the protocol method a refusal answers."""
	try:
		payload = json.loads(frappe.request.get_data() or b"null")
	except ValueError, UnicodeDecodeError:
		return None
	return payload if isinstance(payload, dict) else None


def _refuse_native(user: str) -> NoReturn:
	"""Default deny (I3, docs/12 §2.5): Frappe's native MCP is closed to every caller without a Nod record role, so
	its 13 tools (v16.56.0 and v16.65.0; the document tools included) are unreachable for it. A refused ``tools/call``
	is the same ``isError`` envelope as a Nod refusal; any other method is a JSON-RPC 403. One ``mcp_tool_refused``
	row is written by ``boundary.after_request``. A Guest is refused earlier, by Frappe's transport (401, before any
	dispatch), so :func:`gate` returns for it without reaching here."""
	payload = _request_payload()
	_set_frame(payload)
	params = payload.get("params") if payload else None
	if isinstance(params, dict) and params.get("name") == TOOL:
		arguments = params.get("arguments")
		target = arguments.get("method") if isinstance(arguments, dict) else None
		# The requested target is recorded through _label (allowlisted names only, never the request's own text).
		_refuse(NATIVE_DENIED, user=user, tool=TOOL, target=target if isinstance(target, str) else None)
	_refuse(NATIVE_DENIED, user=user)


def gate() -> None:
	"""Run from :func:`ai_call_center.boundary.enforce` on every request. Returns for everything that is not an
	MCP request, and for an authorized call of a Nod record role holder. Refuses every other MCP request of a
	logged-in caller (:func:`_refuse_native`, default deny) and raises (framed refusal) for everything a Nod holder
	may not do."""
	if not boundary._has_request() or frappe.request.path not in MCP_PATHS:
		return
	user = frappe.session.user
	if not user or user == "Guest":
		return
	roles = set(frappe.get_roles(user))
	if not roles & set(nod_access.NOD_RECORD_ROLES):
		if not frappe.get_system_settings("enable_mcp"):
			# MCP is off site-wide: Frappe's own entry point (``frappe.mcp.handle``, same setting) answers every caller
			# with its native 404 and nothing is dispatched, so the disabled-mode contract (docs/12 §2.5, docs/15,
			# ``acc_frappe_boundary.py --mcp-mode disabled``) holds. Returning here lets that 404 stand; it opens nothing.
			return
		_refuse_native(user)
	_set_frame(None)
	try:
		_gate(user, roles)
	except NodMcpRefusal, McpError:
		raise
	except Exception as exc:  # fail closed: a gate that cannot decide refuses (type only, no message: E2E-21)
		frappe.logger("ai_call_center.nod_mcp").error(f"nod mcp gate failed: {type(exc).__qualname__}")
		_refuse("gate_error", user=user)


def _oauth_grant_holds(token: str, user: str) -> bool:
	"""Whether ``token`` is an active OAuth bearer grant of ``user``: a row for this token, held by the session user,
	status Active, not yet expired. The token value is never logged or recorded."""
	if not token:
		return False
	row = frappe.db.get_value(
		"OAuth Bearer Token", {"name": token}, ["user", "status", "expiration_time"], as_dict=True
	)
	if not row or row.user != user or row.status != "Active" or not row.expiration_time:
		return False
	return now_datetime() < row.expiration_time


def _sid_supplied() -> bool:
	"""Whether the request carries a session ``sid`` in the cookie, the query string, the form or the JSON body. Frappe's
	``Session`` pops a body or form ``sid`` before the gate runs, so the raw request is inspected."""
	request = frappe.request
	if "sid" in request.cookies or "sid" in request.args or "sid" in request.form:
		return True
	try:
		body = json.loads(request.get_data() or b"null")
	except ValueError, UnicodeDecodeError:
		return False
	return isinstance(body, dict) and "sid" in body


def _gate(user: str, roles: set[str]) -> None:
	try:
		_count_nod_mcp_request()  # every attempt, allowed or refused
	except frappe.RateLimitExceededError:
		_refuse("rate_limited", user=user, code="rate_limited", status=429, throttle=True)

	if (reason := principal_refusal(user, roles)) is not None:
		_refuse(reason, user=user)

	authorization = frappe.get_request_header("Authorization", "").split(" ")
	if not (len(authorization) == 2 and authorization[0].lower() == "bearer"):
		_refuse("credential_not_oauth", user=user)
	# council O-M1: a session sid (body or form, not only the cookie) with a junk bearer resumed a Desk session, and
	# the junk bearer then passed as "a bearer". The bearer must be this user's live OAuth grant.
	if not _oauth_grant_holds(authorization[1], user):
		_refuse("credential_not_oauth", user=user)
	if _sid_supplied():
		_refuse("cookie_and_bearer", user=user)
	if frappe.request.method != "POST":
		_refuse("method_not_allowed", user=user, status=405)

	if "cmd" in frappe.local.form_dict:
		# Before body parsing (defense in depth): the legacy cmd route dispatches before MCP. Framed from the form dict
		# (Frappe's parse of the same body), so a tools/call still gets the isError envelope.
		_set_frame(frappe.local.form_dict)
		_refuse("cmd_key_refused", user=user)

	payload = _parse_body()
	_set_frame(payload)
	if "cmd" in payload:
		_refuse("cmd_key_refused", user=user)  # the cmd route would dispatch before MCP (app.py)

	method = payload.get("method")
	if not isinstance(method, str):
		_refuse("invalid_body", user=user, code="invalid_request", status=400)
	if "id" not in payload:
		# A notification: the transport answers 202 and never dispatches; only the protocol namespace may send one.
		if method.startswith("notifications/"):
			return
		_refuse("notification_not_allowed", user=user)
	if method == TOOLS_LIST:
		setattr(frappe.local, TOOLS_LIST_FLAG, frozenset(roles))  # shaped in after_request (shape_tools_list)
		return
	if method in ALLOWED_PROTOCOL_METHODS:
		return
	if method != "tools/call":
		_refuse("method_not_allowed", user=user)
	_authorize_call(user, payload)


def _authorize_call(user: str, payload: dict[str, Any]) -> None:
	params = payload.get("params")
	if not isinstance(params, dict):
		_refuse("invalid_params", user=user, code="invalid_request", status=400)
	if params.get("name") != TOOL:
		_refuse("tool_not_allowed", user=user)
	arguments = params.get("arguments")
	if not isinstance(arguments, dict):
		_refuse_call("invalid_arguments", user=user, code="invalid_request", status=400)
	if set(arguments) - {"method", "args"}:
		_refuse_call("unknown_argument", user=user, code="invalid_request", status=400)
	target = arguments.get("method")
	if not isinstance(target, str) or target not in TARGETS:
		_refuse_call("target_not_allowed", user=user)
	args = arguments.get("args", {})
	if not isinstance(args, dict):
		_refuse_call("invalid_arguments", user=user, code="invalid_request", status=400, target=target)
	row = TARGETS[target]

	# The effective target (Frappe's override and Server Script substitution are not allowed) and its verb.
	resolved = resolve_target(target)
	if isinstance(resolved, TargetRefusal):
		_refuse_call(resolved.reason, user=user, code=resolved.code, status=resolved.status, target=target)
	fn, spec = resolved
	verb = derived_verb(fn)
	if spec is not None and verb not in spec.http_methods:
		_refuse_call("verb_drift", user=user, code="method_not_allowed", status=405, target=target)
	if verb != row.verb or (spec is None) != row.report:
		_refuse_call("verb_drift", user=user, code="method_not_allowed", status=405, target=target)

	checked = target_refusal(row, spec, user, args)
	if isinstance(checked, TargetRefusal):
		_refuse_call(
			checked.reason,
			user=user,
			code=checked.code,
			status=checked.status,
			target=target,
			report=checked.report,
		)
	role, report, key = checked

	# After the role and key checks (so those refusals keep their own codes), before the method's own authorization.
	if target == EXECUTE_ACTION and not execute_over_mcp_allowed():
		_refuse_call(EXECUTE_DISABLED, user=user, code=EXECUTE_DISABLED, target=target)

	if spec is not None:
		try:
			role = boundary.authorize(user, spec)  # the AI method's own role check, session and state rules
		except BoundaryError as error:
			_refuse_call(
				error.reason, user=user, code=error.code, status=error.http_status_code, target=target
			)

	req = _request_state(user, target)
	req.role = role
	req.authorized = True
	req.spec = spec
	req.idempotency_key = key
	req.extra = {"tool": TOOL, "target": _label(target)}
	if report is not None:
		req.extra["report"] = report
