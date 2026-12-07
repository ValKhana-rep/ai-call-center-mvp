"""Synthetic C' fixtures for the acc-demo Hub (FINAL, owner directive 2026-12-03).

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
Not created: API keys, anything in AI Automation Settings, any delivery or mail setting.

Field names for HD Agent, HD Ticket, HD Team, Customer and Appointment follow the doctypes as the apps define them.
They are NOT verified against a live insert. Any failure is reported and the script exits 1.
"""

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
NONWRITE = "manager.nonwrite@example.test"
APPT_TIME = "10:00:00"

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
    ("ai.supervisor@example.test", "AI", "Supervisor", ["AI Team Supervisor"]),
]
HD_AGENT_ROLES = {"Agent", "AI Team Supervisor"}
TEAMS = {
    TEAM_A: ["support.one@example.test", "support.two@example.test", "ai.supervisor@example.test"],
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
CUSTOMERS = ["Demo FX Patient 01", "Demo FX Patient 02", "Demo FX Patient 03"]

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

    for email, first, last, roles in USERS:
        attempt(f"user {email}", ensure_user, email, first, last, roles)
    for email, _first, _last, roles in USERS:
        if HD_AGENT_ROLES & set(roles) and frappe.db.exists("User", email):
            attempt(f"HD Agent {email}", ensure_hd_agent, email)
    for title, members in TEAMS.items():
        attempt(f"team {title}", ensure_team, title, members)
    for subject, team, assignee, kind in TICKETS:
        attempt(f"ticket {PREFIX}{subject}", ensure_ticket, subject, team, assignee, kind)
    if TEAM_NAMES.get(TEAM_B):
        attempt(f"user permission {NONWRITE}", ensure_user_permission, NONWRITE, "HD Team", TEAM_NAMES[TEAM_B])
    else:
        FAILURES.append(f"user permission {NONWRITE}: {TEAM_B} does not exist")
    for name in CUSTOMERS:
        attempt(f"customer {name}", ensure_customer, name)
    for index, day in enumerate(weekdays_next(14)):
        number = index % len(CUSTOMERS)
        name = CUSTOMERS[number]
        email = f"demo-fx-patient-{number + 1:02d}@example.test"
        attempt(f"appointment {day.isoformat()}", ensure_appointment, day, name, email, "+1-876-555-0101")

    frappe.db.commit()
    print("fixtures report (names and counts only):")
    for line in REPORT or ["nothing to do (already present)"]:
        print(" -", line)
    if FAILURES:
        print("FAILED steps:")
        for line in FAILURES:
            print(" !", line)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
