"""Flow parity, Part A: the pure pieces of the Flow transport (FLOW-PARITY-DESIGN §1.2a, §2.2, T5 to T7, T17).

No ``frappe`` import, so the root suite loads it by path. Nothing here reads a request, a database or a session; the
Frappe-side callers (``boundary``, ``flow_guard``) supply the values.

* :func:`flow_args_fp` (R3-1, §1.2a): the one argument fingerprint. ``boundary.flow_args_fp`` is the same function with
  the boundary's transport-field set, and both the gate (T5, over the validated ``inner``) and the method wrapper (T7,
  over the wrapper's kwargs after the key is popped) use it, so the authorization binds to exactly the arguments that run.
* :data:`FLOW_RESULT_FIELDS`, :data:`FLOW_REPORT_COLUMNS`, :data:`REPORT_ENVELOPE_KEYS` (§2.2): the published egress field
  set of every Flow-reachable producer. :func:`result_shape_refusal` (T17) checks a successful callback result against it
  and never rewrites anything: a result of any other shape is replaced by the code-only error body ``flow_result_shape``.
* :data:`ERROR_RESULT_SHAPE` is the one code of a shape failure.

The Flow tool result wire format (Frappe v16.65.0, ``frappe/flow/daemon/callback.py:_dispatch`` and
``frappe/flow/tools/builtins.py``): the callback answers ``{"message": {"content": <json text>, "is_error": false}}``.
For ``run_report`` the text is ``{"columns": [{fieldname, label}], "row_count", "total_row"?, "rows": [{fieldname: value}],
"available_filters"?}`` (``builtins.py:334-348``). For ``call_api`` it is ``{"action", "title", "result"}`` (``builtins.py:
1098``), and ``result`` is what the method returned: ``query_report.run``'s dict for the report runner, and the boundary's
``{"status", "correlation_id", "operation_id"?, "data"}`` envelope (``boundary.ai_method``) for an ACC method, whose ``data``
is the producer's fixed field set.

On the Flow route the ``ticket_detail`` assignee lists (``assigned_to``, ``assignable``) hold only opaque agent aliases
(option B), never a user id or an e-mail address; :func:`method_content_refusal` enforces that at egress (T17).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Mapping
from typing import Any

ERROR_RESULT_SHAPE = "flow_result_shape"
# A tuple constant, not ``except A, B``: the root suite loads this module under Python 3.12 (PEP 758 is 3.14 syntax).
_PARSE_ERRORS = (ValueError, RecursionError)

TICKET_DETAIL = "ai_call_center.api.management_read.ticket_detail"
TICKET_CONTEXT = "ai_call_center.api.management_read.ticket_context"
REQUEST_ACTION = "ai_call_center.api.management.request_action"
QUERY_REPORT = "frappe.desk.query_report.run"

TEAM_QUEUE = "AI Team Queue"
OPERATIONS_KPIS = "AI Operations KPIs"
STAFFING = "AI Staffing Suggestion"

IDEMPOTENCY_KEY = "idempotency_key"

AGENT_ALIAS_PREFIX = "agent-"
AGENT_ALIAS_ALPHABET = "bcdfghjkmnpqrstvwxz"  # no vowels (no digit word), no digits (no masker match)
AGENT_ALIAS_LENGTH = 10
AGENT_ALIAS_PATTERN = re.compile(r"agent-[bcdfghjkmnpqrstvwxz]{10}")


def is_agent_alias(value: Any) -> bool:
	return isinstance(value, str) and AGENT_ALIAS_PATTERN.fullmatch(value) is not None


# --- the argument fingerprint (§1.2a) ---------------------------------------------------------------------------------


def flow_args_fp(args: Mapping[str, Any], transport_fields: Collection[str] = ("cmd",)) -> str:
	"""``sha256`` of the canonical JSON of ``args`` without ``idempotency_key`` and without the transport fields.

	Values are used exactly as received: no parsing, defaulting or coercion. A value that is not JSON-serialisable (or a
	non-finite float) raises, and the caller refuses the call. The key is outside the fingerprint on purpose and is bound
	separately (T7 step 2)."""
	cleaned = {k: v for k, v in args.items() if k != IDEMPOTENCY_KEY and k not in transport_fields}
	canonical = json.dumps(
		cleaned, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
	)
	return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --- the published field sets (§2.2) ----------------------------------------------------------------------------------

NEXT_APPOINTMENT_FIELDS = frozenset({"starts_at", "service_code"})

# What the ``data`` of an ACC method's envelope may carry, per producer. Revision 3.3 removed ``open_tickets`` and
# ``open_tickets_truncated``; they are in no set, so a producer that adds them is refused.
FLOW_RESULT_FIELDS: dict[str, frozenset[str]] = {
	TICKET_DETAIL: frozenset(
		{
			"ticket_id",
			"subject",
			"status",
			"status_category",
			"priority",
			"ticket_type",
			"team",
			"response_by",
			"resolution_by",
			"first_responded_on",
			"resolution_date",
			"assigned_to",
			"assignable",
			"created",
			"version",
			"as_of",
		}
	),
	REQUEST_ACTION: frozenset({"proposal_id", "status", "summary", "expires_at"}),
	TICKET_CONTEXT: frozenset(
		{
			"ticket_id",
			"customer_on_file",
			"contact_preference",
			"last_ticket_activity_on",
			"next_appointment",
			"as_of",
		}
	),
}
# The nested field set of a result key whose value is itself an object (``None`` is always allowed for it).
FLOW_NESTED_FIELDS: dict[tuple[str, str], frozenset[str]] = {
	(TICKET_CONTEXT, "next_appointment"): NEXT_APPOINTMENT_FIELDS,
}
# Result keys whose value must be a list of agent aliases (option B): never a user id or an e-mail address.
FLOW_ALIAS_LIST_FIELDS: dict[str, frozenset[str]] = {TICKET_DETAIL: frozenset({"assigned_to", "assignable"})}
# The keys of the boundary envelope an ACC method returns (``boundary.ai_method``): ``data`` is the producer's fields.
ENVELOPE_KEYS = frozenset({"status", "correlation_id", "operation_id", "data"})
REQUIRED_ENVELOPE_KEYS = frozenset({"status", "correlation_id", "data"})

FLOW_REPORT_COLUMNS: dict[str, frozenset[str]] = {
	TEAM_QUEUE: frozenset(
		{
			"ticket",
			"subject",
			"status",
			"status_category",
			"priority",
			"ticket_type",
			"team",
			"response_by",
			"resolution_by",
			"modified",
		}
	),
	OPERATIONS_KPIS: frozenset(
		{"period", "metric", "metric_key", "value", "numerator", "denominator", "unit", "source", "note"}
	),
	STAFFING: frozenset(
		{
			"weekday",
			"comparable_days",
			"days_with_data",
			"sample_sessions",
			"expected_interactions",
			"mean_handling_minutes",
			"human_fraction",
			"workload_minutes",
			"suggested_staff",
			"note",
		}
	),
}
# The top-level keys ``frappe.desk.query_report.run`` returns for the three reports (Revision 3.1; query_report.py:189-197,
# :354). ``message``, ``chart`` and ``report_summary`` are produced by ACC's own report code and are swept by EGR-05.
# ``custom_filters``, ``snapshot_report``, ``snapshot_at``, ``prepared_report``, ``doc`` and ``error`` are NOT here, so they
# are refused if they ever appear.
REPORT_ENVELOPE_KEYS = frozenset(
	{
		"result",
		"columns",
		"message",
		"chart",
		"report_summary",
		"skip_total_row",
		"status",
		"execution_time",
		"add_total_row",
	}
)
# What Flow's own ``run_report`` built-in returns (``frappe/flow/tools/builtins.py:334-348``).
RUN_REPORT_KEYS = frozenset({"columns", "row_count", "total_row", "rows", "available_filters"})
CALL_API_RESULT_KEYS = frozenset({"action", "title", "result"})
MESSAGE_KEYS = frozenset({"content", "is_error"})


def _is_dict(value: Any) -> bool:
	return isinstance(value, dict)


def _column_names(columns: Any, allowed: frozenset[str]) -> list[str] | None:
	"""The fieldnames of a report's ``columns`` when all are in ``allowed``, else None."""
	if not isinstance(columns, list):
		return None
	names: list[str] = []
	for column in columns:
		name = column.get("fieldname") if isinstance(column, dict) else None
		if not isinstance(name, str) or name not in allowed:
			return None
		names.append(name)
	return names


def _rows_ok(rows: Any, names: list[str], allowed: frozenset[str]) -> bool:
	"""Each row is a dict whose keys are within the allowed columns, or a positional list of the columns' length."""
	if rows is None:
		return True
	if not isinstance(rows, list):
		return False
	for row in rows:
		if isinstance(row, dict):
			if set(row) - allowed:
				return False
		elif isinstance(row, list):
			if len(row) != len(names):
				return False
		else:
			return False
	return True


def report_content_refusal(content: Any, report: str, *, via_call_api: bool) -> bool:
	"""True when ``content`` (the parsed tool-result text of a report run) is NOT the published shape of ``report``."""
	allowed = FLOW_REPORT_COLUMNS.get(report)
	if allowed is None or not _is_dict(content):
		return True
	if via_call_api:
		if set(content) != CALL_API_RESULT_KEYS or not isinstance(content["action"], str):
			return True
		result = content["result"]
		if not _is_dict(result) or set(result) - REPORT_ENVELOPE_KEYS:
			return True
		names = _column_names(result.get("columns"), allowed)
		if names is None:
			return True
		return not _rows_ok(result.get("result"), names, allowed)
	if set(content) - RUN_REPORT_KEYS:
		return True
	names = _column_names(content.get("columns"), allowed)
	if names is None:
		return True
	if not _rows_ok(content.get("rows"), names, allowed):
		return True
	total = content.get("total_row")
	return total is not None and not _rows_ok([total], names, allowed)


def method_content_refusal(content: Any, target: str) -> bool:
	"""True when ``content`` (the parsed tool-result text of a ``call_api`` to an ACC method) is NOT the published shape."""
	fields = FLOW_RESULT_FIELDS.get(target)
	if fields is None or not _is_dict(content) or set(content) != CALL_API_RESULT_KEYS:
		return True
	envelope = content["result"]
	if not _is_dict(envelope):
		return True
	keys = set(envelope)
	if keys - ENVELOPE_KEYS or not REQUIRED_ENVELOPE_KEYS <= keys:
		return True
	data = envelope["data"]
	if not _is_dict(data) or set(data) != fields:
		return True
	for (producer, key), nested_fields in FLOW_NESTED_FIELDS.items():
		nested = data.get(key)
		if (
			producer == target
			and nested is not None
			and (not _is_dict(nested) or set(nested) != nested_fields)
		):
			return True
	for key in FLOW_ALIAS_LIST_FIELDS.get(target, frozenset()):
		value = data.get(key)
		if not isinstance(value, list) or not all(is_agent_alias(item) for item in value):
			return True
	return False


def result_shape_refusal(parsed: Any, tool: Any, args: Any) -> bool:
	"""T17: True when a successful Flow tool callback (``parsed`` is the response body) must be replaced by the
	``flow_result_shape`` error body. ``tool`` and ``args`` are the callback's own (the gate already validated them).

	Anything that cannot be read as the published shape is a failure, including unparseable content and plain text where
	JSON is expected. Only the two Flow built-ins an ACC principal may use are checked (every other tool was refused at the
	gate)."""
	if tool not in ("run_report", "call_api"):
		return False
	if not isinstance(args, dict):
		return True  # fail closed: the gate validated the arguments, so a non-object here is not a call it allowed
	message = parsed.get("message") if isinstance(parsed, dict) else None
	if not isinstance(message, dict) or set(message) != MESSAGE_KEYS or message.get("is_error") is not False:
		return True
	text = message.get("content")
	if not isinstance(text, str):
		return True
	try:
		content = json.loads(text)
	except _PARSE_ERRORS:
		return True
	if tool == "run_report":
		report = args.get("report_name")
		return not isinstance(report, str) or report_content_refusal(content, report, via_call_api=False)
	target = args.get("method")
	if not isinstance(target, str):
		return True
	if target == QUERY_REPORT:
		inner = args.get("args")
		report = inner.get("report_name") if isinstance(inner, dict) else None
		return not isinstance(report, str) or report_content_refusal(content, report, via_call_api=True)
	return method_content_refusal(content, target)
