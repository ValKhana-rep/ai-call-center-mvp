"""Insights dashboard specifications shipped with ai_call_center (D3; R3-INSIGHTS.md section 5).

The specification in ``insights_dashboards.json`` is the reviewed definition of each MIS dashboard:
its source DocTypes, the fields it reads, the roles allowed to see it, and whether it is measured.
This module validates that file. It imports nothing from Frappe, so the root test suite
(``tests/test_insights_specs.py``) can check the file without a bench.

Fail closed: a source, field or role that is not listed here is refused. Listing a role for a source
means the Frappe permission for that role was read in this repository (see ``ROLES_READING``).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

SPEC_PATH = Path(__file__).resolve().parent / "insights_dashboards.json"
SPEC_VERSION = 1

SYSTEM_MANAGER = "System Manager"
MANAGER = "AI Operations Manager"
MANAGEMENT_ROLES = (SYSTEM_MANAGER, MANAGER)

# The only sources a shipped chart may read, each with its allowlisted fields. AI Action Log is not
# here, so it can never be shipped (L14, deploy/README.md section 5.1 rule 2).
SOURCE_FIELDS: Mapping[str, frozenset[str]] = {
	"AI Session": frozenset(
		{"name", "creation", "started_at", "ended_at", "outcome", "verified_at", "state"}
	),
	"AI Operation": frozenset({"name", "creation", "modified", "kind", "status"}),
	"HD Ticket": frozenset(
		{
			"name",
			"creation",
			"status_category",
			"priority",
			"agent_group",
			"response_by",
			"first_responded_on",
			"resolution_by",
			"resolution_date",
			"ai_handoff_status",
		}
	),
	"Appointment": frozenset({"name", "creation", "status", "scheduled_time", "ai_cancelled_at"}),
}

# Roles that may read each source at all, by Frappe permission:
# * AI Session: System Manager only (ai_session.json; mis.py SESSION_READ_FIELDS, owner decision E2E-19/20).
# * AI Operation: System Manager and AI Operations Manager (ai_operation.json; the manager reads
#   kind, status and the standard columns only, test_mis P8).
# * HD Ticket and Appointment: System Manager only until the AI Operations Manager read is checked on
#   staging. Fail closed.
ROLES_READING: Mapping[str, tuple[str, ...]] = {
	"AI Session": (SYSTEM_MANAGER,),
	"AI Operation": MANAGEMENT_ROLES,
	"HD Ticket": (SYSTEM_MANAGER,),
	"Appointment": (SYSTEM_MANAGER,),
}

# Field names that must never reach Insights, whatever the source (R3 section 5, item 7; the
# AI Session token and verified-identity columns; the AI Operation and AI Action Log detail columns).
FORBIDDEN_FIELDS = frozenset(
	{
		"token_hash",
		"token_salt",
		"verified_contact",
		"verified_customer",
		"external_session_ref",
		"service_user",
		"principal_id",
		"session_id",
		"identity_key",
		"request_fingerprint",
		"idempotency_key",
		"external_ref",
		"result_redacted",
		"last_error",
		"correlation_id",
		"events",
		"target_name",
		"actor",
		"reason",
		"details",
		"allowed_diff",
		"phone",
		"caller",
		"receiver",
		"transcript",
	}
)
FORBIDDEN_FIELD_PREFIXES = ("token_",)

AGGREGATES = frozenset({"count", "ratio", "duration_mean"})
GRAINS = frozenset({"day", "week"})
FILTER_OPERATORS = frozenset({"=", "in", "is_set", "not_set", ">=", "<"})
ALLOWED_STATUS = "available"
ALLOWED_DATA = "measured"

# Owner decisions 3 and 4 (2026-12-10). Every dashboard ships with these values, and no chart may change them:
# ordinary dashboard users get no data download (Insights Settings.allow_download is 0, enforced by
# insights_security.assert_compliant), and no AI-assistant access comes through Insights.
DOWNLOADS = "none"
AI_ASSISTANT = "off"


def load(path: Path = SPEC_PATH) -> dict[str, Any]:
	"""The shipped specification, parsed. Raises ``ValueError`` when the file is not JSON."""
	try:
		data = json.loads(path.read_text(encoding="utf-8"))
	except (OSError, ValueError) as exc:
		raise ValueError(f"cannot read {path}: {exc}") from exc
	if not isinstance(data, dict):
		raise ValueError(f"{path}: expected a JSON object")
	return data


def _forbidden(field: str) -> bool:
	return field in FORBIDDEN_FIELDS or field.startswith(FORBIDDEN_FIELD_PREFIXES)


def validate(spec: Any) -> list[str]:
	"""Every problem with ``spec``, as messages. An empty list means the specification is accepted."""
	problems: list[str] = []
	if not isinstance(spec, dict):
		return ["specification must be a JSON object"]
	if spec.get("version") != SPEC_VERSION:
		problems.append(f"version must be {SPEC_VERSION}")
	dashboards = spec.get("dashboards")
	if not isinstance(dashboards, list) or not dashboards:
		return [*problems, "dashboards must be a non-empty list"]

	seen_dashboards: set[str] = set()
	seen_charts: set[str] = set()
	for dash in dashboards:
		if not isinstance(dash, dict):
			problems.append("each dashboard must be an object")
			continue
		name = dash.get("name")
		label = f"dashboard {name!r}"
		if not isinstance(name, str) or not name.strip():
			problems.append("a dashboard needs a name")
			continue
		if name in seen_dashboards:
			problems.append(f"{label}: duplicate name")
		seen_dashboards.add(name)
		if dash.get("visibility") != "Roles":
			problems.append(f"{label}: visibility must be 'Roles' (never Public or Everyone)")
		if dash.get("run_as_owner") is not False:
			problems.append(f"{label}: run_as_owner must be false")
		if dash.get("downloads") != DOWNLOADS:
			problems.append(
				f"{label}: downloads must be '{DOWNLOADS}' (no data download for dashboard users)"
			)
		if dash.get("ai_assistant") != AI_ASSISTANT:
			problems.append(f"{label}: ai_assistant must be '{AI_ASSISTANT}' (no AI access through Insights)")
		roles = dash.get("roles")
		if not isinstance(roles, list) or not roles or not set(roles) <= set(MANAGEMENT_ROLES):
			problems.append(f"{label}: roles must be a non-empty subset of {list(MANAGEMENT_ROLES)}")
			roles = []
		charts = dash.get("charts")
		if not isinstance(charts, list) or not charts:
			problems.append(f"{label}: charts must be a non-empty list")
			continue
		for chart in charts:
			problems.extend(_chart_problems(chart, label, set(roles), seen_charts))
	return problems


def _chart_problems(chart: Any, label: str, dash_roles: set[str], seen_charts: set[str]) -> list[str]:
	if not isinstance(chart, dict):
		return [f"{label}: each chart must be an object"]
	cid = chart.get("id")
	title = chart.get("title")
	where = f"{label} / chart {cid!r}"
	problems: list[str] = []
	if not isinstance(cid, str) or not cid:
		return [f"{label}: a chart needs an id"]
	if cid in seen_charts:
		problems.append(f"{where}: duplicate chart id")
	seen_charts.add(cid)
	if not isinstance(title, str) or not title.strip():
		problems.append(f"{where}: a chart needs a title")

	source = chart.get("source")
	if source not in SOURCE_FIELDS:
		problems.append(f"{where}: source {source!r} is not an allowed source")
		return problems
	allowed = SOURCE_FIELDS[source]

	chart_roles = chart.get("roles")
	if not isinstance(chart_roles, list) or not chart_roles:
		problems.append(f"{where}: roles must be a non-empty list")
	else:
		if not set(chart_roles) <= dash_roles:
			problems.append(f"{where}: roles must be within the dashboard roles")
		if not set(chart_roles) <= set(ROLES_READING[source]):
			problems.append(f"{where}: {source} is readable by {list(ROLES_READING[source])} only")

	fields = chart.get("fields")
	if not isinstance(fields, list) or not fields:
		problems.append(f"{where}: fields must be a non-empty list")
		fields = []
	for field in fields:
		if field not in allowed or _forbidden(str(field)):
			problems.append(f"{where}: field {field!r} is not allowlisted for {source}")

	aggregate = chart.get("aggregate")
	if aggregate not in AGGREGATES:
		problems.append(f"{where}: aggregate must be one of {sorted(AGGREGATES)}")

	time_field = chart.get("time_field")
	if time_field is not None and (time_field not in allowed or _forbidden(str(time_field))):
		problems.append(f"{where}: time_field {time_field!r} is not allowlisted for {source}")

	group_by = chart.get("group_by")
	if group_by is not None and (group_by not in allowed or _forbidden(str(group_by))):
		problems.append(f"{where}: group_by {group_by!r} is not allowlisted for {source}")

	grain = chart.get("grain")
	if grain is not None and grain not in GRAINS:
		problems.append(f"{where}: grain must be one of {sorted(GRAINS)}")
	if grain is not None and time_field is None:
		problems.append(f"{where}: grain needs a time_field")

	for condition in chart.get("filters", []):
		if not isinstance(condition, dict):
			problems.append(f"{where}: each filter must be an object")
			continue
		field = condition.get("field")
		if field not in allowed or _forbidden(str(field)):
			problems.append(f"{where}: filter field {field!r} is not allowlisted for {source}")
		if condition.get("op") not in FILTER_OPERATORS:
			problems.append(f"{where}: filter operator {condition.get('op')!r} is not allowed")

	if chart.get("native_sql", False) is not False:
		problems.append(f"{where}: native SQL is admin-only and cannot be shipped")
	if chart.get("script", False) is not False:
		problems.append(f"{where}: scripts are admin-only and cannot be shipped")
	if chart.get("run_as_owner", False) is not False:
		problems.append(f"{where}: run_as_owner must be false")
	if chart.get("status") != ALLOWED_STATUS:
		problems.append(
			f"{where}: only status '{ALLOWED_STATUS}' ships; a chart that waits on data is not shipped"
		)
	if chart.get("data") != ALLOWED_DATA:
		problems.append(f"{where}: data must be '{ALLOWED_DATA}'")
	if "downloads" in chart and chart["downloads"] != DOWNLOADS:
		problems.append(f"{where}: a chart cannot change downloads from '{DOWNLOADS}'")
	if "ai_assistant" in chart and chart["ai_assistant"] != AI_ASSISTANT:
		problems.append(f"{where}: a chart cannot change ai_assistant from '{AI_ASSISTANT}'")
	return problems
