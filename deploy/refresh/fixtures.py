"""Synthetic C' fixtures for the acc-demo Hub (FINAL, owner directive 2026-12-03; A-10 manifest 2026-12-07).

Idempotent. Existing records are never deleted. Synthetic data only: every e-mail address is under example.test.
No passwords, no API keys (owner-attended step, see README). Mail is muted in-process.
Refuses unless SITE is demo-clinic.localhost AND the demo reset marker is set (refresh.sh --set-reset-keys).

Creates:
  AI Team Supervisor   ai.supervisor: AI Team Supervisor ONLY, an HD Agent, member of Demo Support A only.
                       The role comes from the Nod work (int/p7b-nod-read); the step fails visibly without it.
  Second team          Demo Support B (support.three, support.four), plus demo-fx-out-of-team-1 on Team B.
  MIS manager          ops.manager: AI Operations Manager ONLY (a separate identity from clinic.manager).
  Approver             manager.approver: Agent Manager, Desk login only, native write on the target tickets.
  Non-write manager    manager.nonwrite: Agent Manager plus a User Permission limiting it to Demo Support B, so it has
                       no write on the Team A target. This is the basis for the docs/08 20d wrong-actor case. The
                       basis is checked by Frappe's has_permission in postcheck, not assumed.
  Staff                support.one and support.two: Agent, HD Agent, Demo Support A.
  Customers            Demo FX Patient 01 to 03 (Individual).
  Appointments         one synthetic Appointment at 10:00 on every Jamaica weekday in the next 14 days.
  Due dates (A-10)     response_by / resolution_by set on every demo-fx ticket, relative to run time (DUE_HOURS).
  Free slots (A-10)    no fixture appointment at FREE_SLOT_TIMES (14:00, 15:00, 16:00) on any weekday.
  Manifest (A-10)      one line on stdout: MANIFEST_MARK + JSON (users, teams, tickets with due state, appointments,
                       free slots, Nod test-ID map). No secrets and no contact details. refresh.sh saves it.
Not created: API keys, anything in AI Automation Settings, any delivery or mail setting.

Caveat (unchanged): an existing @example.test user is overwritten to the roles above when they differ.

Due dates are re-applied on every run (db_set after insert, so no SLA hook rewrites them). A re-run therefore moves
them to the new run time and the overdue states stay true. Times are Jamaica wall-clock, stored naive, the same
convention as the appointment times.

Field names for HD Agent, HD Ticket, HD Team, Customer and Appointment follow the doctypes as the apps define them.
They are NOT verified against a live insert. Any failure is reported and the script exits 1.
"""

import json
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import frappe

SITE = os.environ.get("SITE", "")
ALLOWED_SITE = "demo-clinic.localhost"
TZ = ZoneInfo("America/Jamaica")
PREFIX = "demo-fx-"
TEAM_A = "Demo Support A"
TEAM_B = "Demo Support B"
SUPERVISOR = "ai.supervisor@example.test"
NONWRITE = "manager.nonwrite@example.test"
APPT_TIME = "10:00:00"
CUSTOMER_PREFIX = "Demo FX Patient"
MANIFEST_MARK = "@@MANIFEST@@"
MANIFEST_SCHEMA = 1

# (email, first, last, EXACT roles). These are synthetic fixture users only.
USERS = [
    ("support.one@example.test", "Support", "One", ["Agent"]),
    ("support.two@example.test", "Support", "Two", ["Agent"]),
    ("support.three@example.test", "Support", "Three", ["Agent"]),
    ("support.four@example.test", "Support", "Four", ["Agent"]),
    ("manager.requester@example.test", "Manager", "Requester", ["Agent Manager"]),
    ("manager.approver@example.test", "Manager", "Approver", ["Agent Manager"]),
    (NONWRITE, "Manager", "NonWrite", ["Agent Manager"]),
    ("kb.approver@example.test", "KB", "Approver", ["Agent Manager"]),
    ("ops.manager@example.test", "Ops", "Manager", ["AI Operations Manager"]),
    (SUPERVISOR, "AI", "Supervisor", ["AI Team Supervisor"]),
]
HD_AGENT_ROLES = {"Agent", "AI Team Supervisor"}
TEAMS = {
    TEAM_A: ["support.one@example.test", "support.two@example.test", SUPERVISOR],
    TEAM_B: ["support.three@example.test", "support.four@example.test"],
}
# (subject, team, assignee or None, kind)
TICKETS = [
    ("in-team-1", TEAM_A, "support.one@example.test", "in-team"),
    ("in-team-2", TEAM_A, "support.two@example.test", "in-team"),
    ("out-of-team-1", TEAM_B, "support.three@example.test", "out-of-team"),
    ("out-of-team-2", TEAM_A, "support.three@example.test", "out-of-team"),  # Team B agent on a Team A ticket
    ("mgmt-target-1", TEAM_A, None, "management-proposal target"),
    ("mgmt-target-2", TEAM_B, None, "management-proposal target"),
    ("complaint-1", TEAM_B, "support.four@example.test", "complaint"),
    ("complaint-2", TEAM_A, None, "complaint"),
    ("report-1", TEAM_A, "support.one@example.test", "reporting spread"),
    ("report-2", TEAM_B, "support.three@example.test", "reporting spread"),
]
# Due dates: (response_by, resolution_by) in hours from run time; negative = past. A ticket not listed here is
# on time. Overdue = resolution_by is past. "response_overdue" = only response_by is past (report-1).
DUE_HOURS = {
    "in-team-1": (-48, -24),  # overdue, Team A, assigned
    "complaint-2": (-72, -1),  # overdue, Team A, unassigned
    "out-of-team-1": (-48, -24),  # overdue, Team B
    "report-1": (-2, 48),  # response overdue only, Team A
}
DEFAULT_DUE_HOURS = (24, 72)  # on time
# Free bookable slots: no fixture writes an Appointment at these start times on any weekday. The 10:00 appointment
# (APPT_TIME) stays on every weekday, so the existing postcheck is unchanged.
FREE_SLOT_TIMES = ["14:00:00", "15:00:00", "16:00:00"]
# Nod test IDs (deploy plan, NOD-DEV-TEST-PLAN-TRIMMED.md) mapped to fixture names (subjects without PREFIX).
NOD_TEST_MAP = [
    {
        "nod_test": "TKT-01",
        "plan_rows": ["FRP-02"],
        "principal": SUPERVISOR,
        "scope": TEAM_A,
        "check": "overdue ticket IDs in the answer equal the AI Team Queue report for the same principal, filters and "
        "as-of time: no missing, no extra (team_queues[scope].overdue)",
    },
    {
        "nod_test": "FRP-02",
        "plan_rows": ["FRP-02"],
        "principal": SUPERVISOR,
        "scope": TEAM_A,
        "check": "same comparison as TKT-01, in the central FRP-02 session",
    },
    {
        "nod_test": "FRP-01",
        "plan_rows": ["FRP-01"],
        "principal": SUPERVISOR,
        "ticket": "in-team-1",
        "check": "own-team ticket read through the restricted key",
    },
    {
        "nod_test": "PRM-01",
        "plan_rows": ["PRM-01"],
        "principal": SUPERVISOR,
        "own_team_ticket": "in-team-2",
        "out_of_team_ticket": "out-of-team-1",
        "expected": {"own_team": "200", "out_of_team": "not_found"},
    },
    {
        "nod_test": "TKT-05",
        "plan_rows": ["TKT-05"],
        "principal": SUPERVISOR,
        "out_of_team_ticket": "out-of-team-1",
        "expected": {"out_of_team": "not_found", "mutation": "none"},
    },
    {
        "nod_test": "TKT-03",
        "plan_rows": ["FRP-03", "FRP-04"],
        "principal": SUPERVISOR,
        "ticket": "in-team-1",
        "note": "the plan says 'T1' and does not define it; in-team-1 is ASSUMED, confirm before the session",
    },
]
CUSTOMERS = [f"{CUSTOMER_PREFIX} 01", f"{CUSTOMER_PREFIX} 02", f"{CUSTOMER_PREFIX} 03"]

REPORT = []
FAILURES = []
TEAM_NAMES = {}


def attempt(label, fn, *args):
    """Run one step inside a savepoint: a failure rolls back that step only and is recorded."""
    frappe.db.savepoint("fx_step")
    try:
        result = fn(*args)
        if result:
            REPORT.append(f"{label}: {result}")
    except Exception as exc:
        frappe.db.rollback(save_point="fx_step")
        FAILURES.append(f"{label}: {type(exc).__name__}: {str(exc)[:160]}")


def ensure_user(email, first, last, roles):
    missing = [r for r in roles if not frappe.db.exists("Role", r)]
    if missing:
        raise RuntimeError(f"role(s) missing on this site: {missing}")
    if frappe.db.exists("User", email):
        doc = frappe.get_doc("User", email)
        if sorted(r.role for r in doc.roles) == sorted(roles):
            return None
        doc.set("roles", [{"role": r} for r in roles])
        doc.save(ignore_permissions=True)
        return f"roles set to {roles}"
    frappe.get_doc(
        {
            "doctype": "User",
            "email": email,
            "first_name": first,
            "last_name": last,
            "enabled": 1,
            "send_welcome_email": 0,
            "user_type": "System User",
            "roles": [{"role": r} for r in roles],
        }
    ).insert(ignore_permissions=True)
    return f"created with roles {roles}"


def ensure_hd_agent(email):
    if frappe.db.exists("HD Agent", {"user": email}):
        return None
    frappe.get_doc(
        {"doctype": "HD Agent", "user": email, "agent_name": email.split("@")[0], "is_active": 1}
    ).insert(ignore_permissions=True)
    return "created"


def ensure_team(title, members):
    present = [m for m in members if frappe.db.exists("User", m)]
    absent = [m for m in members if m not in present]
    if absent:
        FAILURES.append(f"team {title}: member(s) missing, not added: {absent}")
    name = frappe.db.get_value("HD Team", {"team_name": title}, "name")
    if not name:
        doc = frappe.get_doc(
            {"doctype": "HD Team", "team_name": title, "users": [{"user": m} for m in present]}
        ).insert(ignore_permissions=True)
        TEAM_NAMES[title] = doc.name
        return f"created with {len(present)} member(s)"
    doc = frappe.get_doc("HD Team", name)
    TEAM_NAMES[title] = doc.name
    have = {row.user for row in doc.users}
    added = [m for m in present if m not in have]
    for member in added:
        doc.append("users", {"user": member})
    if added:
        doc.save(ignore_permissions=True)
        return f"members added: {len(added)}"
    return None


def ensure_ticket(subject, team, assignee, kind):
    full = f"{PREFIX}{subject}"
    existing = frappe.db.get_value("HD Ticket", {"subject": full}, "name")
    if existing:
        return None
    doc = frappe.get_doc(
        {
            "doctype": "HD Ticket",
            "subject": full,
            "raised_by": f"{PREFIX}patient@example.test",
            "agent_group": TEAM_NAMES[team],
            "description": f"<p>Synthetic fixture ({kind}).</p>",
        }
    ).insert(ignore_permissions=True)
    if assignee:
        from frappe.desk.form.assign_to import add as assign_to_add

        assign_to_add({"doctype": "HD Ticket", "name": doc.name, "assign_to": [assignee], "description": kind})
    return f"created ({kind})"


def due_dates(now, subject):
    """(response_by, resolution_by) for a fixture ticket: run time plus DUE_HOURS (naive Jamaica wall clock)."""
    response_hours, resolution_hours = DUE_HOURS.get(subject, DEFAULT_DUE_HOURS)
    return now + timedelta(hours=response_hours), now + timedelta(hours=resolution_hours)


def due_state(now, response_by, resolution_by):
    """overdue: resolution_by is past. response_overdue: only response_by is past. on_time or no_due_date otherwise."""
    if response_by is None and resolution_by is None:
        return "no_due_date"
    if resolution_by is not None and resolution_by < now:
        return "overdue"
    if response_by is not None and response_by < now:
        return "response_overdue"
    return "on_time"


def ensure_due_dates(subject, now):
    name = frappe.db.get_value("HD Ticket", {"subject": f"{PREFIX}{subject}"}, "name")
    if not name:
        raise RuntimeError("ticket missing; cannot set due dates")
    response_by, resolution_by = due_dates(now, subject)
    frappe.db.set_value(
        "HD Ticket",
        name,
        {"response_by": response_by, "resolution_by": resolution_by},
        update_modified=False,
    )
    return f"{due_state(now, response_by, resolution_by)}"


def ensure_user_permission(user, allow, for_value):
    if frappe.db.exists("User Permission", {"user": user, "allow": allow, "for_value": for_value}):
        return None
    frappe.get_doc(
        {
            "doctype": "User Permission",
            "user": user,
            "allow": allow,
            "for_value": for_value,
            "apply_to_all_doctypes": 1,
        }
    ).insert(ignore_permissions=True)
    return f"{allow} = {for_value}"


def ensure_customer(name):
    if frappe.db.exists("Customer", name):
        return None
    frappe.get_doc({"doctype": "Customer", "customer_name": name, "customer_type": "Individual"}).insert(
        ignore_permissions=True
    )
    return "created"


def ensure_appointment(day, customer_name, email, phone):
    scheduled = f"{day.isoformat()} {APPT_TIME}"
    if frappe.db.exists("Appointment", {"customer_name": customer_name, "scheduled_time": scheduled}):
        return None
    frappe.get_doc(
        {
            "doctype": "Appointment",
            "customer_name": customer_name,
            "customer_email": email,
            "customer_phone_number": phone,
            "scheduled_time": scheduled,
        }
    ).insert(ignore_permissions=True)
    return f"created {day.isoformat()}"


def weekdays_next(n=14):
    today = datetime.now(TZ).date()
    for i in range(1, n + 1):
        day = today + timedelta(days=i)
        if day.weekday() < 5:
            yield day


def free_slots(days, booked):
    """Free candidate slots per day. booked: 'YYYY-MM-DD HH:MM:SS' strings that already hold an Appointment."""
    slots = []
    for day in days:
        for start in FREE_SLOT_TIMES:
            if f"{day.isoformat()} {start}" not in booked:
                slots.append({"date": day.isoformat(), "start": start[:5]})
    return slots


def _text(value):
    return str(value) if value is not None else None


def build_manifest(as_of, users, teams, tickets, user_permissions, appointments, slots, customers):
    """Pure assembly of the manifest from already-read rows. Ticket rows carry team, assignees and due_state."""
    team_queues = {}
    for team in sorted({t["team"] for t in tickets}):
        in_team = sorted((t for t in tickets if t["team"] == team), key=lambda t: t["id"])
        team_queues[team] = {
            "overdue": [t["id"] for t in in_team if t["due_state"] == "overdue"],
            "response_overdue": [t["id"] for t in in_team if t["due_state"] == "response_overdue"],
            "on_time": [t["id"] for t in in_team if t["due_state"] == "on_time"],
        }
    return {
        "schema": MANIFEST_SCHEMA,
        "as_of": as_of,
        "timezone": "America/Jamaica",
        "note": "synthetic fixtures only (example.test, Demo FX names); times are site-local naive strings",
        "users": users,
        "teams": teams,
        "tickets": sorted(tickets, key=lambda t: t["fixture"]),
        "team_queues": team_queues,
        "user_permissions": user_permissions,
        "customers": customers,
        "appointments": appointments,
        "free_slots": slots,
        "nod_test_map": NOD_TEST_MAP,
    }


def collect_manifest(now, days):
    """Reads back what is in the database after the writes (the manifest reports stored state, not intentions)."""
    titles = {name: title for title, name in TEAM_NAMES.items()}
    users = []
    for email, _first, _last, _roles in USERS:
        if not frappe.db.exists("User", email):
            users.append({"email": email, "present": False})
            continue
        users.append(
            {
                "email": email,
                "present": True,
                "enabled": bool(frappe.db.get_value("User", email, "enabled")),
                "roles": sorted(frappe.get_all("Has Role", filters={"parent": email, "parenttype": "User"}, pluck="role")),
            }
        )
    teams = []
    for title, name in sorted(TEAM_NAMES.items()):
        members = frappe.get_all("HD Team Member", filters={"parent": name, "parenttype": "HD Team"}, pluck="user")
        teams.append({"team": title, "members": sorted(members)})
    known = {f"{PREFIX}{subject}": (subject, team, kind) for subject, team, _assignee, kind in TICKETS}
    tickets = []
    for row in frappe.get_all(
        "HD Ticket",
        filters={"subject": ["like", f"{PREFIX}%"]},
        fields=["name", "subject", "agent_group", "response_by", "resolution_by"],
    ):
        if row.subject not in known:
            continue
        subject, _team, kind = known[row.subject]
        assignees = frappe.get_all(
            "ToDo",
            filters={"reference_type": "HD Ticket", "reference_name": row.name, "status": "Open"},
            pluck="allocated_to",
        )
        tickets.append(
            {
                "id": row.name,
                "subject": row.subject,
                "fixture": subject,
                "kind": kind,
                "team": titles.get(row.agent_group, row.agent_group),
                "assignees": sorted(assignees),
                "response_by": _text(row.response_by),
                "resolution_by": _text(row.resolution_by),
                "due_state": due_state(now, row.response_by, row.resolution_by),
            }
        )
    permissions = frappe.get_all(
        "User Permission", filters={"user": NONWRITE, "allow": "HD Team"}, fields=["user", "allow", "for_value"]
    )
    appointments = []
    if days:
        for row in frappe.get_all(
            "Appointment",
            filters={
                "customer_name": ["like", f"{CUSTOMER_PREFIX}%"],
                "scheduled_time": ["between", [f"{days[0].isoformat()} 00:00:00", f"{days[-1].isoformat()} 23:59:59"]],
            },
            fields=["customer_name", "scheduled_time"],
            order_by="scheduled_time asc",
        ):
            appointments.append({"customer_name": row.customer_name, "scheduled_time": _text(row.scheduled_time)})
    booked = set()
    for day in days:
        booked.update(
            _text(value)
            for value in frappe.get_all(
                "Appointment",
                filters={"scheduled_time": ["between", [f"{day.isoformat()} 00:00:00", f"{day.isoformat()} 23:59:59"]]},
                pluck="scheduled_time",
            )
        )
    slots = free_slots(days, booked)
    customers = [name for name in CUSTOMERS if frappe.db.exists("Customer", name)]
    for day in days:
        if not any(slot["date"] == day.isoformat() for slot in slots):
            FAILURES.append(f"free slot: no free bookable slot on {day.isoformat()} (all of {FREE_SLOT_TIMES} booked)")
    return build_manifest(
        now.replace(tzinfo=TZ).isoformat() if now.tzinfo is None else now.isoformat(),
        users,
        teams,
        tickets,
        [{"user": p.user, "allow": p.allow, "for_value": p.for_value} for p in permissions],
        appointments,
        slots,
        customers,
    )


def main():
    if SITE != ALLOWED_SITE:
        raise SystemExit(f"refusing: SITE must be {ALLOWED_SITE!r}, got {SITE!r}")
    frappe.init(site=SITE)
    frappe.connect()
    conf = frappe.conf
    if conf.get("ai_call_center_site_marker") != "demo" or ALLOWED_SITE not in (
        conf.get("ai_call_center_reset_allowed_sites") or []
    ):
        raise SystemExit("refusing: demo marker not set; run refresh.sh <SHA> --set-reset-keys first")
    frappe.flags.mute_emails = True
    now = datetime.now(TZ).replace(tzinfo=None)
    days = list(weekdays_next(14))

    for email, first, last, roles in USERS:
        attempt(f"user {email}", ensure_user, email, first, last, roles)
    for email, _first, _last, roles in USERS:
        if HD_AGENT_ROLES & set(roles) and frappe.db.exists("User", email):
            attempt(f"HD Agent {email}", ensure_hd_agent, email)
    for title, members in TEAMS.items():
        attempt(f"team {title}", ensure_team, title, members)
    for subject, team, assignee, kind in TICKETS:
        attempt(f"ticket {PREFIX}{subject}", ensure_ticket, subject, team, assignee, kind)
    for subject, _team, _assignee, _kind in TICKETS:
        attempt(f"due dates {PREFIX}{subject}", ensure_due_dates, subject, now)
    if TEAM_NAMES.get(TEAM_B):
        attempt(f"user permission {NONWRITE}", ensure_user_permission, NONWRITE, "HD Team", TEAM_NAMES[TEAM_B])
    else:
        FAILURES.append(f"user permission {NONWRITE}: {TEAM_B} does not exist")
    for name in CUSTOMERS:
        attempt(f"customer {name}", ensure_customer, name)
    for index, day in enumerate(days):
        number = index % len(CUSTOMERS)
        name = CUSTOMERS[number]
        email = f"demo-fx-patient-{number + 1:02d}@example.test"
        attempt(f"appointment {day.isoformat()}", ensure_appointment, day, name, email, "+1-876-555-0101")

    frappe.db.commit()
    manifest = None
    try:
        manifest = collect_manifest(now, days)
    except Exception as exc:
        FAILURES.append(f"manifest: {type(exc).__name__}: {str(exc)[:160]}")
    print("fixtures report (names and counts only):")
    for line in REPORT or ["nothing to do (already present)"]:
        print(" -", line)
    if manifest is not None:
        # One line, saved by refresh.sh as fixtures-manifest.json. Contains no secrets and no contact details.
        print(MANIFEST_MARK + json.dumps(manifest, sort_keys=True))
    if FAILURES:
        print("FAILED steps:")
        for line in FAILURES:
            print(" !", line)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
