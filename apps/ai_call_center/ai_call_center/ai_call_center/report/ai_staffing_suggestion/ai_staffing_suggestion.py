"""Script Report `AI Staffing Suggestion` (MIS-02 DSS pilot; document 13 "DSS pilot").

An explainable planning estimate, not a staffing decision: read-only, writes nothing and changes no
schedule, shift, employee or assignment record. Same access rules as `AI Operations KPIs`.

Formula (per weekday over the last four complete Monday-start weeks before To Date, America/Jamaica):
    expected interactions = completed AI Sessions on that weekday / occurrences of the weekday
    mean handling minutes = mean(ended_at - started_at) over those sessions
    human-handled fraction = escalated / sessions with a known final outcome
    workload minutes = expected interactions x mean handling minutes x human-handled fraction
    suggested staff = ceil(workload minutes / (shift_minutes x target_utilization))
No recommendation unless at least two occurrences of the weekday have completed sessions.
"""

from __future__ import annotations

from typing import Any

from frappe import _
from frappe.utils import escape_html

from ai_call_center import mis, nod_read_audit


def execute(filters: dict[str, Any] | None = None) -> tuple[list, list, str]:
	mis.require_management_role()
	rows, context = mis.staffing(dict(filters or {}))
	nod_read_audit.note_read(row_count=len(rows))  # X-08: an aggregate report records its row count only
	return columns(), rows, message(context)


def columns() -> list[dict[str, Any]]:
	return [
		{"fieldname": "weekday", "label": _("Weekday"), "fieldtype": "Data", "width": 100},
		{"fieldname": "comparable_days", "label": _("Comparable Days"), "fieldtype": "Int", "width": 120},
		{"fieldname": "days_with_data", "label": _("Days With Data"), "fieldtype": "Int", "width": 120},
		{"fieldname": "sample_sessions", "label": _("Sample Sessions"), "fieldtype": "Int", "width": 120},
		{
			"fieldname": "expected_interactions",
			"label": _("Expected Interactions"),
			"fieldtype": "Float",
			"precision": 2,
			"width": 150,
		},
		{
			"fieldname": "mean_handling_minutes",
			"label": _("Mean Handling Minutes"),
			"fieldtype": "Float",
			"precision": 2,
			"width": 160,
		},
		{
			"fieldname": "human_fraction",
			"label": _("Human-handled Fraction"),
			"fieldtype": "Float",
			"precision": 4,
			"width": 160,
		},
		{
			"fieldname": "workload_minutes",
			"label": _("Workload Minutes"),
			"fieldtype": "Float",
			"precision": 2,
			"width": 130,
		},
		{"fieldname": "suggested_staff", "label": _("Suggested Staff"), "fieldtype": "Int", "width": 120},
		{"fieldname": "note", "label": _("Note"), "fieldtype": "Data", "width": 360},
	]


def message(context: dict[str, Any]) -> str:
	start, end = context["window"]
	peak_staff = context.get("peak_suggested_staff")
	peak = str(peak_staff) if peak_staff is not None else _("none (no weekday has enough data)")
	parts = [
		_("Planning estimate only; it changes no schedule or staffing record."),
		_("History [{0}, {1}) in {2}: the last four complete Monday-start weeks before To Date.").format(
			start, end, context["timezone"]
		),
		_(
			"Assumptions: shift {0} minutes, target utilization {1}; at least {2} comparable days with data."
		).format(context["shift_minutes"], context["target_utilization"], mis.MIN_COMPARABLE_DAYS),
		_("Source {0}: {1}. Latest source modification: {2}. As of {3}, definitions {4}.").format(
			context["source"],
			context["source_unavailable"] or _("available"),
			context["freshness"] or _("no rows"),
			context["as_of"],
			context["metric_version"],
		),
		_(
			"suggested staff = ceil(expected interactions x mean handling minutes x human-handled fraction"
			" / (shift minutes x target utilization))"
		),
		_(
			"Assumptions (disclosed): expected interactions = completed AI sessions per occurrence of the"
			" weekday; each escalated session needs one human for its whole handling time; the four-week"
			" window is representative of the coming week."
		),
		_("Staff evidence: {0}.").format(_staff_text(context.get("staff_on_record"))),
		_(
			"AI sessions are not staff and are not counted as available employees. Peak suggested staff:"
			" {0}. Compare it with the staff on record before any roster change."
		).format(peak),
	]
	return "<br>".join(escape_html(str(p)) for p in parts)


def _staff_text(staff: dict[str, Any] | None) -> str:
	if not staff:
		return _("not read")
	hd = staff.get("hd_agent_rows")
	hd_text = _("HD Agent DocType not installed") if hd is None else _("{0} HD Agent row(s)").format(hd)
	return _("{0} enabled user(s) with role {1}; {2}").format(
		staff.get("enabled_users_with_role", 0), staff.get("role"), hd_text
	)
