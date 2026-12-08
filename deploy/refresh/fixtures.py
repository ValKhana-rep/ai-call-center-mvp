"""Synthetic C' fixtures for the acc-demo Hub (FINAL, owner directive 2026-12-03; A-10 manifest 2026-12-07).

Idempotent. Existing records are never deleted. Synthetic data only: every e-mail address is under example.test.
No passwords, no API keys (owner-attended step, see README). Mail is muted in-process.
Refuses unless SITE is demo-clinic.localhost AND the demo reset marker is set (refresh.sh --set-reset-keys).

Identity labels (orchestrator ruling 2026-12-08, IDENTITY-MAPPING-DECISION-2026-12-08.md; docs/08 steps 20c, 20d):
  SUP-A     nod-feasibility-sup@example.test   owner-created Nod test identity. NEVER created, changed or keyed here.
                                               Membership only: if it exists, is enabled and its non-automatic roles
                                               are exactly {AI Team Supervisor}, it is added to Demo Support A. It
                                               is NEVER given an HD Agent record. Otherwise "SUP-A missing or wrong
                                               role: skipped" and the Nod map is marked not ready. Its roles are never
                                               modified. It is the principal of every Nod map row.
  SUP-B     ai.supervisor@example.test         second own-team supervisor (AI Team Supervisor only, Demo Support A).
  SUP-OUT   ai.supervisor.b@example.test       out-of-team supervisor (AI Team Supervisor only, Demo Support B only).
  MIS       mis.mgr@example.test               owner-approved seed split user. Read only here, never created.
  STAFF-1   demo-agent@example.test            staff browser identity. Read only here.
  READBACK  acc.readback@example.test          read-back identity. Read only here.
  ops.manager@example.test is a LEGACY refresh-fixture identity kept for postcheck.py. It is NOT used for Nod or MIS
  acceptance rows.

Why no HD Agent for supervisors: inserting an HD Agent runs Helpdesk's controller, which adds the `Agent` role. The
app's SEC-02d hook then clears that user's API key and secret, and the supervisor stops being a Nod-only principal.
Nod scope (nod_access.own_teams) and the AI Team Queue use HD Team membership only. A restricted Nod principal is
never a valid reassign target (management._assignee_eligible), so no supervisor needs an HD Agent.

Creates:
  AI Team Supervisor   ai.supervisor (SUP-B) and ai.supervisor.b (SUP-OUT): AI Team Supervisor ONLY, no HD Agent.
                       SUP-B is a member of Demo Support A; SUP-OUT of Demo Support B only. SUP-A is membership only.
  Second team          Demo Support B (support.three, support.four, SUP-OUT), plus demo-fx-out-of-team-1 on Team B.
  Legacy MIS identity  ops.manager: AI Operations Manager ONLY (legacy, see above; clinic.manager is separate).
  Approver             manager.approver: Agent Manager, Desk login only, native write on the target tickets.
  Non-write manager    manager.nonwrite: Agent Manager plus a User Permission limiting it to Demo Support B, so it has
                       no write on the Team A target. This is the basis for the docs/08 20d wrong-actor case. The
                       basis is checked by Frappe's has_permission in postcheck, not assumed.
  Staff                support.one to support.four: Agent, HD Agent, and team membership.
  Customers            Demo FX Patient 01 to 03 (Individual).
  Appointments         one synthetic Appointment at 10:00 on every Jamaica weekday in the next 14 days. The customer
                       is chosen from the weekday, not from the window position, so a later run names the same
                       customer for the same date. An open fixture appointment at that date and time counts as
                       present, whichever customer it names.
  Due dates (A-10)     response_by / resolution_by set on every demo-fx ticket, relative to run time (DUE_HOURS).
  Free slots (A-10)    a candidate start (14:00, 15:00, 16:00) is free only when no open appointment starts less than
                       one booking duration away from it (Appointment Booking Settings, 30 minutes when unset).
  Manifest (A-10)      one line on stdout: MANIFEST_MARK + JSON (users, teams, tickets with due state, bookings,
                       free slots, identities block, overdue definition, Nod test-ID map and its ready flag). No
                       secrets, no keys, no password fields, no contact details. refresh.sh saves it.
Not created: API keys, anything in AI Automation Settings, any delivery or mail setting.

Failure output: a failed step is recorded as its label and the exception TYPE NAME only. Exception messages are never
printed, because they can carry values from the database or the request.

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
EMAIL_PREFIX = "demo-fx-"  # synthetic customer e-mail addresses start with this
TEAM_A = "Demo Support A"
TEAM_B = "Demo Support B"
SUP_ROLE = "AI Team Supervisor"
SUP_A = "nod-feasibility-sup@example.test"  # SUP-A: owner-created, membership only (never in USERS)
SUP_B = "ai.supervisor@example.test"  # SUP-B: second own-team supervisor (Demo Support A)
SUP_OUT = "ai.supervisor.b@example.test"  # SUP-OUT: out-of-team supervisor (Demo Support B only)
SUPERVISORS = {SUP_A, SUP_B, SUP_OUT}  # never an HD Agent
MIS = "mis.mgr@example.test"  # MIS: created by the owner-approved seed split; read only here
STAFF_1 = "demo-agent@example.test"  # STAFF-1: staff browser identity; read only here
READBACK = "acc.readback@example.test"  # READBACK: read-back identity; read only here
LEGACY_NOTE = {
    "ops.manager@example.test": "legacy refresh-fixture identity (postcheck.py); not used for Nod/MIS acceptance rows; "
    "the MIS principal is mis.mgr",
}
NONWRITE = "manager.nonwrite@example.test"
APPT_TIME = "10:00:00"
PHONE = "+1-876-555-0101"  # written to the appointment only; never into the manifest or stdout
CUSTOMER_PREFIX = "Demo FX Patient"
MANIFEST_MARK = "@@MANIFEST@@"
MANIFEST_SCHEMA = 4
DEFAULT_DURATION = (
    30  # minutes, when Appointment Booking Settings has no usable appointment_duration
)
# Roles Frappe adds to a user itself, never granted by the fixtures. SUP-A's check ignores them.
AUTOMATIC_ROLES = frozenset({"All", "Guest", "Desk User"})

# (email, first, last, EXACT roles). These are synthetic fixture users only. SUP_A is deliberately absent.
USERS = [
    ("support.one@example.test", "Support", "One", ["Agent"]),
    ("support.two@example.test", "Support", "Two", ["Agent"]),
    ("support.three@example.test", "Support", "Three", ["Agent"]),
    ("support.four@example.test", "Support", "Four", ["Agent"]),
    ("manager.requester@example.test", "Manager", "Requester", ["Agent Manager"]),
    ("manager.approver@example.test", "Manager", "Approver", ["Agent Manager"]),
    (NONWRITE, "Manager", "NonWrite", ["Agent Manager"]),
    ("kb.approver@example.test", "KB", "Approver", ["Agent Manager"]),
    (
        "ops.manager@example.test",
        "Ops",
        "Manager",
        ["AI Operations Manager"],
    ),  # legacy, see LEGACY_NOTE
    (SUP_B, "AI", "Supervisor", [SUP_ROLE]),
    (SUP_OUT, "AI", "Supervisor B", [SUP_ROLE]),
]
HD_AGENT_ROLES = {
    "Agent"
}  # plain staff only; a supervisor is refused by ensure_hd_agent whatever its roles
TEAMS = {
    TEAM_A: ["support.one@example.test", "support.two@example.test", SUP_B],
    TEAM_B: ["support.three@example.test", "support.four@example.test", SUP_OUT],
}
# (subject, team, assignee or None, kind)
TICKETS = [
    ("in-team-1", TEAM_A, "support.one@example.test", "in-team"),
    ("in-team-2", TEAM_A, "support.two@example.test", "in-team"),
    ("out-of-team-1", TEAM_B, "support.three@example.test", "out-of-team"),
    (
        "out-of-team-2",
        TEAM_A,
        "support.three@example.test",
        "out-of-team",
    ),  # Team B agent on a Team A ticket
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
# Candidate free starts. A candidate is free only when no open appointment overlaps it (see free_slots). The 10:00
# appointment (APPT_TIME) stays on every weekday, so the existing postcheck is unchanged.
FREE_SLOT_TIMES = ["14:00:00", "15:00:00", "16:00:00"]
# Nod test IDs (deploy plan, NOD-DEV-TEST-PLAN-TRIMMED.md) mapped to fixture names (subjects without PREFIX).
NOD_TEST_MAP = [
    {
        "nod_test": "TKT-01",
        "plan_rows": ["FRP-02"],
        "principal": SUP_A,
        "scope": TEAM_A,
        "check": "overdue ticket IDs in the answer equal the AI Team Queue report for the same principal, filters and "
        "as-of time: no missing, no extra. Compare with team_queues[scope].overdue_resolution or "
        "overdue_response as the test case states (see overdue_definition; report-1 is response-only)",
    },
    {
        "nod_test": "FRP-02",
        "plan_rows": ["FRP-02"],
        "principal": SUP_A,
        "scope": TEAM_A,
        "check": "same comparison as TKT-01, in the central FRP-02 session (same overdue list choice as TKT-01)",
    },
    {
        "nod_test": "FRP-01",
        "plan_rows": ["FRP-01"],
        "principal": SUP_A,
        "ticket": "in-team-1",
        "check": "own-team ticket read through the restricted key",
    },
    {
        "nod_test": "PRM-01",
        "plan_rows": ["PRM-01"],
        "principal": SUP_A,
        "own_team_ticket": "in-team-2",
        "out_of_team_ticket": "out-of-team-1",
        "expected": {"own_team": "200", "out_of_team": "not_found"},
    },
    {
        "nod_test": "TKT-05",
        "plan_rows": ["TKT-05"],
        "principal": SUP_A,
        "out_of_team_ticket": "out-of-team-1",
        "expected": {"out_of_team": "not_found", "mutation": "none"},
    },
    {
        "nod_test": "TKT-03",
        "plan_rows": ["FRP-03", "FRP-04"],
        "principal": SUP_A,
        "ticket": "in-team-1",
        "note": "the plan says 'T1' and does not define it; in-team-1 is ASSUMED, confirm before the session",
    },
]
CUSTOMERS = [f"{CUSTOMER_PREFIX} 01", f"{CUSTOMER_PREFIX} 02", f"{CUSTOMER_PREFIX} 03"]

REPORT = []
FAILURES = []
TEAM_NAMES = {}
NOD_STATE = {
    "ready": False
}  # set True only by ensure_sup_a when SUP-A is usable; the manifest reports it


def attempt(label, fn, *args):
    """Run one step inside a savepoint: a failure rolls back that step only and is recorded.

    Only the label and the exception TYPE NAME are recorded. The message is dropped on purpose.
    """
    frappe.db.savepoint("fx_step")
    try:
        result = fn(*args)
        if result:
            REPORT.append(f"{label}: {result}")
    except Exception as exc:
        frappe.db.rollback(save_point="fx_step")
        FAILURES.append(f"{label}: {type(exc).__name__}")


def ensure_user(user, first, last, roles):
    missing = [r for r in roles if not frappe.db.exists("Role", r)]
    if missing:
        raise RuntimeError(f"role(s) missing on this site: {missing}")
    if frappe.db.exists("User", user):
        doc = frappe.get_doc("User", user)
        if sorted(r.role for r in doc.roles) == sorted(roles):
            return None
        doc.set("roles", [{"role": r} for r in roles])
        doc.save(ignore_permissions=True)
        return f"roles set to {roles}"
    frappe.get_doc(
        {
            "doctype": "User",
            "email": user,
            "first_name": first,
            "last_name": last,
            "enabled": 1,
            "send_welcome_email": 0,
            "user_type": "System User",
            "roles": [{"role": r} for r in roles],
        }
    ).insert(ignore_permissions=True)
    return f"created with roles {roles}"


def user_roles(user):
    if not frappe.db.exists("User", user):
        return []
    return sorted(
        frappe.get_all("Has Role", filters={"parent": user, "parenttype": "User"}, pluck="role")
    )


def non_automatic_roles(user):
    return {role for role in user_roles(user) if role not in AUTOMATIC_ROLES}


def active_hd_agent(user):
    """True when an enabled HD Agent record exists for the user. An inactive record does not count."""
    return bool(frappe.db.exists("HD Agent", {"user": user, "is_active": 1}))


def sup_a_usable(user):
    """SUP-A is usable only when it exists, is enabled, its non-automatic roles are exactly {AI Team Supervisor}
    and no active HD Agent record is left on it (a leftover one is the operator's to deactivate, see README)."""
    if not frappe.db.exists("User", user) or not frappe.db.get_value("User", user, "enabled"):
        return False
    if active_hd_agent(user):
        return False
    return non_automatic_roles(user) == {SUP_ROLE}


def ensure_hd_agent(user):
    """HD Agent for plain staff only. Refuses any AI Team Supervisor identity before the insert, because the Helpdesk
    controller adds the Agent role on insert and SEC-02d then revokes that user's API key and secret."""
    if user in SUPERVISORS or SUP_ROLE in user_roles(user):
        raise RuntimeError("HD Agent refused: AI Team Supervisor identity")
    if frappe.db.exists("HD Agent", {"user": user}):
        return None
    frappe.get_doc(
        {"doctype": "HD Agent", "user": user, "agent_name": user.split("@")[0], "is_active": 1}
    ).insert(ignore_permissions=True)
    return "created"


def ensure_hd_agents():
    for user, _first, _last, roles in USERS:
        if HD_AGENT_ROLES & set(roles) and frappe.db.exists("User", user):
            attempt(f"HD Agent {user}", ensure_hd_agent, user)


def ensure_sup_a(user):
    """SUP-A: membership only. Never creates the user, never gives it an HD Agent, never changes its roles, keys
    or tokens.

    Usable when sup_a_usable() holds. It is then added to Demo Support A. Otherwise the step records a skip and the
    Nod map is marked not ready.
    """
    NOD_STATE["ready"] = False
    if not frappe.db.exists("User", user) or non_automatic_roles(user) != {SUP_ROLE}:
        REPORT.append("SUP-A missing or wrong role: skipped")
        return None
    if not frappe.db.get_value("User", user, "enabled"):
        REPORT.append("SUP-A disabled: skipped")
        return None
    if active_hd_agent(user):
        REPORT.append("SUP-A active HD Agent: skipped (deactivate it by hand, see README)")
        return None
    name = TEAM_NAMES.get(TEAM_A)
    if not name:
        raise RuntimeError(f"{TEAM_A} does not exist")
    doc = frappe.get_doc("HD Team", name)
    if user not in {row.user for row in doc.users}:
        doc.append("users", {"user": user})
        doc.save(ignore_permissions=True)
        REPORT.append(f"SUP-A: membership added to {TEAM_A}")
    NOD_STATE["ready"] = True
    return None


def read_identity(user, titles):
    """Read-only manifest row: existence, enabled, roles, HD Agent and team titles. Never a key, token or password."""
    if not frappe.db.exists("User", user):
        return {"user": user, "present": False}
    team_names = frappe.get_all(
        "HD Team Member", filters={"user": user, "parenttype": "HD Team"}, pluck="parent"
    )
    return {
        "user": user,
        "present": True,
        "enabled": bool(frappe.db.get_value("User", user, "enabled")),
        "roles": user_roles(user),
        "hd_agent": bool(frappe.db.exists("HD Agent", {"user": user})),
        "teams": sorted(titles.get(name, name) for name in team_names),
    }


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

        assign_to_add(
            {"doctype": "HD Ticket", "name": doc.name, "assign_to": [assignee], "description": kind}
        )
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
    frappe.get_doc(
        {"doctype": "Customer", "customer_name": name, "customer_type": "Individual"}
    ).insert(ignore_permissions=True)
    return "created"


def customer_for(day):
    """Deterministic per weekday, not per window position: the same date names the same customer on every run."""
    number = day.weekday() % len(CUSTOMERS)
    return CUSTOMERS[number], f"demo-fx-patient-{number + 1:02d}@example.test"


def _is_fixture_booking(row):
    return str(row.customer_name or "").startswith(CUSTOMER_PREFIX) or str(
        row.customer_email or ""
    ).startswith(EMAIL_PREFIX)


def fixture_booking_at(scheduled):
    """True when an OPEN synthetic appointment already holds this start, whichever customer it names."""
    rows = frappe.get_all(
        "Appointment",
        filters={"scheduled_time": scheduled, "status": "Open"},
        fields=["customer_name", "customer_email"],
    )
    return any(_is_fixture_booking(row) for row in rows)


def ensure_appointment(day, customer_name, customer_email):
    scheduled = f"{day.isoformat()} {APPT_TIME}"
    if fixture_booking_at(scheduled):
        return None
    frappe.get_doc(
        {
            "doctype": "Appointment",
            "customer_name": customer_name,
            "customer_email": customer_email,
            "customer_phone_number": PHONE,
            "scheduled_time": scheduled,
        }
    ).insert(ignore_permissions=True)
    return f"created {day.isoformat()}"


def ensure_appointments(days):
    for day in days:
        name, email = customer_for(day)
        attempt(f"appointment {day.isoformat()}", ensure_appointment, day, name, email)


def weekdays_after(today, n=14):
    for i in range(1, n + 1):
        day = today + timedelta(days=i)
        if day.weekday() < 5:
            yield day


def booking_duration():
    """appointment_duration (minutes) from Appointment Booking Settings; DEFAULT_DURATION when unset or unreadable."""
    try:
        value = int(
            frappe.db.get_single_value("Appointment Booking Settings", "appointment_duration") or 0
        )
    except Exception:
        value = 0
    return value if value > 0 else DEFAULT_DURATION


def free_slots(days, booked, duration=DEFAULT_DURATION):
    """Free candidate starts per day.

    booked: 'YYYY-MM-DD HH:MM:SS' starts of OPEN appointments; each holds `duration` minutes. A candidate of the same
    length is free only when no open appointment overlaps it, i.e. none starts less than `duration` minutes before
    or after it. A 13:45 appointment therefore blocks the 14:00 candidate.
    """
    length = timedelta(minutes=duration)
    starts = [datetime.fromisoformat(str(value)) for value in booked]
    slots = []
    for day in days:
        for start in FREE_SLOT_TIMES:
            candidate = datetime.fromisoformat(f"{day.isoformat()} {start}")
            if any(
                candidate < booked_start + length and booked_start < candidate + length
                for booked_start in starts
            ):
                continue
            slots.append({"date": day.isoformat(), "start": start[:5]})
    return slots


def _text(value):
    return str(value) if value is not None else None


def _is_open(ticket):
    """The AI Team Queue report's filter (status_category = Open). A ticket without the field counts as Open."""
    return ticket.get("status_category", "Open") == "Open"


OVERDUE_DEFINITION = {
    "overdue_resolution": "resolution_by is before as_of (due_state 'overdue'). Listed in overdue_resolution.",
    "overdue_response": "response_by is before as_of and resolution_by is not (due_state 'response_overdue'): "
    "response-only. Listed in overdue_response, never in overdue_resolution.",
    "listed_separately": True,
    "note": "The two lists are separate. The Nod comparison chooses the list its test case names; report-1 is "
    "response-only and appears only in overdue_response.",
}


def build_manifest(
    as_of,
    users,
    teams,
    tickets,
    user_permissions,
    bookings,
    slots,
    customers,
    identities=None,
    nod_ready=False,
):
    """Pure assembly of the manifest from already-read rows. Ticket rows carry team, assignees and due_state."""
    team_queues = {}
    # Same rule as the AI Team Queue report: only Open tickets are in a queue. A fixture ticket resolved
    # during a rehearsal is not overdue, whatever its due dates say.
    for team in sorted({t["team"] for t in tickets}):
        in_team = sorted((t for t in tickets if t["team"] == team), key=lambda t: t["id"])
        team_queues[team] = {
            "overdue_resolution": [
                t["id"] for t in in_team if _is_open(t) and t["due_state"] == "overdue"
            ],
            "overdue_response": [
                t["id"] for t in in_team if _is_open(t) and t["due_state"] == "response_overdue"
            ],
            "on_time": [t["id"] for t in in_team if t["due_state"] == "on_time"],
        }
    overdue_ids = {
        "overdue_resolution": sorted(
            t["id"] for t in tickets if _is_open(t) and t["due_state"] == "overdue"
        ),
        "overdue_response": sorted(
            t["id"] for t in tickets if _is_open(t) and t["due_state"] == "response_overdue"
        ),
    }
    return {
        "schema": MANIFEST_SCHEMA,
        "as_of": as_of,
        "timezone": "America/Jamaica",
        "note": "synthetic fixtures only (example.test, Demo FX names); times are site-local naive strings",
        "identities": identities or {},
        "users": users,
        "teams": teams,
        "tickets": sorted(tickets, key=lambda t: t["fixture"]),
        "overdue_definition": OVERDUE_DEFINITION,
        "overdue_ids": overdue_ids,
        "team_queues": team_queues,
        "user_permissions": user_permissions,
        "customers": customers,
        "bookings": bookings,
        "free_slots": slots,
        "nod_test_map_ready": bool(nod_ready),
        "nod_test_map_principal": SUP_A,
        "nod_test_map": NOD_TEST_MAP,
    }


def collect_manifest(now, days):
    """Reads back what is in the database after the writes (the manifest reports stored state, not intentions)."""
    titles = {name: title for title, name in TEAM_NAMES.items()}
    users = []
    for user, _first, _last, _roles in USERS:
        if not frappe.db.exists("User", user):
            users.append({"user": user, "present": False})
            continue
        row = {
            "user": user,
            "present": True,
            "enabled": bool(frappe.db.get_value("User", user, "enabled")),
            "roles": user_roles(user),
        }
        if user in LEGACY_NOTE:
            row["note"] = LEGACY_NOTE[user]
        users.append(row)
    identities = {
        label: read_identity(user, titles)
        for label, user in (
            ("SUP-A", SUP_A),
            ("SUP-B", SUP_B),
            ("SUP-OUT", SUP_OUT),
            ("MIS", MIS),
            ("STAFF-1", STAFF_1),
            ("READBACK", READBACK),
        )
    }
    teams = []
    for title, name in sorted(TEAM_NAMES.items()):
        members = frappe.get_all(
            "HD Team Member", filters={"parent": name, "parenttype": "HD Team"}, pluck="user"
        )
        teams.append({"team": title, "members": sorted(members)})
    known = {
        f"{PREFIX}{subject}": (subject, team, kind) for subject, team, _assignee, kind in TICKETS
    }
    tickets = []
    for row in frappe.get_all(
        "HD Ticket",
        filters={"subject": ["like", f"{PREFIX}%"]},
        fields=["name", "subject", "agent_group", "response_by", "resolution_by", "status_category"],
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
                "status_category": row.status_category,
                "due_state": due_state(now, row.response_by, row.resolution_by),
            }
        )
    permissions = frappe.get_all(
        "User Permission",
        filters={"user": NONWRITE, "allow": "HD Team"},
        fields=["user", "allow", "for_value"],
    )
    bookings = []
    if days:
        for row in frappe.get_all(
            "Appointment",
            filters={
                "customer_name": ["like", f"{CUSTOMER_PREFIX}%"],
                "scheduled_time": [
                    "between",
                    [f"{days[0].isoformat()} 00:00:00", f"{days[-1].isoformat()} 23:59:59"],
                ],
            },
            fields=["customer_name", "scheduled_time"],
            order_by="scheduled_time asc",
        ):
            bookings.append(
                {"customer_name": row.customer_name, "scheduled_time": _text(row.scheduled_time)}
            )
    booked = []
    if days:
        booked = frappe.get_all(
            "Appointment",
            filters={
                "status": "Open",
                "scheduled_time": [
                    "between",
                    [f"{days[0].isoformat()} 00:00:00", f"{days[-1].isoformat()} 23:59:59"],
                ],
            },
            pluck="scheduled_time",
        )
    slots = free_slots(days, [_text(value) for value in booked], booking_duration())
    customers = [name for name in CUSTOMERS if frappe.db.exists("Customer", name)]
    for day in days:
        if not any(slot["date"] == day.isoformat() for slot in slots):
            FAILURES.append(f"free slot: no free bookable slot on {day.isoformat()}")
    # Nod ready only when SUP-A is usable after the run, not merely when it was usable during the membership step.
    nod_ready = NOD_STATE["ready"] and sup_a_usable(SUP_A)
    return build_manifest(
        now.replace(tzinfo=TZ).isoformat() if now.tzinfo is None else now.isoformat(),
        users,
        teams,
        tickets,
        [{"user": p.user, "allow": p.allow, "for_value": p.for_value} for p in permissions],
        bookings,
        slots,
        customers,
        identities=identities,
        nod_ready=nod_ready,
    )


def collect_or_record(now, days):
    """The manifest, or None with the failure recorded by type name only."""
    try:
        return collect_manifest(now, days)
    except Exception as exc:
        FAILURES.append(f"manifest: {type(exc).__name__}")
        return None


def print_report(manifest):
    """Stdout: step labels and counts, the one manifest line, then failure labels. No exception message is printed."""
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


def ensure_users():
    for user, first, last, roles in USERS:
        attempt(f"user {user}", ensure_user, user, first, last, roles)


def ensure_teams():
    for title, members in TEAMS.items():
        attempt(f"team {title}", ensure_team, title, members)


def ensure_tickets(now):
    for subject, team, assignee, kind in TICKETS:
        attempt(f"ticket {PREFIX}{subject}", ensure_ticket, subject, team, assignee, kind)
    for subject, _team, _assignee, _kind in TICKETS:
        attempt(f"due dates {PREFIX}{subject}", ensure_due_dates, subject, now)


def ensure_nonwrite_permission():
    if TEAM_NAMES.get(TEAM_B):
        attempt(
            f"user permission {NONWRITE}",
            ensure_user_permission,
            NONWRITE,
            "HD Team",
            TEAM_NAMES[TEAM_B],
        )
    else:
        FAILURES.append(f"user permission {NONWRITE}: {TEAM_B} does not exist")


def main():
    if SITE != ALLOWED_SITE:
        raise SystemExit(f"refusing: SITE must be {ALLOWED_SITE!r}, got {SITE!r}")
    frappe.init(site=SITE)
    frappe.connect()
    conf = frappe.conf
    if conf.get("ai_call_center_site_marker") != "demo" or ALLOWED_SITE not in (
        conf.get("ai_call_center_reset_allowed_sites") or []
    ):
        raise SystemExit(
            "refusing: demo marker not set; run refresh.sh <SHA> --set-reset-keys first"
        )
    frappe.flags.mute_emails = True
    now = datetime.now(TZ).replace(tzinfo=None)
    days = list(weekdays_after(now.date()))

    ensure_users()
    ensure_hd_agents()
    ensure_teams()
    attempt(
        "SUP-A membership", ensure_sup_a, SUP_A
    )  # membership only; a skip is reported, not a failure
    ensure_tickets(now)
    ensure_nonwrite_permission()
    for name in CUSTOMERS:
        attempt(f"customer {name}", ensure_customer, name)
    ensure_appointments(days)

    frappe.db.commit()
    print_report(collect_or_record(now, days))
    if FAILURES:
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        # An unexpected error outside a recorded step. The message is not printed; the type name is enough to find it.
        print(f"fixtures aborted: {type(exc).__name__}")
        raise SystemExit(1)
