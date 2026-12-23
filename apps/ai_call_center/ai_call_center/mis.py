"""MIS-02: KPI and staffing computations behind the native Script Reports.

Governing text: document 12 §3 "MIS-02 closed acceptance list (OC-19)" and document 13 "MIS and DSS".

* Read-only. Nothing here inserts, updates or deletes a row; every source is read with
  ``frappe.get_list`` under the **calling user's** permissions (role permissions, User Permissions
  and permission query conditions such as Helpdesk's agent-team filter), with one exception:
  ``AI Session`` is read by :func:`session_rows` with ``frappe.db.sql`` (no ``ignore_permissions``),
  gated by a management role, an explicit column list and a row bound. Owner decision 2026-12-03
  (E2E-19/20): management receives authorized operational aggregates of AI Session, never records.
  Rows read there stay inside this module; reports return only counts, sums and rates.
* A missing source (DocType or custom field not installed yet, or not readable by the caller)
  never raises: the metric is ``None`` with a stated reason, so the reports work on ``main``
  before the slices that supply ``AI Session`` (SEC-02), ``Appointment.ai_cancelled_at``
  (BOOK-03, OC-6) or follow-up events (AUTO-02) have merged.
* Ratios never divide by zero: an empty denominator yields ``None`` with an explanation.
* Date ranges are half-open ``[from_date, to_date)`` calendar days in ``America/Jamaica`` (the business
  time zone). Each source is queried in the clock it is STORED in: ``AI Session`` times are naive UTC
  (``sessions.utcnow``), every other source is naive site-local (``creation``, ``scheduled_time``: the
  site's system timezone). A bound is converted explicitly per source (:func:`to_source_naive`) and a
  stored value is mapped back to a business day with the same clock (:func:`to_report_date`).
* Row reads are bounded (``MAX_SOURCE_ROWS``): a range with more rows is refused, never silently cut,
  so a figure is exact or absent.
"""

from __future__ import annotations

import datetime
import json
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, get_system_timezone, getdate, now_datetime

from ai_call_center import lifecycle, ticket_rules

METRIC_VERSION = "mis-02/v1"
REPORT_TIMEZONE = "America/Jamaica"

MANAGER_ROLE = "AI Operations Manager"
# Report.roles of both Script Reports (document 12 §3 "MIS-02"); the Report-type Dashboard Charts
# inherit them because Frappe gates a Report chart by the report's allowed roles.
MANAGEMENT_ROLES = ("System Manager", MANAGER_ROLE)

# AI Operation.kind values of the methods whose outcomes the KPIs count (document 12 §2 names).
BOOK_KIND = "booking.book"
CREATE_TICKET_KIND = "ticket.create_ticket"
# FND-02 AI Operation.status options are pending/committed/failed/unknown (no "rejected").
FINAL_BOOKING_STATUSES = ("committed", "failed")
UNCERTAIN_STATUSES = ("pending", "unknown")

# AI Session.outcome values (document 12 §2 `session.end_session`).
AI_RESOLVED = "resolved_by_ai"
ESCALATED = "escalated"
KNOWN_FINAL_OUTCOMES = ("resolved_by_ai", "escalated", "unresolved", "abandoned")

# HD Ticket.status_category values counted as backlog (Helpdesk HD Ticket Status.category).
OPEN_TICKET_CATEGORIES = ("Open", "Paused")

# Staffing defaults and limits (document 13 "DSS pilot").
DEFAULT_SHIFT_MINUTES = 480
DEFAULT_TARGET_UTILIZATION = 0.75
MAX_SHIFT_MINUTES = 1440
MIN_COMPARABLE_DAYS = 2
HISTORY_WEEKS = 4
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

GROUPINGS = ("day", "week", "total")
MAX_RANGE_DAYS = 366
# Hard bound of one source read. A read that would return more rows is refused (never truncated).
MAX_SOURCE_ROWS = 50_000

# Clock a source's datetime columns are stored in: naive site-local (Frappe ``creation``,
# ``Appointment.scheduled_time``) or naive UTC (``AI Session`` columns, ``sessions.utcnow``).
SITE_CLOCK = "site"
UTC_CLOCK = "utc"

SESSION_DOCTYPE = "AI Session"


# --- date handling ----------------------------------------------------------------------------


def jamaica_today() -> datetime.date:
	"""Current calendar date in the report timezone (patched in tests)."""
	return datetime.datetime.now(ZoneInfo(REPORT_TIMEZONE)).date()


def _clock_zone(clock: str) -> ZoneInfo:
	if clock == UTC_CLOCK:
		return ZoneInfo("UTC")
	if clock == SITE_CLOCK:
		return ZoneInfo(get_system_timezone())
	raise ValueError(f"unknown clock {clock!r}")


def to_source_naive(day: datetime.date, clock: str = SITE_CLOCK) -> datetime.datetime:
	"""Midnight of ``day`` in America/Jamaica as a naive datetime in the stored ``clock`` of a source."""
	local = datetime.datetime.combine(day, datetime.time.min, tzinfo=ZoneInfo(REPORT_TIMEZONE))
	return local.astimezone(_clock_zone(clock)).replace(tzinfo=None)


def to_system_naive(day: datetime.date) -> datetime.datetime:
	"""Midnight of ``day`` in America/Jamaica as a naive datetime in the site's system timezone."""
	return to_source_naive(day, SITE_CLOCK)


def to_utc_naive(day: datetime.date) -> datetime.datetime:
	"""Midnight of ``day`` in America/Jamaica as a naive UTC datetime (the ``AI Session`` clock)."""
	return to_source_naive(day, UTC_CLOCK)


def to_report_date(value: Any, clock: str = SITE_CLOCK) -> datetime.date:
	"""Calendar date in America/Jamaica of a naive datetime stored in ``clock``."""
	stored = get_datetime(value).replace(tzinfo=_clock_zone(clock))
	return stored.astimezone(ZoneInfo(REPORT_TIMEZONE)).date()


def parse_range(filters: dict[str, Any], default_days: int = 7) -> tuple[datetime.date, datetime.date]:
	"""Validated half-open range ``[from_date, to_date)``; defaults to the last ``default_days``."""
	to_date = getdate(filters.get("to_date")) if filters.get("to_date") else jamaica_today()
	from_date = (
		getdate(filters.get("from_date"))
		if filters.get("from_date")
		else to_date - datetime.timedelta(days=default_days)
	)
	if from_date >= to_date:
		frappe.throw(_("From Date must be before To Date (the range is [From Date, To Date))."))
	if (to_date - from_date).days > MAX_RANGE_DAYS:
		frappe.throw(_("The date range may not exceed {0} days.").format(MAX_RANGE_DAYS))
	return from_date, to_date


def period_start(day: datetime.date, grouping: str, from_date: datetime.date) -> datetime.date:
	if grouping == "day":
		return day
	if grouping == "week":  # Monday-start weeks, clipped to the range start
		return max(day - datetime.timedelta(days=day.weekday()), from_date)
	return from_date


def periods(from_date: datetime.date, to_date: datetime.date, grouping: str) -> list[datetime.date]:
	starts: list[datetime.date] = []
	day = from_date
	while day < to_date:
		start = period_start(day, grouping, from_date)
		if not starts or starts[-1] != start:
			starts.append(start)
		day += datetime.timedelta(days=1)
	return starts


# --- permission-aware source reads ----------------------------------------------------------


@dataclass
class Source:
	"""Rows of one source DocType, or the reason they are unavailable."""

	doctype: str
	rows: list[dict[str, Any]] = field(default_factory=list)
	unavailable: str | None = None
	latest_modified: datetime.datetime | None = None
	count: int | None = None  # set by count_source only


def schema_unavailable_reason(doctype: str, fields: Sequence[str] = ()) -> str | None:
	"""Why a source is absent on this site (not installed, or a field missing); no permission check."""
	if not frappe.db.exists("DocType", doctype):
		return _("source DocType {0} is not installed").format(doctype)
	meta = frappe.get_meta(doctype)
	missing = [f for f in fields if f not in ("name", "creation", "modified") and not meta.has_field(f)]
	if missing:
		return _("source field(s) {0} not present on {1}").format(", ".join(missing), doctype)
	return None


def source_unavailable_reason(doctype: str, fields: Sequence[str] = ()) -> str | None:
	reason = schema_unavailable_reason(doctype, fields)
	if reason:
		return reason
	# Role permission only: a DocShare on one record satisfies the doc-less check, but it is no right to
	# aggregate the DocType (and it does not lift permlevel field rules), so it must not make a source available.
	if not frappe.has_permission(doctype, "read", ignore_share_permissions=True):
		return _("current user may not read {0}").format(doctype)
	return None


def read_source(
	doctype: str,
	fields: Sequence[str],
	filters: list[list[Any]] | None = None,
	required_fields: Sequence[str] = (),
) -> Source:
	"""``frappe.get_list`` (caller's permissions) of ``fields``; never raises for a missing source."""
	reason = source_unavailable_reason(doctype, [*fields, *required_fields])
	if reason:
		return Source(doctype, unavailable=reason)
	rows = frappe.get_list(
		doctype,
		fields=list(dict.fromkeys([*fields, "modified"])),
		filters=filters or [],
		order_by="creation asc",
		limit_page_length=MAX_SOURCE_ROWS + 1,
	)
	if len(rows) > MAX_SOURCE_ROWS:
		frappe.throw(
			_("{0} has more than {1} rows in the range; narrow the date range.").format(
				doctype, MAX_SOURCE_ROWS
			)
		)
	latest = max((get_datetime(r["modified"]) for r in rows), default=None)
	return Source(doctype, rows=[dict(r) for r in rows], latest_modified=latest)


def count_source(doctype: str, filters: list[list[Any]], required_fields: Sequence[str] = ()) -> Source:
	"""Number of rows matching ``filters`` (one aggregate query under the caller's permissions, like the
	native Number Card); unbounded in size because only a count leaves the database."""
	reason = source_unavailable_reason(doctype, required_fields)
	if reason:
		return Source(doctype, unavailable=reason)
	logged = len(frappe.local.message_log)
	try:
		rows = frappe.get_list(
			doctype,
			fields=[{"COUNT": "name", "as": "total"}, {"MAX": "modified", "as": "latest"}],
			filters=filters,
			limit_page_length=1,
		)
	except frappe.PermissionError:
		# e.g. a permlevel-protected filter field: this one source is unavailable, the report is not
		del frappe.local.message_log[logged:]  # Frappe's error text is not part of the report
		return Source(doctype, unavailable=_("current user may not read {0}").format(doctype))
	row = rows[0] if rows else {}
	latest = get_datetime(row["latest"]) if row.get("latest") else None
	return Source(doctype, count=cint(row.get("total")), latest_modified=latest)


def range_filter(
	fieldname: str, from_date: datetime.date, to_date: datetime.date, clock: str = SITE_CLOCK
) -> list[list[Any]]:
	return [
		[fieldname, ">=", to_source_naive(from_date, clock)],
		[fieldname, "<", to_source_naive(to_date, clock)],
	]


# --- AI Session: management aggregate read (owner decision 2026-12-03, E2E-19/20) ---------------
#
# The AI Session DocType grants no role but System Manager, and the AI Operations Manager must not get
# a record-level read of it (token_hash, token_salt, verified identity). The reports need only the
# columns below, so this is the one read that does not run under the caller's permissions:
# * only after :func:`require_management_role` (System Manager, AI Operations Manager, Administrator);
# * an explicit column list, the UTC clock of ``started_at`` and the half-open range of the report;
# * ``frappe.db.sql`` (no ``ignore_permissions`` flag) with a row bound (refused, never truncated);
# * the rows are aggregated here and never returned: a report carries counts, sums and rates only.
SESSION_READ_FIELDS = ("started_at", "ended_at", "outcome", "verified_at")


def session_rows(from_date: datetime.date, to_date: datetime.date) -> Source:
	"""AI Session columns of the sessions that started in ``[from_date, to_date)`` (UTC clock)."""
	require_management_role()
	reason = schema_unavailable_reason(SESSION_DOCTYPE, SESSION_READ_FIELDS)
	if reason:
		return Source(SESSION_DOCTYPE, unavailable=reason)
	rows = frappe.db.sql(
		"""SELECT `started_at`, `ended_at`, `outcome`, `verified_at`, `modified`
		FROM `tabAI Session`
		WHERE `started_at` >= %(start)s AND `started_at` < %(end)s
		ORDER BY `started_at` ASC
		LIMIT %(limit)s""",
		{
			"start": to_source_naive(from_date, UTC_CLOCK),
			"end": to_source_naive(to_date, UTC_CLOCK),
			"limit": MAX_SOURCE_ROWS + 1,
		},
		as_dict=True,
	)
	if len(rows) > MAX_SOURCE_ROWS:
		frappe.throw(
			_("{0} has more than {1} rows in the range; narrow the date range.").format(
				SESSION_DOCTYPE, MAX_SOURCE_ROWS
			)
		)
	latest = max((get_datetime(r["modified"]) for r in rows), default=None)
	return Source(SESSION_DOCTYPE, rows=[dict(r) for r in rows], latest_modified=latest)


# --- KPI computation ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Metric:
	key: str
	label: str
	unit: str  # "count", "percent", "minutes"
	source: str
	definition: str


METRICS: tuple[Metric, ...] = (
	Metric(
		"interactions_completed",
		"Completed interactions",
		"count",
		"AI Session",
		"AI Session rows with started_at and ended_at set and ended_at > started_at, by started_at "
		"(naive UTC column, mapped to America/Jamaica days)",
	),
	Metric(
		"sessions_total",
		"AI sessions started",
		"count",
		"AI Session",
		"AI Session rows with started_at in the range (naive UTC column, mapped to America/Jamaica days)",
	),
	Metric(
		"sessions_active",
		"AI sessions not ended",
		"count",
		"AI Session",
		"rows started in the range with ended_at empty at report time (includes expired sessions that "
		"were never closed)",
	),
	Metric(
		"verification_success_rate",
		"Verification success rate",
		"percent",
		"AI Session",
		"sessions started in the range with verified_at set / all sessions started in the range",
	),
	Metric(
		"ai_resolution_rate",
		"AI resolution rate",
		"percent",
		"AI Session",
		"completed sessions with outcome resolved_by_ai / completed sessions with a known final "
		"outcome (resolved_by_ai, escalated, unresolved, abandoned). abandoned: the caller left before "
		"anything was finished, also after a plain question",
	),
	Metric(
		"escalation_rate",
		"Escalation rate",
		"percent",
		"AI Session",
		"completed sessions whose recorded outcome is escalated / completed sessions with a known final "
		"outcome. The outcome is the value the trusted runtime passed to end_session; it is not the "
		"handoff ticket status (a transfer is counted only by a handoff metric, which is not in this slice)",
	),
	Metric(
		"average_handling_minutes",
		"Average handling time (minutes)",
		"minutes",
		"AI Session",
		"mean of (ended_at - started_at) over completed sessions",
	),
	Metric(
		"follow_up_outcome",
		"Follow-up outcome",
		"count",
		"AI Operation Event",
		"defined by AUTO-02 (follow-up delivery events); not computed before that slice",
	),
	Metric(
		"booking_success_rate",
		"Confirmed booking success",
		"percent",
		"AI Operation",
		f"AI Operation kind {BOOK_KIND} with status committed / kind {BOOK_KIND} with a final "
		"status (committed, failed), by creation; pending/unknown excluded and counted",
	),
	Metric(
		"bookings_committed",
		"Bookings committed",
		"count",
		"AI Operation",
		f"AI Operation kind {BOOK_KIND} with status committed, by creation",
	),
	Metric(
		"tickets_created_by_ai",
		"Tickets created by AI",
		"count",
		"AI Operation",
		f"AI Operation kind {CREATE_TICKET_KIND} with status committed, by creation",
	),
	Metric(
		"operations_uncertain",
		"AI operations pending/unknown",
		"count",
		"AI Operation",
		"AI Operation rows with status pending or unknown, by creation",
	),
	Metric(
		"ai_actions_audited",
		"AI actions audited",
		"count",
		"AI Action Log",
		"AI Action Log rows except call.lifecycle telemetry (S1-10), by creation",
	),
	Metric(
		"call_logs",
		"Call logs",
		"count",
		"TP Call Log",
		"TP Call Log rows, by creation: one per AI call. The CRM Call Log of the same call (same lifecycle, "
		"S1-7) is NOT counted again",
	),
	Metric(
		"escalated_joined",
		"Escalated and joined by staff",
		"count",
		"AI Action Log",
		"escalation.requested rows with a staff.joined of the same call and n, by the call's first row (S1-10)",
	),
	Metric(
		"escalated_unanswered",
		"Escalated and unanswered",
		"count",
		"AI Action Log",
		"escalation.requested rows with no staff.joined of the same n (no recipients, unanswered, or the guest "
		"hung up while waiting); escalated_joined + this = escalation.requested rows (S1-10)",
	),
	Metric(
		"callbacks_pending",
		"Callbacks pending",
		"count",
		"HD Ticket",
		"HD Ticket rows in Front Desk with status Open, ai_handoff_type callback and ai_handoff_status "
		"requested, at report time; Total row only (events.md §5)",
	),
	Metric(
		"time_to_staff_join",
		"Average time to staff join",
		"seconds",
		"AI Action Log",
		"Mean staff.joined wait_ms over the calls that joined, in seconds (S1-10)",
	),
	Metric(
		"hold_time_initial",
		"Average initial hold",
		"seconds",
		"AI Action Log",
		"Mean hold.ended duration_ms of kind initial, in seconds (S1-10)",
	),
	Metric(
		"hold_time_staff",
		"Average staff hold",
		"seconds",
		"AI Action Log",
		"Mean hold.ended duration_ms of kind staff, in seconds (S1-10)",
	),
	Metric(
		"recovery_rate",
		"AI recovery rate",
		"percent",
		"AI Action Log",
		"Escalated calls with an ai.recovered row over escalated calls (S1-10)",
	),
	Metric(
		"abandon_rate",
		"Abandon rate",
		"percent",
		"AI Action Log",
		"Escalated calls ended by the guest before staff.joined over escalated calls (S1-10)",
	),
	Metric(
		"unanswered_rate",
		"Unanswered rate",
		"percent",
		"AI Action Log",
		"escalation.unanswered rows over escalation.requested rows (events.md §5, S1-10)",
	),
	Metric(
		"appointments_closed",
		"Appointments closed",
		"count",
		"Appointment",
		"Appointment rows with status Closed, by scheduled_time",
	),
	Metric(
		"appointments_closed_not_ai_cancelled",
		"Appointments closed (not AI-cancelled)",
		"count",
		"Appointment",
		"Closed appointments without ai_cancelled_at, by scheduled_time (OC-6); includes natively closed "
		"or staff-cancelled appointments, so it is NOT a count of completed visits",
	),
	Metric(
		"appointments_cancelled",
		"Appointments cancelled by AI",
		"count",
		"Appointment",
		"Closed appointments with ai_cancelled_at set (cancelled through the AI tools), by scheduled_time "
		"(OC-6); the AI tools cannot cancel a past appointment",
	),
	Metric(
		"open_ticket_backlog",
		"Open ticket backlog (as of report time)",
		"count",
		"HD Ticket",
		"HD Ticket rows with status_category Open or Paused at report time; Total row only",
	),
)
METRIC_KEYS = tuple(m.key for m in METRICS)
METRICS_BY_KEY = {m.key: m for m in METRICS}


@dataclass
class Value:
	value: float | None
	numerator: float | None = None
	denominator: float | None = None
	note: str = ""


def ratio(numerator: int, denominator: int, empty_note: str) -> Value:
	if not denominator:
		return Value(None, numerator, denominator, empty_note)
	return Value(round(100.0 * numerator / denominator, 2), numerator, denominator)


def completed_sessions(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
	out = []
	for row in rows:
		if not row.get("started_at") or not row.get("ended_at"):
			continue
		if get_datetime(row["ended_at"]) <= get_datetime(row["started_at"]):
			continue
		out.append(row)
	return out


def handling_minutes(row: dict[str, Any]) -> float:
	return (get_datetime(row["ended_at"]) - get_datetime(row["started_at"])).total_seconds() / 60.0


def session_values(sessions: list[dict[str, Any]]) -> dict[str, Value]:
	"""KPI values over completed sessions (pure; shared by the report and the unit tests)."""
	completed = completed_sessions(sessions)
	known = [s for s in completed if s.get("outcome") in KNOWN_FINAL_OUTCOMES]
	resolved = sum(1 for s in known if s.get("outcome") == AI_RESOLVED)
	escalated = sum(1 for s in known if s.get("outcome") == ESCALATED)
	no_known = _("no completed session with a known final outcome in the period")
	minutes = [handling_minutes(s) for s in completed]
	return {
		"interactions_completed": Value(len(completed)),
		"ai_resolution_rate": ratio(resolved, len(known), no_known),
		"escalation_rate": ratio(escalated, len(known), no_known),
		"average_handling_minutes": (
			Value(round(sum(minutes) / len(minutes), 2), round(sum(minutes), 2), len(minutes))
			if minutes
			else Value(None, 0, 0, _("no completed session in the period"))
		),
	}


def session_population_values(sessions: list[dict[str, Any]]) -> dict[str, Value]:
	"""Volume and verification over every session that started in the period (pure)."""
	total = len(sessions)
	return {
		"sessions_total": Value(total),
		"sessions_active": Value(sum(1 for s in sessions if not s.get("ended_at"))),
		"verification_success_rate": ratio(
			sum(1 for s in sessions if s.get("verified_at")),
			total,
			_("no AI session started in the period"),
		),
	}


def operation_values(operations: list[dict[str, Any]]) -> dict[str, Value]:
	"""KPI values over AI Operation rows (pure)."""
	book = [o for o in operations if o.get("kind") == BOOK_KIND]
	final = [o for o in book if o.get("status") in FINAL_BOOKING_STATUSES]
	committed = sum(1 for o in final if o.get("status") == "committed")
	uncertain_book = sum(1 for o in book if o.get("status") in UNCERTAIN_STATUSES)
	success = ratio(committed, len(final), _("no booking attempt with a final status in the period"))
	if uncertain_book:
		excluded = _("{0} pending/unknown booking attempt(s) excluded").format(uncertain_book)
		success.note = f"{success.note}; {excluded}" if success.note else excluded
	tickets = sum(
		1
		for o in operations
		if o.get("kind") == CREATE_TICKET_KIND and o.get("status") == "committed"
	)
	return {
		"booking_success_rate": success,
		"bookings_committed": Value(committed),
		"tickets_created_by_ai": Value(tickets),
		"operations_uncertain": Value(sum(1 for o in operations if o.get("status") in UNCERTAIN_STATUSES)),
	}


def appointment_values(appointments: list[dict[str, Any]], has_cancel_field: bool) -> dict[str, Value]:
	closed = [a for a in appointments if a.get("status") == "Closed"]
	values = {"appointments_closed": Value(len(closed))}
	if has_cancel_field:
		cancelled = sum(1 for a in closed if a.get("ai_cancelled_at"))
		values["appointments_cancelled"] = Value(cancelled)
		values["appointments_closed_not_ai_cancelled"] = Value(len(closed) - cancelled)
	else:
		note = _("Appointment.ai_cancelled_at (OC-6, BOOK-03) is not installed")
		values["appointments_cancelled"] = Value(None, note=note)
		values["appointments_closed_not_ai_cancelled"] = Value(None, note=note)
	return values


def _bucket(
	rows: list[dict[str, Any]], date_field: str, clock: str, grouping: str, from_date: datetime.date
) -> dict[datetime.date, list[dict[str, Any]]]:
	out: dict[datetime.date, list[dict[str, Any]]] = {}
	for row in rows:
		start = period_start(to_report_date(row[date_field], clock), grouping, from_date)
		out.setdefault(start, []).append(row)
	return out


# Source DocType -> (datetime field that places a row in a period, clock the field is stored in).
PERIOD_FIELDS = {
	"AI Session": ("started_at", UTC_CLOCK),
	"AI Operation": ("creation", SITE_CLOCK),
	"AI Action Log": ("creation", SITE_CLOCK),
	"TP Call Log": ("creation", SITE_CLOCK),
	"Appointment": ("scheduled_time", SITE_CLOCK),
}


def has_appointment_cancel_field() -> bool:
	return bool(
		frappe.db.exists("DocType", "Appointment")
		and frappe.get_meta("Appointment").has_field("ai_cancelled_at")
	)


# --- S1-10: call lifecycle rollups (events.md §5) ----------------------------------------------

LIFECYCLE_ACTION = lifecycle.LIFECYCLE_ACTION


def lifecycle_source(from_date: datetime.date, to_date: datetime.date) -> Source:
	"""``call.lifecycle`` rows of ``[from_date, to_date)`` (site clock), parsed to call facts.

	Read like :func:`session_rows`: the management gate, explicit columns and a row bound. ``details`` is
	a permlevel-1 field of ``AI Action Log`` (System Manager only), so AI Operations Manager cannot read it
	through ``get_list``. Only counts, sums and rates leave this module (events.md §5)."""
	require_management_role()
	reason = source_unavailable_reason("AI Action Log", ["action", "reason", "details"])
	if reason:
		return Source("AI Action Log", unavailable=reason)
	# Raw SQL on purpose: `details` is a permlevel-1 field of AI Action Log (System Manager only), so
	# frappe.get_list under the AI Operations Manager's permissions cannot return it. Gated above.
	rows = frappe.db.sql(
		"""SELECT `reason`, `details`, `creation`
		FROM `tabAI Action Log`
		WHERE `action` = %(action)s AND `creation` >= %(start)s AND `creation` < %(end)s
		ORDER BY `creation` ASC
		LIMIT %(limit)s""",
		{
			"action": LIFECYCLE_ACTION,
			"start": to_source_naive(from_date),
			"end": to_source_naive(to_date),
			"limit": MAX_SOURCE_ROWS + 1,
		},
		as_dict=True,
	)
	if len(rows) > MAX_SOURCE_ROWS:
		frappe.throw(
			_("{0} has more than {1} rows in the range; narrow the date range.").format(
				"AI Action Log", MAX_SOURCE_ROWS
			)
		)
	parsed: list[dict[str, Any]] = []
	for row in rows:
		raw = row["details"]
		details = json.loads(raw) if isinstance(raw, str) else (raw or {})
		if not isinstance(details, dict) or not details.get("call_key"):
			continue
		parsed.append(
			{
				"call_key": str(details["call_key"]),
				"seq": int(details.get("seq") or 0),
				"event": row["reason"],
				"data": details.get("data") if isinstance(details.get("data"), dict) else {},
				"creation": row["creation"],
			}
		)
	latest = max((get_datetime(r["creation"]) for r in rows), default=None)
	return Source("AI Action Log", rows=parsed, latest_modified=latest)


def group_calls(rows: list[dict[str, Any]]) -> dict[str, list[tuple[str, dict[str, Any]]]]:
	"""Per call key, its ``(event, data)`` pairs in ``seq`` order (pure)."""
	grouped: dict[str, list[dict[str, Any]]] = {}
	for row in rows:
		grouped.setdefault(row["call_key"], []).append(row)
	return {
		key: [(r["event"], r["data"]) for r in sorted(group, key=lambda r: r["seq"])]
		for key, group in grouped.items()
	}


def _bucket_calls(
	rows: list[dict[str, Any]], grouping: str, from_date: datetime.date
) -> dict[datetime.date, dict[str, list[tuple[str, dict[str, Any]]]]]:
	"""Calls per period, each call placed by the period of its first row (a call is never split)."""
	first: dict[str, datetime.datetime] = {}
	for row in rows:
		stamp = get_datetime(row["creation"])
		first[row["call_key"]] = min(first.get(row["call_key"], stamp), stamp)
	calls = group_calls(rows)
	out: dict[datetime.date, dict[str, list[tuple[str, dict[str, Any]]]]] = {}
	for key, events in calls.items():
		start = period_start(to_report_date(first[key]), grouping, from_date)
		out.setdefault(start, {})[key] = events
	return out


def _mean_seconds(values_ms: list[int], empty_note: str) -> Value:
	if not values_ms:
		return Value(None, 0, 0, empty_note)
	total_ms = sum(values_ms)
	return Value(round(total_ms / len(values_ms) / 1000.0, 2), round(total_ms / 1000.0, 2), len(values_ms))


def escalation_outcomes(calls: dict[str, list[tuple[str, dict[str, Any]]]]) -> tuple[int, int]:
	"""``(joined, unanswered)`` over every ``escalation.requested`` row (events.md §5, Council C4).

	An escalation is joined when a ``staff.joined`` of the same call carries the same ``n``; every other
	escalation is unanswered, including one the guest ended while it waited. So the two sum to the number
	of ``escalation.requested`` rows."""
	joined = unanswered = 0
	for events in calls.values():
		answered = {data.get("n") for event, data in events if event == "staff.joined"}
		for event, data in events:
			if event == "escalation.requested":
				if data.get("n") in answered:
					joined += 1
				else:
					unanswered += 1
	return joined, unanswered


def lifecycle_values(calls: dict[str, list[tuple[str, dict[str, Any]]]]) -> dict[str, Value]:
	"""Call-lifecycle KPI values over the calls of one period (pure; events.md §5)."""
	facts = [lifecycle.call_facts(events) for events in calls.values()]
	escalated = [f for f in facts if f.escalated]
	no_escalation = _("no escalated call in the period")
	no_join = _("no call joined by staff in the period")
	waits = [f.wait_ms for f in facts if f.wait_ms is not None]
	initial = [ms for f in facts for kind, ms in f.holds if kind == "initial"]
	staff = [ms for f in facts for kind, ms in f.holds if kind == "staff"]
	joined_escalations, unanswered_escalations = escalation_outcomes(calls)
	# events.md §5: unanswered rate = escalation.unanswered rows over escalation.requested rows
	names = [event for events in calls.values() for event, _data in events]
	requested_rows = names.count("escalation.requested")
	unanswered_rows = names.count("escalation.unanswered")
	return {
		"escalated_joined": Value(joined_escalations),
		"escalated_unanswered": Value(unanswered_escalations),
		"time_to_staff_join": _mean_seconds(waits, no_join),
		"hold_time_initial": _mean_seconds(initial, _("no initial hold in the period")),
		"hold_time_staff": _mean_seconds(staff, _("no staff hold in the period")),
		"recovery_rate": ratio(sum(1 for f in escalated if f.recovered), len(escalated), no_escalation),
		"abandon_rate": ratio(sum(1 for f in escalated if f.abandoned), len(escalated), no_escalation),
		"unanswered_rate": ratio(unanswered_rows, requested_rows, no_escalation),
	}


def kpi_rows(filters: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
	"""Rows ``(period x metric)`` plus a ``Total`` period, and the disclosure context."""
	from_date, to_date = parse_range(filters)
	grouping = filters.get("grouping") or "day"
	if grouping not in GROUPINGS:
		frappe.throw(_("Grouping must be one of {0}.").format(", ".join(GROUPINGS)))

	def ranged(doctype: str, fields: list[str]) -> Source:
		date_field, clock = PERIOD_FIELDS[doctype]
		return read_source(
			doctype, [*fields, date_field], range_filter(date_field, from_date, to_date, clock)
		)

	has_cancel_field = has_appointment_cancel_field()
	# events.md §5: callbacks pending is point-in-time, from HD Ticket (expected-records §3)
	callbacks = count_source(
		"HD Ticket",
		[
			["agent_group", "=", ticket_rules.FRONT_DESK],
			["status", "=", "Open"],
			["ai_handoff_type", "=", "callback"],
			["ai_handoff_status", "=", "requested"],
		],
		required_fields=["agent_group", "status", "ai_handoff_type", "ai_handoff_status"],
	)
	sources = {
		"AI Session": session_rows(from_date, to_date),
		"AI Operation": ranged("AI Operation", ["kind", "status"]),
		"AI Action Log": ranged("AI Action Log", ["action"]),
		"TP Call Log": ranged("TP Call Log", []),
		"Appointment": ranged("Appointment", ["status", *(["ai_cancelled_at"] if has_cancel_field else [])]),
		"HD Ticket": count_source(
			"HD Ticket",
			[["status_category", "in", list(OPEN_TICKET_CATEGORIES)]],
			required_fields=["status_category"],
		),
	}
	follow_up_note = _("defined and supplied by AUTO-02; not computed in MIS-02")
	lifecycle_read = lifecycle_source(from_date, to_date)  # S1-10: call.lifecycle rows, management gate
	calls_all = group_calls(lifecycle_read.rows)
	call_buckets = _bucket_calls(lifecycle_read.rows, grouping, from_date)

	def values_for(
		subset: dict[str, list[dict[str, Any]]], calls: dict[str, list[tuple[str, dict[str, Any]]]]
	) -> dict[str, Value]:
		vals: dict[str, Value] = {}
		vals.update(session_values(subset["AI Session"]))
		vals.update(session_population_values(subset["AI Session"]))
		vals.update(operation_values(subset["AI Operation"]))
		vals["ai_actions_audited"] = Value(
			sum(1 for r in subset["AI Action Log"] if r.get("action") != LIFECYCLE_ACTION)
		)
		vals.update(lifecycle_values(calls))
		vals["call_logs"] = Value(len(subset["TP Call Log"]))
		vals.update(appointment_values(subset["Appointment"], has_cancel_field))
		vals["follow_up_outcome"] = Value(None, note=follow_up_note)
		return vals

	buckets = {
		dt: _bucket(sources[dt].rows, field_name, clock, grouping, from_date)
		for dt, (field_name, clock) in PERIOD_FIELDS.items()
	}
	period_list: list[datetime.date | None] = (
		[] if grouping == "total" else list(periods(from_date, to_date, grouping))
	)
	result: list[dict[str, Any]] = []
	for start in [*period_list, None]:
		if start is None:
			subset = {dt: sources[dt].rows for dt in PERIOD_FIELDS}
			label = _("Total")
		else:
			subset = {dt: buckets[dt].get(start, []) for dt in PERIOD_FIELDS}
			label = str(start)
		vals = values_for(subset, calls_all if start is None else call_buckets.get(start, {}))
		if start is None:
			vals["open_ticket_backlog"] = Value(sources["HD Ticket"].count)
			vals["callbacks_pending"] = Value(callbacks.count, note=callbacks.unavailable or "")
		for metric in METRICS:
			if metric.key not in vals:
				continue  # the backlog is a point-in-time value: Total row only
			value = vals[metric.key]
			src = sources.get(metric.source)
			if src is not None and src.unavailable:
				value = Value(None, note=src.unavailable)
			# Long format on purpose: one row per (period, metric_key), the shape of the AI Operations KPIs
			# report (flow_transport OPERATIONS_KPIS). A wide row would need a column per metric.
			result.append(
				{
					"period": label,
					"metric": metric.label,
					"metric_key": metric.key,
					"value": value.value,
					"numerator": value.numerator,
					"denominator": value.denominator,
					"unit": metric.unit,
					"source": metric.source,
					"note": value.note,
				}
			)

	context = {
		"from_date": from_date,
		"to_date": to_date,
		"grouping": grouping,
		"timezone": REPORT_TIMEZONE,
		"system_timezone": get_system_timezone(),
		"as_of": now_datetime(),
		"metric_version": METRIC_VERSION,
		"scope": _(
			"organization, filtered by the read permissions of {0}; AI Session figures are "
			"organization-wide aggregates for management (owner decision 2026-12-03). AI Operations "
			"Manager is not team-scoped; no AI Team Supervisor role or team scope exists on this branch, "
			"so no supervisor aggregate is exposed."
		).format(frappe.session.user),
		"freshness": {
			dt: (str(src.latest_modified) if src.latest_modified else None) for dt, src in sources.items()
		},
		"unavailable": {dt: src.unavailable for dt, src in sources.items() if src.unavailable},
		"excluded": _("First-contact resolution is not reported (observation window not yet defined)."),
		"definitions": {m.key: m.definition for m in METRICS},
	}
	return result, context


CHART_METRICS = (
	"interactions_completed",
	"bookings_committed",
	"tickets_created_by_ai",
	"operations_uncertain",
	"ai_actions_audited",
	"call_logs",
)


def kpi_chart(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
	"""Per-period count series for the Report-type Dashboard Charts (``use_report_chart``).

	Metrics whose source is unavailable are left out rather than drawn as zero.
	"""
	total = _("Total")
	labels = list(dict.fromkeys(r["period"] for r in rows if r["period"] != total))
	if not labels:
		return None
	datasets = []
	for key in CHART_METRICS:
		series = {r["period"]: r for r in rows if r["metric_key"] == key and r["period"] != total}
		if any(series[p]["value"] is None for p in labels if p in series):
			continue
		datasets.append(
			{
				"name": next(m.label for m in METRICS if m.key == key),
				"values": [series[p]["value"] if p in series else 0 for p in labels],
			}
		)
	return {"data": {"labels": labels, "datasets": datasets}, "type": "bar", "fieldtype": "Int"}


# --- staffing suggestion (DSS pilot) -----------------------------------------------------------


def validate_staffing_inputs(shift_minutes: Any, target_utilization: Any) -> tuple[int, float]:
	shift = cint(shift_minutes) if shift_minutes not in (None, "") else DEFAULT_SHIFT_MINUTES
	util = flt(target_utilization) if target_utilization not in (None, "") else DEFAULT_TARGET_UTILIZATION
	if shift <= 0 or shift > MAX_SHIFT_MINUTES:
		frappe.throw(_("Shift minutes must be between 1 and {0}.").format(MAX_SHIFT_MINUTES))
	if not (0 < util <= 1):
		frappe.throw(_("Target utilization must be greater than 0 and at most 1."))
	return shift, util


def suggested_staff(
	expected_interactions: float,
	mean_handling_minutes: float,
	human_fraction: float,
	shift_minutes: int,
	target_utilization: float,
) -> tuple[float, int]:
	"""Document 13 formula: (workload minutes, ceil(workload / (shift x utilization)))."""
	workload = expected_interactions * mean_handling_minutes * human_fraction
	# Rounding before ceil keeps float noise (e.g. 2.0000000001) from adding a person.
	return workload, math.ceil(round(workload / (shift_minutes * target_utilization), 9))


def history_window(to_date: datetime.date) -> tuple[datetime.date, datetime.date]:
	"""The last four complete Monday-start weeks before ``to_date``: ``[start, end)``."""
	end = to_date - datetime.timedelta(days=to_date.weekday())
	return end - datetime.timedelta(weeks=HISTORY_WEEKS), end


def staffing_rows(
	sessions: list[dict[str, Any]],
	window: tuple[datetime.date, datetime.date],
	shift_minutes: int,
	target_utilization: float,
) -> list[dict[str, Any]]:
	"""One row per weekday (pure; the report and the unit tests call this)."""
	start, end = window
	occurrences: dict[int, list[datetime.date]] = {i: [] for i in range(7)}
	day = start
	while day < end:
		occurrences[day.weekday()].append(day)
		day += datetime.timedelta(days=1)

	by_day: dict[datetime.date, list[dict[str, Any]]] = {}
	for s in completed_sessions(sessions):
		by_day.setdefault(to_report_date(s["started_at"], UTC_CLOCK), []).append(s)

	rows = []
	for weekday in range(7):
		days = occurrences[weekday]
		day_sessions = [s for d in days for s in by_day.get(d, [])]
		days_with_data = sum(1 for d in days if by_day.get(d))
		known = [s for s in day_sessions if s.get("outcome") in KNOWN_FINAL_OUTCOMES]
		row: dict[str, Any] = {
			"weekday": WEEKDAYS[weekday],
			"comparable_days": len(days),
			"days_with_data": days_with_data,
			"sample_sessions": len(day_sessions),
			"expected_interactions": None,
			"mean_handling_minutes": None,
			"human_fraction": None,
			"workload_minutes": None,
			"suggested_staff": None,
			"note": "",
		}
		if days_with_data < MIN_COMPARABLE_DAYS:
			row["note"] = _(
				"no recommendation: fewer than {0} comparable days with completed sessions"
			).format(MIN_COMPARABLE_DAYS)
		elif not known:
			row["note"] = _("no recommendation: no session with a known final outcome")
		else:
			expected = len(day_sessions) / len(days)
			mean_minutes = sum(handling_minutes(s) for s in day_sessions) / len(day_sessions)
			fraction = sum(1 for s in known if s.get("outcome") == ESCALATED) / len(known)
			workload, staff = suggested_staff(
				expected, mean_minutes, fraction, shift_minutes, target_utilization
			)
			row.update(
				{
					"expected_interactions": round(expected, 2),
					"mean_handling_minutes": round(mean_minutes, 2),
					"human_fraction": round(fraction, 4),
					"workload_minutes": round(workload, 2),
					"suggested_staff": staff,
				}
			)
		rows.append(row)
	return rows


def staffing(filters: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
	shift, util = validate_staffing_inputs(filters.get("shift_minutes"), filters.get("target_utilization"))
	to_date = getdate(filters.get("to_date")) if filters.get("to_date") else jamaica_today()
	window = history_window(to_date)
	sessions = session_rows(window[0], window[1])
	rows = staffing_rows(sessions.rows, window, shift, util)
	if sessions.unavailable:
		for row in rows:
			row["note"] = _("no recommendation: {0}").format(sessions.unavailable)
	context = {
		"window": window,
		"shift_minutes": shift,
		"target_utilization": util,
		"timezone": REPORT_TIMEZONE,
		"as_of": now_datetime(),
		"metric_version": METRIC_VERSION,
		"source": SESSION_DOCTYPE,
		"source_unavailable": sessions.unavailable,
		"freshness": str(sessions.latest_modified) if sessions.latest_modified else None,
		"staff_on_record": staff_on_record(),
		"peak_suggested_staff": max(
			(r["suggested_staff"] for r in rows if r["suggested_staff"] is not None), default=None
		),
	}
	return rows, context


# Staff evidence for the staffing suggestion (document 13). AI sessions are not employees: the staff
# on record are the Helpdesk agents of this site, counted here and never named.
STAFF_ROLE = "Agent"  # the Helpdesk agent role (kb.KB_STAFF_ROLES); the only staff role in this branch


def staff_on_record() -> dict[str, Any]:
	"""Counts of staff evidence on this site: enabled users holding ``STAFF_ROLE`` and, where the
	``HD Agent`` DocType is installed, its rows (activity flag not read). Counts only, no names."""
	require_management_role()
	# Raw SQL on purpose: only COUNT aggregates over the Has Role and User tables; no record is read.
	users = frappe.db.sql(
		"""SELECT COUNT(DISTINCT `tabHas Role`.`parent`)
		FROM `tabHas Role`
		INNER JOIN `tabUser` ON `tabUser`.`name` = `tabHas Role`.`parent`
		WHERE `tabHas Role`.`parenttype` = 'User' AND `tabHas Role`.`role` = %s AND `tabUser`.`enabled` = 1""",
		(STAFF_ROLE,),
	)[0][0]
	hd_agents = cint(frappe.db.count("HD Agent")) if frappe.db.exists("DocType", "HD Agent") else None
	return {
		"role": STAFF_ROLE,
		"enabled_users_with_role": cint(users),
		"hd_agent_rows": hd_agents,
	}


def require_management_role() -> None:
	"""Defence in depth for direct (non-``query_report``) calls of a report ``execute``."""
	if frappe.session.user == "Administrator":
		return
	if not set(MANAGEMENT_ROLES) & set(frappe.get_roles()):
		frappe.throw(_("Not permitted to run management reports."), frappe.PermissionError)
