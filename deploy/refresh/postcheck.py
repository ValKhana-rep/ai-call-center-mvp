"""acc-demo state probe and verification for the FINAL refresh (owner directive 2026-12-03). Read-only.

Runs inside the backend container with the bench interpreter. refresh.sh drives it with `dc.sh exec`.
Environment:
  SITE          site name (demo-clinic.localhost)
  MODE          capture          pre-refresh state: flags, names, revision marker, app versions
                verify           post-migrate and post-deploy checks (structure, time zone, scheduler, mail, flags, realtime)
                verify-fixtures  verify plus the C' fixture assertions (run after fixtures.py)
  EXPECT_SHA    the target revision the mounted REVISION marker must equal (verify modes)
  PUBLIC_HTTP_PORT  the frontend's published HTTP port as refresh.sh found it; empty when unknown (verify modes,
                deploy/README.md section 11)
Output: one line "@@JSON@@{...}". Names, flags, counts, versions and the revision marker only. Never secrets,
never API keys, never password hashes, never personal data (the demo is synthetic). Each check group runs under its
own guard: an exception is a failed check, never a pass, and it does not hide the groups after it.
Keep the constants below in sync with fixtures.py.
"""

import json
import os
import pathlib
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import frappe

SITE = os.environ["SITE"]
MODE = os.environ.get("MODE", "capture")
EXPECT_SHA = os.environ.get("EXPECT_SHA", "")
EXPECT_TZ = "America/Jamaica"

APPS_ROOT = pathlib.Path("/home/frappe/frappe-bench/apps")
APP = APPS_ROOT / "ai_call_center"  # bind-mounted release (read-only)
MODULE = APP / "ai_call_center" / "ai_call_center"
SEED = APP / "ai_call_center" / "seed"

# Synthetic recipients only: the reserved example domains (RFC 2606 example.com, RFC 6761 example.test).
SYNTHETIC_DOMAINS = ("example.com", "example.test")
REQUIRED_DOCTYPES = ("AI Handoff Grant", "AI Event Delivery", "AI Automation Settings")
REQUIRED_ROLES = ("AI Automation", "AI Operations Manager", "AI Team Supervisor")  # Nod role: int/p7b-nod-read
REQUIRED_REPORTS = ("AI Team Queue",)  # Nod report: int/p7b-nod-read
VERSION_APPS = ("frappe", "erpnext", "helpdesk", "crm", "telephony", "ai_call_center")
TEAM_A = "Demo Support A"
TEAM_B = "Demo Support B"
SUP_A = "nod-feasibility-sup@example.test"  # owner-created; membership only, checked only when it exists
SUP_B = "ai.supervisor@example.test"  # own-team supervisor, Demo Support A
SUP_OUT = "ai.supervisor.b@example.test"  # out-of-team supervisor, Demo Support B only
SUP_ROLE = "AI Team Supervisor"
AUTOMATIC_ROLES = frozenset({"All", "Guest", "Desk User"})  # Frappe adds these itself; fixtures.py has the same set
MIS = "ops.manager@example.test"
APPROVER = "manager.approver@example.test"
NONWRITE = "manager.nonwrite@example.test"
STAFF = ("support.one@example.test", "support.two@example.test")
TARGET_TICKETS = ("demo-fx-mgmt-target-1", "demo-fx-mgmt-target-2")  # HD Ticket subjects
OUT_OF_TEAM = "demo-fx-out-of-team-1"
FX_CUSTOMER_PREFIX = "Demo FX Patient"
FX_APPT_PREFIX = "Demo FX"
WEEKDAYS = {"Monday", "Tuesday", "Wednesday", "Thursday", "Friday"}
# Realtime (socket.io) settings, deploy/README.md section 11. Keep in sync with deploy/lib/realtime_conf.py.
REALTIME_WEBSERVER_HOST = "backend"
REALTIME_WEBSERVER_PORT = 8000
REALTIME_LISTEN_PORT = 9000  # the websocket's own port: nginx sends /socket.io to websocket:9000
DEFAULT_HTTP_PORTS = (80, 443)
CHECK_RT_WEBSERVER = "realtime: common webserver_host is backend and webserver_port is 8000"
CHECK_RT_LISTEN = "realtime: common socketio_port is absent or 9000 (the websocket's listen port)"
CHECK_RT_SITE = "realtime: site socketio_port equals the published HTTP port"
CHECK_RT_SITE_UNKNOWN = "realtime: site socketio_port not checked (published HTTP port unknown)"
CHECK_RT_SITE_DEFAULT = "realtime: site socketio_port not needed (published HTTP port 80 or 443)"

CHECKS = []


def is_synthetic_address(address):
    """True when the text after the last "@" is exactly a synthetic domain, in any case. A longer domain that
    merely ends in one (example.com.evil.org, sub.example.com) is not synthetic, and neither is an address without
    a local part or without "@"."""
    local, sep, domain = str(address or "").rpartition("@")
    return bool(sep and local and domain.lower() in SYNTHETIC_DOMAINS)


def check(name, ok, detail=""):
    CHECKS.append({"check": name, "ok": bool(ok), "detail": str(detail)})


def guarded(label, fn, *args):
    try:
        fn(*args)
    except Exception as exc:  # an error is a failed check, never a pass
        check(f"{label} ran to completion", False, type(exc).__name__)


def flag(value):
    return str(value).strip().lower() in ("1", "true", "yes")


def read_version(app):
    init = APPS_ROOT / app / app / "__init__.py"
    if not init.exists():
        return None
    match = re.search(r"""__version__\s*=\s*["']([^"']+)["']""", init.read_text(encoding="utf-8"))
    return match.group(1) if match else None


def revision_marker():
    path = APP / "REVISION"
    return path.read_text(encoding="utf-8").strip() if path.exists() else None


def mounted_doctypes():
    """DocType name -> directory, read from the mounted tree (not from the database)."""
    out = {}
    for path in sorted(MODULE.glob("doctype/*/*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("doctype") == "DocType":
            out[data["name"]] = path.parent.name
    return out


def seeded_roles():
    names = []
    for path in sorted(SEED.glob("*.json")):
        for record in json.loads(path.read_text(encoding="utf-8")):
            if record.get("doctype") == "Role":
                names.append(record["name"])
    return names


def user_roles(user):
    return sorted(frappe.get_all("Has Role", filters={"parent": user, "parenttype": "User"}, pluck="role"))


def ticket_grants(role):
    """Count native HD Ticket grants (standard and customised) for one role."""
    count = 0
    for doctype in ("DocPerm", "Custom DocPerm"):
        count += frappe.db.count(doctype, {"parent": "HD Ticket", "role": role})
    return count


def level9_read_roles():
    roles = set()
    for doctype in ("DocPerm", "Custom DocPerm"):
        roles.update(frappe.get_all(doctype, filters={"parent": "HD Ticket", "permlevel": 9, "read": 1}, pluck="role"))
    return roles


def ticket_name(subject):
    return frappe.db.get_value("HD Ticket", {"subject": subject}, "name")


def can_write(user, subject):
    """True or False from Frappe's own permission check for that user; None when the ticket is absent."""
    name = ticket_name(subject)
    if not name:
        return None
    return bool(frappe.has_permission("HD Ticket", "write", doc=frappe.get_doc("HD Ticket", name), user=user))


def team_name(title):
    return frappe.db.get_value("HD Team", {"team_name": title}, "name")


def team_memberships(user):
    return frappe.get_all("HD Team Member", filters={"user": user}, pluck="parent")


def server_script_enabled():
    """Frappe's own gate (frappe/utils/safe_exec.py is_safe_exec_enabled): plain bool() of the COMMON site config only.
    Not merged frappe.conf (a site_config value is ignored for this key) and not flag() (any non-empty value, even
    the string "false", enables Server Scripts)."""
    return bool(frappe.get_common_site_config().get("server_script_enabled"))


def capture_state():
    conf = frappe.conf
    outgoing = frappe.get_all("Email Account", filters={"enable_outgoing": 1}, pluck="name")
    try:
        delivery = frappe.db.get_single_value("AI Automation Settings", "enabled")
    except Exception:
        delivery = "unavailable"  # the doctype is absent on this revision
    versions = {app: read_version(app) for app in VERSION_APPS if app != "ai_call_center"}
    versions["ai_call_center"] = read_version("ai_call_center") or revision_marker()
    return {
        "site": SITE,
        "revision_marker": revision_marker(),
        "versions": versions,
        "time_zone": frappe.db.get_single_value("System Settings", "time_zone"),
        "pause_scheduler": flag(conf.get("pause_scheduler")),
        "mute_emails": conf.get("mute_emails"),
        "outgoing_email_accounts": sorted(outgoing),
        "allow_tests": flag(conf.get("allow_tests")),
        "developer_mode": flag(conf.get("developer_mode")),
        "server_script_enabled": server_script_enabled(),
        "reset_marker": conf.get("ai_call_center_site_marker"),
        "reset_allowed_sites": conf.get("ai_call_center_reset_allowed_sites"),
        "demo_user_present": bool(frappe.db.exists("User", "demo-agent@example.test")),
        "delivery_enabled": delivery,
    }


# ---- verify: structure, release and nod apply ------------------------------------------------------------------------
def structure_checks(state):
    marker = state["revision_marker"]
    check(
        "app revision marker equals target",
        bool(EXPECT_SHA) and marker == EXPECT_SHA,
        f"marker={(marker or 'missing')[:12]} expected={EXPECT_SHA[:12]}",
    )
    doctypes = mounted_doctypes()
    missing = sorted(name for name in doctypes if not frappe.db.exists("DocType", name))
    check(f"all {len(doctypes)} doctypes of the mounted tree exist (migrate applied)", not missing, ",".join(missing))
    for name in REQUIRED_DOCTYPES:
        check(f"required doctype {name}", name in doctypes and frappe.db.exists("DocType", name))
    for role in sorted(set(REQUIRED_ROLES) | set(seeded_roles())):
        check(f"role {role} exists", frappe.db.exists("Role", role))
    for report in REQUIRED_REPORTS:
        check(f"report {report} exists (nod_access.apply ran)", frappe.db.exists("Report", report))
    field = frappe.get_meta("HD Ticket").get_field("raised_by")
    permlevel = getattr(field, "permlevel", None)
    check("HD Ticket.raised_by is permission level 9 (nod_access.apply ran)", permlevel == 9, f"permlevel={permlevel}")
    missing_versions = [app for app in VERSION_APPS if not state["versions"].get(app)]
    check("app versions readable", not missing_versions, ",".join(missing_versions))


# ---- verify: time zone, scheduler, mail, recipients, flags, booking --------------------------------------------------
def runtime_checks(state):
    check("time zone is America/Jamaica", state["time_zone"] == EXPECT_TZ, f"time_zone={state['time_zone']}")
    try:
        ZoneInfo(EXPECT_TZ)
        tz_db = True
    except Exception:
        tz_db = False
    check("zone database loads America/Jamaica", tz_db)
    check("scheduler is ON (pause_scheduler not set)", not state["pause_scheduler"])

    outbound = []
    if flag(state["mute_emails"]):
        outbound.append("mute_emails=1")
    if not state["outgoing_email_accounts"]:
        outbound.append("no enabled outgoing Email Account")
    check(
        "outbound customer email disabled (mute_emails=1 or no outgoing Email Account)",
        bool(outbound),
        "; ".join(outbound) or f"outgoing accounts={len(state['outgoing_email_accounts'])}",
    )

    users = frappe.get_all("User", filters={"name": ["not in", ["Administrator", "Guest"]]}, pluck="name")
    bad_users = [u for u in users if not is_synthetic_address(u)]
    contacts = frappe.get_all("Contact Email", pluck="email_id")
    bad_contacts = [c for c in contacts if not is_synthetic_address(c)]
    check("synthetic recipients only: user e-mails", not bad_users, f"non-synthetic={len(bad_users)} of {len(users)}")
    check(
        "synthetic recipients only: contact e-mails",
        not bad_contacts,
        f"non-synthetic={len(bad_contacts)} of {len(contacts)}",
    )

    check("allow_tests is off", not state["allow_tests"])
    check("developer_mode is off", not state["developer_mode"])
    # docs/04 "Server Script: No" for every role. Verifies the bench-wide (common_site_config) setting, which is the
    # only one Frappe reads. Reports the key name and truthiness only, never a value.
    check(
        "server_script_enabled is absent or off",
        not state.get("server_script_enabled", False),
        f"server_script_enabled truthy={bool(state.get('server_script_enabled', False))}",
    )
    delivery = str(state["delivery_enabled"])
    check(
        "delivery state recorded (AI Automation Settings.enabled)",
        delivery in ("0", "1", "False", "True", "None"),
        f"enabled={delivery}",
    )
    check("demo user demo-agent@example.test still present", state["demo_user_present"])


def booking_checks():
    booking = frappe.get_single("Appointment Booking Settings")
    weekdays = {row.day_of_week for row in booking.availability_of_slots}
    check("appointment booking: scheduling enabled", flag(booking.enable_scheduling))
    check(
        "appointment booking: advance_booking_days covers 14 days",
        int(booking.advance_booking_days or 0) >= 14,
        f"advance_booking_days={booking.advance_booking_days}",
    )
    check("appointment booking: Monday to Friday availability", WEEKDAYS <= weekdays, sorted(WEEKDAYS - weekdays))
    check("appointment booking: holiday list set", bool(booking.holiday_list))
    # Owner decision 2026-12-08 (US-E1 / E2E-12, E2E-40): Agent reads Appointment, read and report only.
    # Expected grant = the app's own constant, all 15 permission fields (never a hand-written list). Imported here,
    # not at module level: the supervisor gate tests load this file without the app installed.
    from ai_call_center.booking_setup import AGENT_APPOINTMENT_RIGHTS

    expected = {right: int(value) for right, value in AGENT_APPOINTMENT_RIGHTS.items()}
    agent_rows = frappe.get_all(
        "Custom DocPerm",
        filters={"parent": "Appointment", "role": "Agent"},
        fields=["permlevel", "if_owner", *expected],
    )
    granted = sorted(right for right, value in expected.items() if value)
    row = agent_rows[0] if len(agent_rows) == 1 else None
    matches = (
        row is not None
        and int(row.permlevel or 0) == 0
        and not flag(row.if_owner)
        and {right: int(row.get(right) or 0) for right in expected} == expected
    )
    check(
        "Appointment: Agent has exactly one row, permlevel 0, exactly AGENT_APPOINTMENT_RIGHTS (owner 2026-12-08)",
        matches,
        f"rows={len(agent_rows)} expected_granted={granted}",
    )


# ---- verify: realtime (socket.io) settings ---------------------------------------------------------------------------
def port_text(value):
    """A port for check details: the number, "absent" or "not a number"; never any other configuration value."""
    if value is None:
        return "absent"
    text = str(value).strip()
    return text if text.isdigit() else "not a number"


def realtime_checks():
    """deploy/README.md section 11. webserver_* and the listen port are read from the common config only (as the
    websocket reads them); the pages' socketio_port from merged frappe.conf (as their boot reads it)."""
    common = frappe.get_common_site_config()
    host_ok = common.get("webserver_host") == REALTIME_WEBSERVER_HOST
    port = port_text(common.get("webserver_port"))
    check(
        CHECK_RT_WEBSERVER,
        host_ok and port == str(REALTIME_WEBSERVER_PORT),
        f"webserver_host_ok={host_ok} webserver_port={port}",
    )
    listen = common.get("socketio_port")
    check(
        CHECK_RT_LISTEN,
        listen is None or port_text(listen) == str(REALTIME_LISTEN_PORT),
        f"socketio_port={port_text(listen)}",
    )
    public = os.environ.get("PUBLIC_HTTP_PORT", "").strip()
    site_port = port_text(frappe.conf.get("socketio_port"))
    if not public:
        check(CHECK_RT_SITE_UNKNOWN, True, f"socketio_port={site_port}")
    elif public.isdigit() and int(public) in DEFAULT_HTTP_PORTS:
        check(CHECK_RT_SITE_DEFAULT, True, f"socketio_port={site_port} published={public}")
    else:
        check(CHECK_RT_SITE, site_port == public, f"socketio_port={site_port} published={port_text(public)}")


# ---- verify-fixtures: C' assertions ------------------------------------------------------------------------------------
def active_hd_agents(user):
    """Enabled HD Agent records for the user. Supervisors must have none: fixtures.py never makes one."""
    return frappe.db.count("HD Agent", {"user": user, "is_active": 1})


def fx_supervisors():
    # SUP-B: own team (Demo Support A), AI Team Supervisor only, no active HD Agent.
    sup_roles = user_roles(SUP_B)
    check("supervisor SUP-B: AI Team Supervisor role only", sup_roles == [SUP_ROLE], ",".join(sup_roles))
    check("supervisor SUP-B: no Agent role", "Agent" not in sup_roles)
    check("supervisor SUP-B: no level-9 read role", not set(sup_roles) & level9_read_roles())
    check("supervisor SUP-B: no active HD Agent record", active_hd_agents(SUP_B) == 0)
    memberships = team_memberships(SUP_B)
    check(
        "supervisor SUP-B: member of exactly one team (Demo Support A)",
        memberships == [team_name(TEAM_A)],
        f"memberships={len(memberships)}",
    )
    shares = frappe.db.count("DocShare", {"user": SUP_B, "share_doctype": "HD Ticket"})
    check("supervisor SUP-B: no HD Ticket shares", shares == 0, f"shares={shares}")

    # SUP-OUT: out-of-team supervisor, AI Team Supervisor only, Demo Support B only, no active HD Agent.
    check("supervisor SUP-OUT: AI Team Supervisor role only", user_roles(SUP_OUT) == [SUP_ROLE])
    check("supervisor SUP-OUT: no active HD Agent record", active_hd_agents(SUP_OUT) == 0)
    check(
        "supervisor SUP-OUT: member of Demo Support B only",
        team_memberships(SUP_OUT) == [team_name(TEAM_B)],
        f"memberships={len(team_memberships(SUP_OUT))}",
    )

    # SUP-A: no active HD Agent always; role and membership only when the owner's identity exists.
    check("supervisor SUP-A: no active HD Agent record", active_hd_agents(SUP_A) == 0)
    if frappe.db.exists("User", SUP_A):
        non_automatic = {role for role in user_roles(SUP_A) if role not in AUTOMATIC_ROLES}
        check(
            "supervisor SUP-A: non-automatic roles exactly AI Team Supervisor",
            non_automatic == {SUP_ROLE},
            ",".join(sorted(non_automatic)),
        )
        check(
            "supervisor SUP-A: member of Demo Support A only",
            team_memberships(SUP_A) == [team_name(TEAM_A)],
            f"memberships={len(team_memberships(SUP_A))}",
        )
    else:
        check("supervisor SUP-A: absent on this site (no role or membership check; SUP-A not ready)", True)


def fx_teams_and_tickets():
    team_b = team_name(TEAM_B)
    check("second team Demo Support B exists", bool(team_b))
    ticket = ticket_name(OUT_OF_TEAM)
    check(
        "out-of-team ticket exists on Demo Support B",
        bool(ticket) and frappe.db.get_value("HD Ticket", ticket, "agent_group") == team_b,
    )
    check("supervisor is outside Demo Support B", team_b not in team_memberships(SUP_B))


def fx_mis_and_approvers():
    check("MIS manager: AI Operations Manager role only", user_roles(MIS) == ["AI Operations Manager"])
    check("MIS manager: AI Operations Manager has no HD Ticket grant", ticket_grants("AI Operations Manager") == 0)
    check("approver: Agent Manager role only", user_roles(APPROVER) == ["Agent Manager"])
    check("approver: native write on target ticket 1", can_write(APPROVER, TARGET_TICKETS[0]) is True)
    check("approver: native write on target ticket 2", can_write(APPROVER, TARGET_TICKETS[1]) is True)
    check("approver: no API key (Desk login only)", not frappe.db.get_value("User", APPROVER, "api_key"))
    check("non-write manager: Agent Manager role only", user_roles(NONWRITE) == ["Agent Manager"])
    check(
        "non-write manager: User Permission HD Team = Demo Support B",
        bool(frappe.db.exists("User Permission", {"user": NONWRITE, "allow": "HD Team", "for_value": team_name(TEAM_B)})),
    )
    check("non-write manager: no write on target ticket 1 (Team A)", can_write(NONWRITE, TARGET_TICKETS[0]) is False)


def fx_staff_and_customers():
    for email in STAFF:
        check(f"staff {email}: Agent role only", user_roles(email) == ["Agent"])
        check(f"staff {email}: HD Agent record", bool(frappe.db.exists("HD Agent", {"user": email})))
    customers = frappe.db.count("Customer", {"name": ["like", FX_CUSTOMER_PREFIX + "%"]})
    check("synthetic customers: at least 3", customers >= 3, f"count={customers}")
    today = datetime.now(ZoneInfo(EXPECT_TZ)).date()
    days = [today + timedelta(days=i) for i in range(1, 15) if (today + timedelta(days=i)).weekday() < 5]
    missing_days = []
    for day in days:
        count = frappe.db.count(
            "Appointment",
            {
                "customer_name": ["like", FX_APPT_PREFIX + "%"],
                "scheduled_time": ["between", [f"{day.isoformat()} 00:00:00", f"{day.isoformat()} 23:59:59"]],
            },
        )
        if not count:
            missing_days.append(day.isoformat())
    check(
        "synthetic appointments on every Jamaica weekday in the next 14 days",
        not missing_days,
        f"weekdays={len(days)} missing={len(missing_days)}",
    )


def emit(payload):
    print("@@JSON@@" + json.dumps(payload, sort_keys=True))


def main():
    frappe.init(site=SITE)
    frappe.connect()
    state = capture_state()
    if MODE == "capture":
        emit({"mode": "capture", "state": state})
        return
    if MODE not in ("verify", "verify-fixtures"):
        raise SystemExit(f"unknown MODE {MODE!r}")
    guarded("structure checks", structure_checks, state)
    guarded("runtime checks", runtime_checks, state)
    guarded("booking checks", booking_checks)
    guarded("realtime checks", realtime_checks)
    if MODE == "verify-fixtures":
        guarded("supervisor checks", fx_supervisors)
        guarded("team and ticket checks", fx_teams_and_tickets)
        guarded("MIS and approver checks", fx_mis_and_approvers)
        guarded("staff and customer and appointment checks", fx_staff_and_customers)
    ok = all(c["ok"] for c in CHECKS)
    emit({"mode": MODE, "ok": ok, "checks": CHECKS, "state": state})
    if not ok:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
