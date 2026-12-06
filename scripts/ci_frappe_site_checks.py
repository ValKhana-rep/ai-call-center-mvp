"""WF-02 CI checks run inside the bench env against the test site (needs ``frappe``).

``seed``    - the synthetic seed is present and correct after install + migrate.
``residue`` - after two test runs, no test data remains on the site.

Run from ``~/frappe-bench/sites`` with ``TEST_SITE`` set.
"""

from __future__ import annotations

import json
import os
import re
import sys
from typing import Any

import frappe
from frappe.utils import getdate

CONTACT_LINKS = {
    "Alex Rivera": "Demo Clinic - Patient A",
    "Jordan Lee": "Demo Clinic - Patient B",
    "Sam Patel": "Demo Clinic - Patient C",
    "Casey Kim": "Demo Clinic - Patient C",
}
STAFF = ("reception.staff@example.test", "clinic.manager@example.test", "agent.one@example.test")
SERVICE_USER = "ai-receptionist@example.test"
AUTOMATION_USER = "ai-automation@example.test"
# "fnd02" covers the committing FND-02 tests (apps/ai_call_center/ai_call_center/tests/support.py).
TEST_USER_PREFIXES = (
    "no-role",
    "ai-receptionist",
    "ai-http",
    "fnd02",
    "mis-mgr",
    "mis-deny",
    "mis-direct",
)
# The BOOK-03 capacity tests (ai_call_center/tests/test_book03_capacity.py) tag every Appointment
# they create with this customer_name prefix; native Events are titled after it.
BOOK03_TAG = "BOOK03 "
SEEDED_BOOKING_AGENTS = ["agent.one@example.test"]
# BOOK-03's REST-vs-savedocs race answers its loser with HTTP 500 (MariaDB 1020). Frappe queues an
# error snapshot for it in Redis (frappe/app.py:428-429; frappe/utils/error.py:164-175;
# frappe/deferred_insert.py) which the scheduler would later insert as an Error Log row. The TEST
# removes its own diagnostics by EXACT identity (a unique `reference_name` marker, the exact queued
# JSON; see test_book03_capacity.py RaceDiagnostics). This gate is a COARSE site-wide backstop,
# valid because the CI site is disposable: any queued deferred Error Log entry, any Error Log row
# mentioning QueryDeadlockError, and any row still carrying a race marker fail it.
ERROR_LOG_QUEUE = "insert_queue_for_Error Log"
DIAGNOSTIC_MARKER = "book03-race-"
# AUTO-02's concurrent-resolve test provokes the same kind of 500 (the loser of a concurrent
# write) and removes its own diagnostics by the same exact-identity method (auto02_support.py).
AUTO02_DIAGNOSTIC_MARKER = "auto02-race-"
# Residue diagnostics: at most this many rows per category, each value cut to this many chars.
OFFENDER_ROW_CAP = 25
OFFENDER_VALUE_CHARS = 80
# Only these AI Action Log columns are ever printed. Every free-text/JSON column (reason,
# allowed_diff, details) and every other identity column is excluded on purpose.
ACTION_LOG_FIELDS = (
    "name",
    "creation",
    "actor",
    "action",
    "target_doctype",
    "target_name",
    "correlation_id",
    "outcome",
)
# Every other category is listed with ``name`` + ``creation`` only.
NAME_ONLY_FIELDS = ("name", "creation")
# These columns can carry e-mail-shaped user names or identifiers, so a public log shows an opaque
# per-report label ``<field>#<n>`` instead (``actor`` stays literal for the two built-in users).
OPAQUE_FIELDS = ("actor", "target_name", "correlation_id")
LITERAL_ACTORS = ("Administrator", "Guest")
# ``name`` is an e-mail address for these doctypes, so it is labelled too.
OPAQUE_NAME_DOCTYPES = ("User", "Contact")
EXCEPTION_CLASS = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
Query = tuple[str, dict[str, Any], tuple[str, ...]]
MIS_REPORTS = ("AI Operations KPIs", "AI Staffing Suggestion")
MIS_CARDS = ("AI Operations Committed", "AI Operations Pending or Unknown", "Open HD Tickets")
MIS_CHARTS = ("AI Activity per Day", "AI Activity per Week")
MIS_ROLES = {"System Manager", "AI Operations Manager"}


def ensure(condition: Any, message: object) -> None:
    if not condition:
        raise SystemExit(f"Error: {message}")


def check_seed() -> None:
    hooks = frappe.get_hooks("fixtures", app_name="ai_call_center")
    ensure(hooks == [], f"fixtures hook must not exist: {hooks}")
    for contact_name, customer_name in CONTACT_LINKS.items():
        ensure(frappe.db.exists("Customer", customer_name), f"missing Customer {customer_name}")
        doc = frappe.get_doc("Contact", contact_name)
        links = [link.link_name for link in doc.links if link.link_doctype == "Customer"]
        ensure(customer_name in links, f"{contact_name} not linked to {customer_name}: {links}")
    hl = frappe.get_doc("Holiday List", "Demo Clinic Holidays")
    today = getdate()
    ensure(hl.from_date <= today <= hl.to_date, (hl.from_date, hl.to_date, today))
    ensure(str(hl.to_date) == f"{today.year + 1}-12-31", hl.to_date)
    settings = frappe.get_single("Appointment Booking Settings")
    ensure(settings.holiday_list == "Demo Clinic Holidays", settings.holiday_list)
    ensure(settings.number_of_agents == 1, settings.number_of_agents)
    agents = [a.user for a in settings.agent_list]
    ensure(agents == ["agent.one@example.test"], agents)
    for email in STAFF:
        user_type = frappe.db.get_value("User", email, "user_type")
        ensure(user_type == "System User", (email, user_type))
    service_roles = frappe.get_all(
        "Has Role", filters={"parent": SERVICE_USER, "parenttype": "User"}, pluck="role"
    )
    ensure(service_roles == ["AI Receptionist"], f"{SERVICE_USER} roles: {service_roles}")
    seeded_key = frappe.db.get_value("User", SERVICE_USER, "api_key")
    ensure(not seeded_key, f"{SERVICE_USER} must not have a seeded API key")
    # AUTO-02 chunk d: the n8n principal (seed/07_ai_automation.json) - API key only, never seeded.
    automation_roles = frappe.get_all(
        "Has Role", filters={"parent": AUTOMATION_USER, "parenttype": "User"}, pluck="role"
    )
    ensure(automation_roles == ["AI Automation"], f"{AUTOMATION_USER} roles: {automation_roles}")
    automation = frappe.db.get_value(
        "User", AUTOMATION_USER, ["user_type", "api_key", "enabled"], as_dict=True
    )
    is_website_user = bool(automation) and automation.user_type == "Website User"
    ensure(is_website_user, f"{AUTOMATION_USER}: {automation}")
    ensure(not automation.api_key, f"{AUTOMATION_USER} must not have a seeded API key")
    desk = frappe.db.get_value("Role", "AI Automation", "desk_access")
    ensure(desk == 0, f"AI Automation desk_access: {desk}")
    articles = frappe.db.count("HD Article", {"title": ["like", "Demo Clinic:%"]})
    ensure(articles == 3, f"HD Articles: {articles}")
    # AUTO-02: the installer created the protected Single with safe defaults only (docs/12 §4.1).
    automation = frappe.db.get_singles_dict("AI Automation Settings", cast=True)
    ensure(automation, "AI Automation Settings was not created by install")
    automation_values = (automation.get("enabled"), automation.get("endpoint_url"))
    ensure(not any(automation_values), f"AI Automation Settings: {automation_values}")
    secret_rows = frappe.db.sql(
        "SELECT COUNT(*) FROM `__Auth` WHERE doctype = %s AND fieldname = 'signing_secret'",
        ("AI Automation Settings",),
    )[0][0]
    ensure(secret_rows == 0, "AI Automation Settings must have no signing secret after install")
    check_mis_artifacts()
    check_nod_access()
    print(
        f"Verified seed: {len(CONTACT_LINKS)} contacts linked to 3 customers, Holiday List "
        f"{hl.from_date}..{hl.to_date}, 1 booking agent, {len(STAFF)} System Users, 3 HD Articles, "
        f"service user {SERVICE_USER} (AI Receptionist only, no keys), automation user "
        f"{AUTOMATION_USER} (AI Automation only, Website User, no keys), "
        "AI Automation Settings disabled (no endpoint, no secret), "
        f"MIS-02: {len(MIS_REPORTS)} reports, {len(MIS_CARDS)} cards, {len(MIS_CHARTS)} charts, "
        "1 dashboard; NOD-02b: report AI Team Queue, HD Ticket level-9 fields and grants."
    )


def count_sql(query: str, *params: object) -> int:
    return int(frappe.db.sql(query, params)[0][0])


def check_mis_artifacts() -> None:
    """MIS-02 standard records synced by migrate (reports, cards, charts, dashboard)."""
    ensure(frappe.db.get_value("Role", "AI Operations Manager", "desk_access") == 1, "manager role")
    for name in MIS_REPORTS:
        report = frappe.get_doc("Report", name)
        ensure(report.report_type == "Script Report" and report.is_standard == "Yes", name)
        ensure({r.role for r in report.roles} == MIS_ROLES, (name, [r.role for r in report.roles]))
    for name in MIS_CARDS:
        ensure(frappe.db.get_value("Number Card", name, "is_standard") == 1, name)
    for name in MIS_CHARTS:
        chart = frappe.db.get_value("Dashboard Chart", name, ["chart_type", "report_name"])
        ensure(chart == ("Report", MIS_REPORTS[0]), (name, chart))
    dashboard = frappe.get_doc("Dashboard", "AI Operations")
    ensure({c.card for c in dashboard.cards} == set(MIS_CARDS), "dashboard cards")
    ensure({c.chart for c in dashboard.charts} == set(MIS_CHARTS), "dashboard charts")


def check_nod_access() -> None:
    """NOD-02b: AI Team Queue report, role, HD Ticket level-9 fields and Custom DocPerms."""
    ensure(frappe.db.get_value("Role", "AI Team Supervisor", "desk_access") == 1, "supervisor role")
    report = frappe.get_doc("Report", "AI Team Queue")
    ensure(
        report.report_type == "Script Report" and report.ref_doctype == "HD Ticket", "AI Team Queue"
    )
    ensure(
        {r.role for r in report.roles} == {"AI Team Supervisor", "AI Operations Manager"},
        [r.role for r in report.roles],
    )
    meta = frappe.get_meta("HD Ticket")
    for fieldname in ("raised_by", "contact", "customer"):
        ensure(meta.get_field(fieldname).permlevel == 9, f"HD Ticket.{fieldname} permlevel")
    perms = frappe.get_all(
        "Custom DocPerm",
        filters={"parent": "HD Ticket", "role": "AI Team Supervisor"},
        fields=["permlevel", "read", "report", "write"],
    )
    levels = {p.permlevel: (p.read, p.report, p.write) for p in perms}
    ensure(levels == {0: (1, 1, 0), 7: (1, 0, 0)}, f"AI Team Supervisor HD Ticket perms: {levels}")
    standard = frappe.get_all(
        "DocPerm", filters={"parent": "HD Ticket"}, fields=["role", "permlevel"]
    )
    custom = {
        (p.role, p.permlevel)
        for p in frappe.get_all(
            "Custom DocPerm", filters={"parent": "HD Ticket"}, fields=["role", "permlevel"]
        )
    }
    ensure(
        all((p.role, p.permlevel) in custom for p in standard), "standard HD Ticket DocPerms copied"
    )


class Labeler:
    """Opaque labels ``<field>#<n>``, numbered per field in first-seen order within one report."""

    def __init__(self) -> None:
        self._seen: dict[str, dict[str, int]] = {}

    def label(self, field: str, value: object) -> str:
        seen = self._seen.setdefault(field, {})
        number = seen.setdefault(str(value), len(seen) + 1)
        return f"{field}#{number}"


def exception_class(error: object) -> str:
    """The exception CLASS name from the last line of a traceback; never any message text."""
    lines = [line.strip() for line in str(error or "").splitlines() if line.strip()]
    if not lines:
        return "unknown"
    candidate = lines[-1].split(":", 1)[0].strip()
    if not EXCEPTION_CLASS.match(candidate):
        return "unknown"
    return candidate[:OFFENDER_VALUE_CHARS]


def describe_error_log(kind: str, creation: object, method: object, error: object) -> str:
    """One line per offender: creation, method and the exception class. No message text."""
    shown = str(method)[:OFFENDER_VALUE_CHARS]
    exception = exception_class(error)
    return f"Error Log {kind} creation={creation} method={shown!r} exception={exception}"


def print_error_log_offenders() -> None:
    """Print what the Error Log residue rules matched, so a failing CI log names the source.

    Diagnostic only (it never changes the verdict): each persisted ``tabError Log`` row the
    COARSE or EXACT rules count (method + exception class only, never the message), then only the
    count and entry types of what is still queued in Redis (never the raw entries).
    """
    rows = frappe.db.sql(
        "SELECT `creation`, `method`, `error` FROM `tabError Log` "
        "WHERE `error` LIKE %s OR `reference_name` LIKE %s OR `reference_name` LIKE %s "
        "ORDER BY `creation`",
        ("%QueryDeadlockError%", f"{DIAGNOSTIC_MARKER}%", f"{AUTO02_DIAGNOSTIC_MARKER}%"),
    )
    print(f"--- Error Log residue: {len(rows)} persisted row(s) matched by the Error Log rules ---")
    for row in rows:
        print(describe_error_log("row", *row))
    queued = frappe.cache.lrange(ERROR_LOG_QUEUE, 0, -1)
    types: dict[str, int] = {}
    for entry in queued:
        try:
            payload = json.loads(bytes(entry).decode(errors="replace"))
            kind = "json-object" if isinstance(payload, dict) else "json-other"
        except ValueError:
            kind = "non-json"
        types[kind] = types.get(kind, 0) + 1
    print(
        f"--- Error Log residue: {len(queued)} entr(y/ies) still queued in Redis "
        f"(entry types {dict(sorted(types.items()))}; content not shown) ---"
    )


def describe_residue_row(
    label: str,
    row: dict[str, Any],
    fields: tuple[str, ...],
    labeler: Labeler | None = None,
    doctype: str = "",
) -> str:
    """One sanitized line: only the allow-listed ``fields``, each value cut to a fixed length.

    ``actor`` (unless Administrator/Guest), ``target_name``, ``correlation_id`` (unless None) and
    the ``name`` of User/Contact rows are replaced by opaque per-report labels."""
    labeler = labeler or Labeler()
    parts = []
    for field in fields:
        value = row.get(field)
        opaque = field in OPAQUE_FIELDS or (field == "name" and doctype in OPAQUE_NAME_DOCTYPES)
        if value is None or not opaque or (field == "actor" and value in LITERAL_ACTORS):
            shown = str(value)[:OFFENDER_VALUE_CHARS]
        else:
            shown = labeler.label(field, value)
        parts.append(f"{field}=None" if value is None else f"{field}={shown!r}")
    return f"  [{label}] " + " ".join(parts)


def residue_offender_queries() -> dict[str, list[Query]]:
    """Per residue label: the (doctype, filters, fields) queries selecting the counted rows.

    Mirrors the filters of the counts in ``check_residue``. Error Log categories and the Redis
    queue are covered by ``print_error_log_offenders``; the endpoint flag has no rows.
    """
    like = "like"
    n = NAME_ONLY_FIELDS
    queries: dict[str, list[Query]] = {
        "AI Action Log (any)": [("AI Action Log", {}, ACTION_LOG_FIELDS)],
    }
    for doctype in (
        "AI Operation",
        "AI Operation Event",
        "AI Session",
        "AI Verification Challenge",
        "AI Management Proposal",
        "AI Confirmation",
        "AI Handoff Grant",
        "AI Event Delivery",
        "Email Queue",
    ):
        queries[f"{doctype} (any)"] = [(doctype, {}, n)]
    queries.update(
        {
            "AI-CALL TP Call Log (id AI-CALL-%)": [("TP Call Log", {"id": [like, "AI-CALL-%"]}, n)],
            "AI call summary Comments": [
                (
                    "Comment",
                    {"comment_type": "Info", "content": [like, "AI call summary for TP Call Log%"]},
                    n,
                )
            ],
            "test Notes": [("Note", {"title": [like, "fnd02-%"]}, n)],
            "test Users": [
                ("User", {"name": [like, f"{p}-%@example.test"]}, n) for p in TEST_USER_PREFIXES
            ],
            "test Roles": [("Role", {"name": [like, "Rename Role %"]}, n)],
            "BOOK03 Appointments": [
                ("Appointment", {"customer_name": [like, f"{BOOK03_TAG}%"]}, n)
            ],
            "BOOK03 Events": [("Event", {"subject": [like, f"Appointment with {BOOK03_TAG}%"]}, n)],
            "BOOK03 deleted-feed Comments": [
                (
                    "Comment",
                    {
                        "comment_type": "Deleted",
                        "subject": [like, f"Appointment APMT-{BOOK03_TAG}%"],
                    },
                    n,
                )
            ],
            "BOOK03 naming counters (tabSeries APMT-BOOK03 %)": [
                ("Series", {"name": [like, f"APMT-{BOOK03_TAG}%"]}, ("name",))
            ],
            "AI-created HD Tickets (ai_operation set)": [
                ("HD Ticket", {"ai_operation": ["is", "set"]}, n)
            ],
            "test HD Tickets (subject fnd02-%)": [("HD Ticket", {"subject": [like, "fnd02-%"]}, n)],
            "test HD Teams": [("HD Team", {"name": [like, "fnd02-%"]}, n)],
            "test assignment ToDos on HD Tickets": [
                ("ToDo", {"reference_type": "HD Ticket", "assigned_by": [like, "fnd02-%"]}, n)
            ],
            "test HD Articles (title fnd02-%)": [("HD Article", {"title": [like, "fnd02-%"]}, n)],
            "test HD Tickets (nod02b-%)": [("HD Ticket", {"subject": [like, "nod02b-%"]}, n)],
            "test HD Teams (nod02b-%)": [("HD Team", {"name": [like, "nod02b-%"]}, n)],
            "test HD Agents": [("HD Agent", {"name": [like, "fnd02-%"]}, n)],
            "test Contacts": [
                ("Contact", {"first_name": [like, "fnd02-%"]}, n),
                ("Contact", {"email_id": [like, "fnd02-%"]}, n),
                ("Contact", {"email_id": [like, "nod02b-%"]}, n),
            ],
            "test HD Tickets (auto02-%)": [("HD Ticket", {"subject": [like, "auto02-%"]}, n)],
            "AI-booked Appointments": [("Appointment", {"ai_operation": ["is", "set"]}, n)],
        }
    )
    return queries


def fetch_offender_rows(
    doctype: str, filters: dict[str, Any], fields: tuple[str, ...], limit: int
) -> list[dict[str, Any]]:
    if doctype == "Series":  # not a DocType: raw SQL, like ``count_sql`` in the count
        return list(
            frappe.db.sql(
                "SELECT `name` FROM `tabSeries` WHERE `name` LIKE %s ORDER BY `name` LIMIT %s",
                (filters["name"][1], limit),
                as_dict=True,
            )
        )
    return list(
        frappe.get_all(
            doctype,
            filters=filters,
            fields=list(fields),
            order_by="creation asc" if "creation" in fields else "name asc",
            limit_page_length=limit,
        )
    )


def print_residue_offenders(residue: dict[str, int]) -> None:
    """For each non-zero residue category, print up to OFFENDER_ROW_CAP sanitized rows.

    Diagnostic only: it never changes the verdict. AI Action Log rows show a fixed allow-list of
    synthetic metadata columns; every other category shows ``name`` and ``creation`` only. No
    payload, detail, message, e-mail or phone column is ever selected, and ``actor``,
    ``target_name``, ``correlation_id`` and the ``name`` of User/Contact rows appear only as
    opaque ``<field>#<n>`` labels (``actor`` stays literal for Administrator and Guest). A category
    that fails to list does not stop the others.
    """
    queries = residue_offender_queries()
    labeler = Labeler()
    for label, count in residue.items():
        if not count:
            continue
        if label not in queries:
            print(f"--- residue {label}: count={count} (rows not listed here) ---")
            continue
        try:
            lines: list[str] = []
            for doctype, filters, fields in queries[label]:
                if len(lines) >= OFFENDER_ROW_CAP:
                    break
                rows = fetch_offender_rows(doctype, filters, fields, OFFENDER_ROW_CAP - len(lines))
                lines.extend(describe_residue_row(label, r, fields, labeler, doctype) for r in rows)
        except Exception as exc:
            print(f"--- residue {label}: count={count}, listing failed: {type(exc).__name__} ---")
            continue
        print(
            f"--- residue {label}: count={count}, listing {len(lines)} (cap {OFFENDER_ROW_CAP}) ---"
        )
        for line in lines:
            print(line)


def check_residue() -> None:
    endpoint = frappe.db.get_single_value("AI Automation Settings", "endpoint_url") or ""
    residue = {
        "AI Action Log (any)": frappe.db.count("AI Action Log"),
        "AI Operation (any)": frappe.db.count("AI Operation"),
        "AI Operation Event (any)": frappe.db.count("AI Operation Event"),
        "AI Session (any)": frappe.db.count("AI Session"),
        "AI Verification Challenge (any)": frappe.db.count("AI Verification Challenge"),
        "AI Management Proposal (any)": frappe.db.count("AI Management Proposal"),
        "AI Confirmation (any)": frappe.db.count("AI Confirmation"),
        "AI Handoff Grant (any)": frappe.db.count("AI Handoff Grant"),
        # CALL-01 tests (test_call01_log_call.py): AI call logs and their Info summaries.
        "AI-CALL TP Call Log (id AI-CALL-%)": frappe.db.count(
            "TP Call Log", {"id": ["like", "AI-CALL-%"]}
        ),
        "AI call summary Comments": frappe.db.count(
            "Comment",
            {"comment_type": "Info", "content": ["like", "AI call summary for TP Call Log%"]},
        ),
        "test Notes": frappe.db.count("Note", {"title": ["like", "fnd02-%"]}),
        "test Users": sum(
            frappe.db.count("User", {"name": ["like", f"{p}-%@example.test"]})
            for p in TEST_USER_PREFIXES
        ),
        "test Roles": frappe.db.count("Role", {"name": ["like", "Rename Role %"]}),
        "BOOK03 Appointments": frappe.db.count(
            "Appointment", {"customer_name": ["like", f"{BOOK03_TAG}%"]}
        ),
        "BOOK03 Events": frappe.db.count(
            "Event", {"subject": ["like", f"Appointment with {BOOK03_TAG}%"]}
        ),
        "BOOK03 deleted-feed Comments": frappe.db.count(
            "Comment",
            {"comment_type": "Deleted", "subject": ["like", f"Appointment APMT-{BOOK03_TAG}%"]},
        ),
        "BOOK03 naming counters (tabSeries APMT-BOOK03 %)": count_sql(
            "SELECT COUNT(*) FROM `tabSeries` WHERE `name` LIKE %s", f"APMT-{BOOK03_TAG}%"
        ),
        "orphan ToDo Version rows": count_sql(
            "SELECT COUNT(*) FROM `tabVersion` v LEFT JOIN `tabToDo` t ON t.`name` = v.`docname` "
            "WHERE v.`ref_doctype` = 'ToDo' AND t.`name` IS NULL"
        ),
        "COARSE: Error Log rows mentioning QueryDeadlockError (site-wide)": count_sql(
            "SELECT COUNT(*) FROM `tabError Log` WHERE `error` LIKE %s", "%QueryDeadlockError%"
        ),
        "EXACT-marker Error Log rows (reference_name book03-race-%)": count_sql(
            "SELECT COUNT(*) FROM `tabError Log` WHERE `reference_name` LIKE %s",
            f"{DIAGNOSTIC_MARKER}%",
        ),
        "EXACT-marker Error Log rows (reference_name auto02-race-%)": count_sql(
            "SELECT COUNT(*) FROM `tabError Log` WHERE `reference_name` LIKE %s",
            f"{AUTO02_DIAGNOSTIC_MARKER}%",
        ),
        "COARSE: deferred Error Log entries still queued in Redis (site-wide)": int(
            frappe.cache.llen(ERROR_LOG_QUEUE)
        ),
        "Email Queue (any)": frappe.db.count("Email Queue"),
        # KB-TKT / P3: tickets made by the ticket tools carry ai_operation; fixture tickets, teams,
        # articles and the assignment ToDos the tools write (assigned_by = the test AI principal)
        # must all be gone again.
        "AI-created HD Tickets (ai_operation set)": frappe.db.count(
            "HD Ticket", {"ai_operation": ["is", "set"]}
        ),
        "test HD Tickets (subject fnd02-%)": frappe.db.count(
            "HD Ticket", {"subject": ["like", "fnd02-%"]}
        ),
        "test HD Teams": frappe.db.count("HD Team", {"name": ["like", "fnd02-%"]}),
        "test assignment ToDos on HD Tickets": frappe.db.count(
            "ToDo", {"reference_type": "HD Ticket", "assigned_by": ["like", "fnd02-%"]}
        ),
        "test HD Articles (title fnd02-%)": frappe.db.count(
            "HD Article", {"title": ["like", "fnd02-%"]}
        ),
        # SEC-02c tests (test_sec02c_contact_guard.py): synthetic Contacts with fnd02- name/e-mail.
        # NOD-02b fixtures (apps/ai_call_center/ai_call_center/tests/test_nod02b_read_tools.py).
        "test HD Tickets (nod02b-%)": frappe.db.count(
            "HD Ticket", {"subject": ["like", "nod02b-%"]}
        ),
        "test HD Teams (nod02b-%)": frappe.db.count("HD Team", {"name": ["like", "nod02b-%"]}),
        "test HD Agents": frappe.db.count("HD Agent", {"name": ["like", "fnd02-%"]}),
        "test Contacts": frappe.db.count("Contact", {"first_name": ["like", "fnd02-%"]})
        + frappe.db.count("Contact", {"email_id": ["like", "fnd02-%"]})
        + frappe.db.count("Contact", {"email_id": ["like", "nod02b-%"]}),
        # AUTO-02 (apps/ai_call_center/ai_call_center/tests/auto02_support.py)
        "AI Event Delivery (any)": frappe.db.count("AI Event Delivery"),
        "test HD Tickets (auto02-%)": frappe.db.count(
            "HD Ticket", {"subject": ["like", "auto02-%"]}
        ),
        "test delivery endpoint": int(str(endpoint).startswith("http://127.0.0.1:")),
        # BOOK-03 chunk 3: appointments the booking tools created (Appointment.ai_operation set).
        "AI-booked Appointments": frappe.db.count("Appointment", {"ai_operation": ["is", "set"]}),
    }
    agents = [a.user for a in frappe.get_single("Appointment Booking Settings").agent_list]
    ensure(
        agents == SEEDED_BOOKING_AGENTS,
        f"booking agent pool not restored ({len(agents)} agent(s), expected "
        f"{len(SEEDED_BOOKING_AGENTS)})",
    )
    print(residue)
    if any(residue.values()):
        print_error_log_offenders()  # diagnostic only: the gate below is unchanged
        try:
            print_residue_offenders(residue)  # diagnostic only: never alters the verdict
        except Exception as exc:
            print(f"residue listing failed: {type(exc).__name__}")
    ensure(not any(residue.values()), f"test residue found: {residue}")
    print("Residue check: PASSED (0 rows)")


def main(argv: list[str]) -> int:
    checks = {"seed": check_seed, "residue": check_residue}
    if len(argv) != 1 or argv[0] not in checks:
        print(f"usage: ci_frappe_site_checks.py {{{'|'.join(checks)}}}", file=sys.stderr)
        return 2
    frappe.init(site=os.environ["TEST_SITE"])
    frappe.connect()
    try:
        checks[argv[0]]()
    finally:
        frappe.destroy()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
