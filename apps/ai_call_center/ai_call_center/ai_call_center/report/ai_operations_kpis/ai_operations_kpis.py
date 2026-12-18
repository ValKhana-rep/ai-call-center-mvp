"""Script Report `AI Operations KPIs` (MIS-02; document 12 §3 "MIS-02 closed acceptance list").

Read-only. Access: Report roles System Manager / AI Operations Manager plus ``report`` permission on
``AI Operation`` (both enforced natively by ``frappe.desk.query_report.get_report_doc``), and again
here for direct calls. Every metric reads its source with the caller's permissions (``mis.read_source``).
"""

from __future__ import annotations

from typing import Any

from frappe import _
from frappe.utils import escape_html

from ai_call_center import mis


def execute(filters: dict[str, Any] | None = None) -> tuple[list, list, str, dict | None, list]:
	mis.require_management_role()
	rows, context = mis.kpi_rows(dict(filters or {}))
	return columns(), rows, message(context), mis.kpi_chart(rows), summary(rows)


def columns() -> list[dict[str, Any]]:
	return [
		{"fieldname": "period", "label": _("Period"), "fieldtype": "Data", "width": 110},
		{"fieldname": "metric", "label": _("Metric"), "fieldtype": "Data", "width": 260},
		{"fieldname": "metric_key", "label": _("Metric Key"), "fieldtype": "Data", "width": 180},
		{"fieldname": "value", "label": _("Value"), "fieldtype": "Float", "precision": 2, "width": 100},
		{
			"fieldname": "numerator",
			"label": _("Numerator"),
			"fieldtype": "Float",
			"precision": 2,
			"width": 100,
		},
		{
			"fieldname": "denominator",
			"label": _("Denominator"),
			"fieldtype": "Float",
			"precision": 2,
			"width": 110,
		},
		{"fieldname": "unit", "label": _("Unit"), "fieldtype": "Data", "width": 80},
		{"fieldname": "source", "label": _("Source"), "fieldtype": "Data", "width": 140},
		{"fieldname": "note", "label": _("Note"), "fieldtype": "Data", "width": 360},
	]


def message(context: dict[str, Any]) -> str:
	unavailable = "; ".join(f"{dt}: {why}" for dt, why in context["unavailable"].items()) or _("none")
	freshness = "; ".join(f"{dt}: {ts or _('no rows')}" for dt, ts in context["freshness"].items())
	parts = [
		_("Range [{0}, {1}) in {2} (system timezone {3}), grouping {4}.").format(
			context["from_date"],
			context["to_date"],
			context["timezone"],
			context["system_timezone"],
			context["grouping"],
		),
		_("As of {0}. Metric definitions {1}. Scope: {2}.").format(
			context["as_of"], context["metric_version"], context["scope"]
		),
		_("Latest source modification: {0}.").format(freshness),
		_("Unavailable sources: {0}.").format(unavailable),
		context["excluded"],
	]
	return "<br>".join(escape_html(str(p)) for p in parts)


def summary(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
	keys = (
		"bookings_committed",
		"booking_success_rate",
		"tickets_created_by_ai",
		"open_ticket_backlog",
		"escalated_joined",  # S1-10 lifecycle metrics (events.md §5), aggregates only
		"escalated_unanswered",
		"callbacks_pending",
	)
	total = {r["metric_key"]: r for r in rows if r["period"] == _("Total")}
	out = []
	for key in keys:
		row = total.get(key)
		if row is None:
			continue
		out.append(
			{
				"label": row["metric"],
				"value": row["value"] if row["value"] is not None else _("n/a"),
				"datatype": "Float" if row["value"] is not None else "Data",
				"indicator": "Blue",
			}
		)
	return out
