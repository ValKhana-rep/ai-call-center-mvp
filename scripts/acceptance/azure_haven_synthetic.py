"""S3-12: Azure Haven synthetic demo data loader and P-07 baseline check.

Loads the synthetic Azure Haven demo set onto native doctypes of ONE explicitly named site:

  * 25 guests: Customer + Contact. The HD Customer comes from the native Helpdesk sync.
  * 12 CRM Leads: historic, staff-entered seed rows. The AI never creates Leads (owner ruling).
  * 30 HD Tickets: all routed to Front Desk. Opened, response and resolution times follow
    the window.
  * 20 spa Appointments on the S3-1 treatment codes (ai_service_code), each with its Event.

Rules:
  * Dry-run is the default. Records are written only with --apply, and only when --confirm-site
    repeats --site.
  * The target site must be named explicitly and carry the site-config flag
    ``azure_haven_synthetic_site`` (set by the operator on that one site). No site name is assumed.
  * Every date is computed from --window-start (a Jamaica-local date). No calendar date is fixed.
  * Every record carries the tag ``azure-haven-synthetic`` and a per-record tag
    ``azure-haven-synthetic:<ref>``. The ref tag is the idempotency key, so a re-run creates nothing
    that already exists.
  * Preflight is fail-closed and writes nothing when a tagged record has no ref tag (a legacy load),
    when an existing tagged record was loaded for another window start, or when an existing tagged
    appointment is not in the future. There is no in-place refresh: restore the pre-load backup
    (see scripts/acceptance/README.md), then load.
  * Writes are committed only when the whole load succeeds. A step failure rolls everything back.
  * An untagged record that clashes with a fixture name is never adopted. The step fails and is
    reported.
  * Appointments are inserted inside the native booking write guard (ai_call_center.booking_guard
    ai_booking_write), because the AI fields are refused on every other write.
  * Never deletes. Never touches AI doctypes, roles, users, API keys, settings or delivery config.
  * Failures are reported as the step label and the exception TYPE NAME only, never the message.
  * Output holds counts, refs and check names only: no guest names, e-mails or phone numbers.
  * Prices are US$ and mirror the website catalogue (content/site-data.mjs, currency USD).

Tests use InMemoryBackend (no Frappe). FrappeBackend imports frappe lazily and runs only inside a
bench context. It has not been verified against a live insert; the first Preview run verifies it.
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import importlib
import json
import re
import sys
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any, Protocol

HERE = Path(__file__).resolve().parent
FIXTURES_PATH = HERE / "azure_haven_synthetic_fixtures.json"

TAG = "azure-haven-synthetic"
# A lower-case site name (Frappe site directory). The site is accepted only with MARKER_KEY set.
SITE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*(\.[a-z0-9-]+)+$")
MARKER_KEY = "azure_haven_synthetic_site"
# Mirrors AI_APPOINTMENT_FIELDS in apps/ai_call_center/ai_call_center/booking_setup.py (tested).
AI_APPOINTMENT_FIELDS = (
    "ai_service_code",
    "ai_resource",
    "ai_operation",
    "ai_last_operation",
    "ai_cancelled_at",
    "ai_cancel_reason",
)
EMAIL_RE = re.compile(r"^[a-z0-9._+-]+@example\.test$")
PHONE_RE = re.compile(r"^\+1-876-555-01\d\d$")
# Jamaica keeps UTC-5 all year (no DST), so a fixed offset avoids the OS timezone database.
JAMAICA = dt.timezone(dt.timedelta(hours=-5), "JM")

TERRITORY = "Jamaica"
CUSTOMER_GROUP = {"Individual": "Individual", "Company": "Commercial"}
TEAM = "Front Desk"  # C1 ruling: every AI-routed ticket goes to Front Desk
LEAD_STATUSES = ("New", "Contacted", "Qualified", "Nurture")
TICKET_STATUSES = ("Open", "Paused", "Resolved", "Closed")
TICKET_TYPES = ("Question", "Incident", "Unspecified")
PRIORITIES = ("Low", "Medium", "High", "Urgent")

# Spa: one global 90-minute grid (owner decision D-04), open 08:00-20:00, six treatment rooms.
GRID = ("08:00", "09:30", "11:00", "12:30", "14:00", "15:30", "17:00", "18:30")
SPA_OPEN = dt.time(8, 0)
SPA_CLOSE = dt.time(20, 0)
SLOT_MINUTES = 90
APPOINTMENT_DAYS = 13  # day offsets 1..13 from the window start, inside the 14-day advance window

# S3-1 treatment codes (service_catalogue.SPA_SERVICES, PR #108). Names and minutes match it.
# The US$ prices and units mirror content/site-data.mjs (treatments).
TREATMENTS: dict[str, dict[str, Any]] = {
    "sunrise-sound-bath": {
        "name": "Sunrise Sound Bath",
        "minutes": 45,
        "price_usd": 90,
        "unit": "per guest",
    },
    "blue-mountain-coffee-scrub": {
        "name": "Blue Mountain Coffee Scrub",
        "minutes": 60,
        "price_usd": 120,
        "unit": None,
    },
    "sea-moss-body-wrap": {
        "name": "Sea Moss Body Wrap",
        "minutes": 60,
        "price_usd": 140,
        "unit": None,
    },
    "bamboo-deep-tissue": {
        "name": "Bamboo Deep Tissue",
        "minutes": 75,
        "price_usd": 160,
        "unit": None,
    },
    "salt-and-cedar-ritual": {
        "name": "Salt & Cedar Ritual",
        "minutes": 90,
        "price_usd": 185,
        "unit": None,
    },
    "twilight-couples-massage": {
        "name": "Twilight Couples\u2019 Massage",
        "minutes": 90,
        "price_usd": 340,
        "unit": None,
    },
}

# Expected counts for the P-07 baseline (tagged records; HD Customer is tagged by this loader too).
EXPECTED = {
    "Customer": 25,
    "Contact": 25,
    "HD Customer": 25,
    "CRM Lead": 12,
    "HD Ticket": 30,
    "Appointment": 20,
}
# Native reference records the loader relies on. Missing ones are reported before any write.
REFERENCE_RECORDS = (
    ("Customer Group", "Individual"),
    ("Customer Group", "Commercial"),
    ("Territory", TERRITORY),
    ("CRM Lead Status", "New"),
    ("CRM Lead Status", "Contacted"),
    ("CRM Lead Status", "Qualified"),
    ("CRM Lead Status", "Nurture"),
    ("HD Team", TEAM),
    *(("HD Ticket Priority", p) for p in PRIORITIES),
    *(("HD Ticket Type", t) for t in TICKET_TYPES),
    *(("HD Ticket Status", s) for s in TICKET_STATUSES),
)
REFERENCE_SET = frozenset(REFERENCE_RECORDS)


class LoadError(Exception):
    """A step-level refusal. Its message is never printed; only the type name is reported."""


class DuplicateNameError(Exception):
    """Stands in for Frappe's duplicate-name error."""


class ProtectedFieldError(Exception):
    """Stands in for the booking guard refusal of an AI field written outside ai_booking_write()."""


class Backend(Protocol):
    """The narrow surface the loader needs. FrappeBackend and InMemoryBackend implement it."""

    def site_marker(self) -> bool: ...
    def booking_write(self) -> AbstractContextManager[None]: ...
    def exists(self, doctype: str, name: str) -> bool: ...
    def get_value(self, doctype: str, name: str, field: str) -> Any: ...
    def find_ref(self, doctype: str, ref: str) -> str | None: ...
    def insert(self, doctype: str, values: dict[str, Any], ref: str) -> str: ...
    def save_doc(self, doctype: str, name: str, values: dict[str, Any]) -> None: ...
    def update(self, doctype: str, name: str, values: dict[str, Any]) -> None: ...
    def hd_customer_for(self, customer_name: str) -> str | None: ...
    def tag(self, doctype: str, name: str, ref: str) -> None: ...
    def count_tagged(self, doctype: str) -> int: ...
    def tagged_values(self, doctype: str) -> list[dict[str, Any]]: ...
    def tagged_rows(self, doctype: str) -> list[tuple[str | None, dict[str, Any]]]: ...
    def savepoint(self) -> None: ...
    def rollback_to_savepoint(self) -> None: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...


def ref_tag(ref: str) -> str:
    return f"{TAG}:{ref}"


def split_name(full: str) -> tuple[str, str]:
    parts = full.split()
    return (parts[0], " ".join(parts[1:])) if len(parts) > 1 else (full, "")


# -------------------------------------------------------------------------------------- schedule
def appointment_offset_and_start(index: int) -> tuple[int, str]:
    """Deterministic (day offset, grid start) for appointment ``index``; unique for 0..19."""
    offset = 1 + index % APPOINTMENT_DAYS
    start = GRID[(index // APPOINTMENT_DAYS + index) % len(GRID)]
    return offset, start


def appointment_start(index: int, window_start: dt.date) -> dt.datetime:
    offset, start = appointment_offset_and_start(index)
    hour, minute = (int(p) for p in start.split(":"))
    return dt.datetime.combine(window_start + dt.timedelta(days=offset), dt.time(hour, minute))


def ticket_opened(index: int, window_start: dt.date) -> dt.datetime:
    """Tickets opened 1..10 days before the window start, so SLA states follow the window."""
    day = window_start - dt.timedelta(days=1 + index % 10)
    return dt.datetime.combine(day, dt.time(9 + index % 6, 0))


def jamaica_now() -> dt.datetime:
    return dt.datetime.now(JAMAICA).replace(tzinfo=None)


# ---------------------------------------------------------------------------------- validation
def check_site(site: str, confirm_site: str, apply: bool) -> str | None:
    """Return a refusal message, or None when the site may be used."""
    if not site:
        return "no site named: pass --site explicitly"
    if not SITE_NAME_RE.match(site):
        return "site name is not a lower-case site name"
    if apply and confirm_site != site:
        return "apply needs --confirm-site with the same site name"
    return None


def validate_fixtures(fx: dict[str, Any]) -> list[str]:
    """Pure checks on the committed fixture file. An empty list means valid."""
    problems: list[str] = []
    guests = fx.get("guests", [])
    leads = fx.get("leads", [])
    tickets = fx.get("tickets", [])
    appts = fx.get("appointments", [])
    for label, rows, key in (
        ("guests", guests, "Customer"),
        ("leads", leads, "CRM Lead"),
        ("tickets", tickets, "HD Ticket"),
        ("appointments", appts, "Appointment"),
    ):
        if len(rows) != EXPECTED[key]:
            problems.append(f"{label}: {len(rows)} rows, expected {EXPECTED[key]}")
    for label, rows in (
        ("guest", guests),
        ("lead", leads),
        ("ticket", tickets),
        ("appointment", appts),
    ):
        refs = [r["ref"] for r in rows]
        if len(set(refs)) != len(refs):
            problems.append(f"duplicate {label} ref")

    guest_refs = {g["ref"] for g in guests}
    for g in guests:
        if not EMAIL_RE.match(g["email"]):
            problems.append(f"{g['ref']}: e-mail is not an example.test address")
        if not PHONE_RE.match(g["phone"]):
            problems.append(f"{g['ref']}: phone is outside the fictional 555-01xx range")
        if g["customer_type"] not in CUSTOMER_GROUP:
            problems.append(f"{g['ref']}: unknown customer type")
        if g["customer_type"] == "Company" and not g.get("contact_name"):
            problems.append(f"{g['ref']}: company without a contact name")
    if len({g["customer_name"] for g in guests}) != len(guests):
        problems.append("duplicate customer name")
    if len({g["email"] for g in guests}) != len(guests):
        problems.append("duplicate guest e-mail")

    for lead in leads:
        if lead["guest_ref"] not in guest_refs:
            problems.append(f"{lead['ref']}: unknown guest")
        if lead["status"] not in LEAD_STATUSES:
            problems.append(f"{lead['ref']}: unknown lead status")

    if len({t["subject"] for t in tickets}) != len(tickets):
        problems.append("duplicate ticket subject")
    for t in tickets:
        if t["status"] not in TICKET_STATUSES:
            problems.append(f"{t['ref']}: unknown ticket status")
        if t["priority"] not in PRIORITIES:
            problems.append(f"{t['ref']}: unknown priority")
        if t["ticket_type"] not in TICKET_TYPES:
            problems.append(f"{t['ref']}: unknown ticket type")
        if t["guest_ref"] is not None and t["guest_ref"] not in guest_refs:
            problems.append(f"{t['ref']}: unknown guest")

    slots: set[tuple[int, str]] = set()
    for index, a in enumerate(appts):
        if a["guest_ref"] not in guest_refs:
            problems.append(f"{a['ref']}: unknown guest")
        treatment = TREATMENTS.get(a["treatment_code"])
        if treatment is None:
            problems.append(f"{a['ref']}: unknown treatment code")
            continue
        slot = appointment_offset_and_start(index)
        if slot in slots:
            problems.append(f"{a['ref']}: slot collides with an earlier appointment")
        slots.add(slot)
        hour, minute = (int(p) for p in slot[1].split(":"))
        start = dt.datetime.combine(dt.date(2000, 1, 1), dt.time(hour, minute))
        end = start + dt.timedelta(minutes=treatment["minutes"])
        if start.time() < SPA_OPEN or end.time() > SPA_CLOSE or treatment["minutes"] > SLOT_MINUTES:
            problems.append(f"{a['ref']}: treatment does not fit the spa day")
    return problems


def window_problems(window_start: dt.date, now: dt.datetime, appointment_count: int) -> list[str]:
    problems: list[str] = []
    if window_start < now.date():
        problems.append("window start is before today (Jamaica)")
    future = [appointment_start(i, window_start) for i in range(appointment_count)]
    if future and min(future) <= now:
        problems.append("an appointment would start in the past for this window start")
    return problems


def missing_reference_records(backend: Backend) -> list[str]:
    return [
        f"{doctype} {name}"
        for doctype, name in REFERENCE_RECORDS
        if not backend.exists(doctype, name)
    ]


def load_fixtures(path: Path = FIXTURES_PATH) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


# ---------------------------------------------------------------------------------------- loader
class Loader:
    """Idempotent loader. In dry-run mode it only reads, and its counts are would-create counts."""

    def __init__(self, backend: Backend, *, apply: bool, window_start: dt.date) -> None:
        self.be = backend
        self.apply = apply
        self.window_start = window_start
        self.counts: dict[str, dict[str, int]] = defaultdict(
            lambda: {"create": 0, "exists": 0, "failed": 0}
        )
        self.failures: list[str] = []
        self.guest_by_ref: dict[str, dict[str, Any]] = {}

    def _tally(self, doctype: str, outcome: str) -> None:
        """outcome: create (dry-run: would create; apply: created), exists, or failed."""
        self.counts[doctype][outcome] += 1

    def _write(self, doctype: str, ref: str, action: Callable[[], Any]) -> str:
        """One write in a savepoint. A failure rolls back this step only and is recorded by type."""
        self.be.savepoint()
        try:
            action()
        except Exception as exc:
            self.be.rollback_to_savepoint()
            self.failures.append(f"{doctype} {ref}: {type(exc).__name__}")
            return "failed"
        return "create"

    def _outcome(self, exists: bool, doctype: str, ref: str, action: Callable[[], Any]) -> str:
        if exists:
            return "exists"
        if not self.apply:
            return "create"
        return self._write(doctype, ref, action)

    # --- guests: Customer + Contact, then the native HD Customer sync
    def _guest(self, g: dict[str, Any]) -> None:
        ref = g["ref"]
        self.guest_by_ref[ref] = g
        exists = self.be.find_ref("Customer", ref) is not None
        outcome = self._outcome(exists, "Customer", ref, lambda: self._insert_guest(g))
        for doctype in ("Customer", "Contact", "HD Customer"):
            self._tally(doctype, outcome)

    def _insert_guest(self, g: dict[str, Any]) -> None:
        be = self.be
        name = be.insert(
            "Customer",
            {
                "customer_name": g["customer_name"],
                "customer_type": g["customer_type"],
                "customer_group": CUSTOMER_GROUP[g["customer_type"]],
                "territory": TERRITORY,
            },
            g["ref"],
        )
        contact_name = self._contact_name(g)
        first, last = split_name(contact_name)
        contact = be.insert(
            "Contact",
            {
                "first_name": first,
                "last_name": last,
                "email_ids": [{"email_id": g["email"], "is_primary": 1}],
                "phone_nos": [
                    {"phone": g["phone"], "is_primary_phone": 1, "is_primary_mobile_no": 1}
                ],
                "links": [{"link_doctype": "Customer", "link_name": name}],
            },
            g["ref"],
        )
        # Saving the Customer fires the native Helpdesk HD Customer sync (no row inserted here).
        be.save_doc("Customer", name, {"customer_primary_contact": contact})
        hd = be.hd_customer_for(name)
        if hd is None:
            raise LoadError("HD Customer was not created by the native sync")
        be.tag("HD Customer", hd, g["ref"])

    @staticmethod
    def _contact_name(g: dict[str, Any]) -> str:
        return str(g["contact_name"] if g["customer_type"] == "Company" else g["customer_name"])

    # --- historic CRM Leads (staff-entered seed rows; ai_created is never set)
    def _lead(self, lead: dict[str, Any]) -> None:
        ref = lead["ref"]
        guest = self.guest_by_ref[lead["guest_ref"]]
        first, last = split_name(self._contact_name(guest))
        values = {
            "first_name": first,
            "last_name": last,
            "email": guest["email"],
            "mobile_no": guest["phone"],
            "organization": lead["organization"],
            "status": lead["status"],
        }
        exists = self.be.find_ref("CRM Lead", ref) is not None
        outcome = self._outcome(
            exists, "CRM Lead", ref, lambda: self.be.insert("CRM Lead", values, ref)
        )
        self._tally("CRM Lead", outcome)

    # --- Helpdesk tickets: opened, status and SLA dates re-anchored to the window start
    def _ticket(self, index: int, t: dict[str, Any]) -> None:
        ref = t["ref"]
        exists = self.be.find_ref("HD Ticket", ref) is not None
        outcome = self._outcome(exists, "HD Ticket", ref, lambda: self._insert_ticket(index, t))
        self._tally("HD Ticket", outcome)

    def _insert_ticket(self, index: int, t: dict[str, Any]) -> None:
        be = self.be
        guest = self.guest_by_ref.get(t["guest_ref"]) if t["guest_ref"] else None
        hd = be.find_ref("HD Customer", t["guest_ref"]) if guest else None
        opened = ticket_opened(index, self.window_start)
        name = be.insert(
            "HD Ticket",
            {
                "subject": t["subject"],
                "description": f"Synthetic history row ({TAG}), not an AI-created ticket.",
                "raised_by": guest["email"] if guest else "",
                "customer": hd,
                "priority": t["priority"],
                "ticket_type": t["ticket_type"],
                "agent_group": TEAM,
                "opening_date": opened.date(),
                "opening_time": opened.time().strftime("%H:%M:%S"),
            },
            t["ref"],
        )
        # Helpdesk forces a new ticket to Open, so status and SLA dates are written afterwards.
        # The write is a plain field update with no save hooks, so no assignment rule fires.
        status = t["status"]
        values: dict[str, Any] = {
            "status": status,
            "status_category": be.get_value("HD Ticket Status", status, "category"),
            "creation": opened,
            "response_by": opened + dt.timedelta(hours=24),
            "resolution_by": opened + dt.timedelta(hours=72),
        }
        if status != "Open":
            values["first_responded_on"] = opened + dt.timedelta(hours=1)
        if status in ("Resolved", "Closed"):
            values["resolution_date"] = opened + dt.timedelta(hours=6)
        be.update("HD Ticket", name, values)

    # --- spa Appointments on the S3-1 treatment codes, each with its Event
    def _appointment(self, index: int, a: dict[str, Any]) -> None:
        ref = a["ref"]
        exists = self.be.find_ref("Appointment", ref) is not None
        outcome = self._outcome(
            exists, "Appointment", ref, lambda: self._insert_appointment(index, a)
        )
        self._tally("Appointment", outcome)

    def _insert_appointment(self, index: int, a: dict[str, Any]) -> None:
        be = self.be
        guest = self.guest_by_ref[a["guest_ref"]]
        party = be.find_ref("Customer", a["guest_ref"])
        if party is None:
            raise LoadError("guest was not loaded, so the appointment has no customer")
        treatment = TREATMENTS[a["treatment_code"]]
        start = appointment_start(index, self.window_start)
        end = start + dt.timedelta(minutes=treatment["minutes"])
        unit = f" {treatment['unit']}" if treatment["unit"] else ""
        details = (
            f"{treatment['name']} ({treatment['minutes']} min), "
            f"US${treatment['price_usd']}{unit}. Synthetic demo booking."
        )
        # The AI fields (ai_service_code) are refused on every write outside the native booking
        # guard, Administrator included (booking_guard.appointment_validate).
        with be.booking_write():
            name = be.insert(
                "Appointment",
                {
                    "scheduled_time": start,
                    "status": "Open",
                    "customer_name": guest["customer_name"],
                    "customer_email": guest["email"],
                    "customer_phone_number": guest["phone"],
                    "customer_details": details,
                    "appointment_with": "Customer",
                    "party": party,
                    "ai_service_code": a["treatment_code"],
                },
                a["ref"],
            )
        event = be.get_value("Appointment", name, "calendar_event")
        if event:
            be.update(
                "Event",
                event,
                {
                    "ends_on": end,
                    "subject": f"Spa: {treatment['name']} (synthetic)",
                    "description": details,
                },
            )
            be.tag("Event", event, a["ref"])

    def run(self, fx: dict[str, Any]) -> None:
        for g in fx["guests"]:
            self._guest(g)
        for lead in fx["leads"]:
            self._lead(lead)
        for index, t in enumerate(fx["tickets"]):
            self._ticket(index, t)
        for index, a in enumerate(fx["appointments"]):
            self._appointment(index, a)


def preflight(
    backend: Backend, fx: dict[str, Any], *, window_start: dt.date, now: dt.datetime
) -> list[str]:
    """Fail-closed checks on records an earlier load already tagged. Reads only; an empty list means
    no existing tagged record blocks this load. Messages carry counts and labels, never values."""
    problems: list[str] = []
    for doctype in (*EXPECTED, "Event"):
        legacy = sum(1 for ref, _ in backend.tagged_rows(doctype) if ref is None)
        if legacy:
            problems.append(f"{legacy} {doctype} record(s) tagged {TAG} without a ref tag")
    start_by_ref = {
        a["ref"]: appointment_start(i, window_start) for i, a in enumerate(fx["appointments"])
    }
    opened_by_ref = {t["ref"]: ticket_opened(i, window_start) for i, t in enumerate(fx["tickets"])}
    appts = [(r, v) for r, v in backend.tagged_rows("Appointment") if r in start_by_ref]
    if any(v.get("scheduled_time") != start_by_ref[r] for r, v in appts):
        problems.append("existing synthetic appointments were loaded for another window start")
    for _, v in appts:
        when = v.get("scheduled_time")
        if when is None or when <= now:
            problems.append("existing synthetic appointments are not in the future")
            break
    tickets = [(r, v) for r, v in backend.tagged_rows("HD Ticket") if r in opened_by_ref]
    if any(v.get("creation") != opened_by_ref[r] for r, v in tickets):
        problems.append("existing synthetic tickets were loaded for another window start")
    return problems


def run_load(
    backend: Backend,
    fx: dict[str, Any],
    *,
    window_start: dt.date,
    now: dt.datetime,
    apply: bool,
) -> dict[str, Any]:
    problems = validate_fixtures(fx) + window_problems(window_start, now, len(fx["appointments"]))
    missing = missing_reference_records(backend)
    problems += [f"missing reference record: {label}" for label in missing]
    problems += preflight(backend, fx, window_start=window_start, now=now)
    report: dict[str, Any] = {
        "mode": "apply" if apply else "dry-run",
        "window_start": window_start.isoformat(),
        "problems": problems,
    }
    if problems:
        report.update({"ok": False, "counts": {}, "failures": []})
        return report
    loader = Loader(backend, apply=apply, window_start=window_start)
    loader.run(fx)
    report["counts"] = {k: dict(v) for k, v in sorted(loader.counts.items())}
    report["failures"] = loader.failures
    report["ok"] = not loader.failures
    return report


def baseline_check(backend: Backend, *, now: dt.datetime) -> dict[str, Any]:
    """P-07: tagged counts, future appointments and USD-only labels. Names and counts only."""
    checks: list[dict[str, Any]] = []
    for doctype, want in EXPECTED.items():
        got = backend.count_tagged(doctype)
        checks.append(
            {"check": f"count {doctype}", "expected": want, "actual": got, "ok": got == want}
        )
    appts = backend.tagged_values("Appointment")
    future = sum(1 for a in appts if a["scheduled_time"] > now)
    all_future = future == len(appts) == EXPECTED["Appointment"]
    checks.append(
        {
            "check": "appointments in the future",
            "expected": EXPECTED["Appointment"],
            "actual": future,
            "ok": all_future,
        }
    )
    jmd = 0
    for doctype in EXPECTED:
        for values in backend.tagged_values(doctype):
            jmd += sum(1 for v in values.values() if isinstance(v, str) and "JMD" in v)
    checks.append(
        {"check": "no JMD labels on tagged records", "expected": 0, "actual": jmd, "ok": jmd == 0}
    )
    usd = sum(1 for a in appts if "US$" in str(a.get("customer_details", "")))
    checks.append(
        {
            "check": "appointments labelled US$",
            "expected": len(appts),
            "actual": usd,
            "ok": usd == len(appts),
        }
    )
    return {"ok": all(c["ok"] for c in checks), "checks": checks}


# ------------------------------------------------------------------------------------- backends
class InMemoryBackend:
    """Test double with the same semantics: tags, savepoints, native-style HD Customer sync, and
    Helpdesk status forcing on insert."""

    def __init__(
        self,
        *,
        hd_sync: bool = True,
        fail_refs: frozenset[tuple[str, str]] = frozenset(),
        missing_reference: frozenset[tuple[str, str]] = frozenset(),
        marker: bool = True,
    ) -> None:
        self.records: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        self.tags: dict[tuple[str, str], set[str]] = defaultdict(set)
        self.hd_sync = hd_sync
        self.fail_refs = fail_refs
        self.missing_reference = missing_reference
        self.marker = marker
        self.writes = 0
        self.commits = 0
        self._seq = 0
        self._booking_depth = 0
        self._snapshots: list[tuple[Any, Any]] = []
        self.statuses = {s: {"category": s} for s in TICKET_STATUSES}

    def site_marker(self) -> bool:
        return self.marker

    @contextmanager
    def booking_write(self) -> Iterator[None]:
        """Models ai_booking_write(): the AI fields may be written inside this block only."""
        self._booking_depth += 1
        try:
            yield
        finally:
            self._booking_depth -= 1

    # reference data
    def exists(self, doctype: str, name: str) -> bool:
        if (doctype, name) in self.missing_reference:
            return False
        if doctype == "HD Ticket Status":
            return name in self.statuses
        return name in self.records[doctype] or (doctype, name) in REFERENCE_SET

    def get_value(self, doctype: str, name: str, field: str) -> Any:
        if doctype == "HD Ticket Status":
            return self.statuses.get(name, {}).get(field)
        return self.records[doctype].get(name, {}).get(field)

    # records and tags
    def find_ref(self, doctype: str, ref: str) -> str | None:
        for name in self.records[doctype]:
            if ref_tag(ref) in self.tags[(doctype, name)]:
                return name
        return None

    def insert(self, doctype: str, values: dict[str, Any], ref: str) -> str:
        if (doctype, ref) in self.fail_refs:
            raise RuntimeError("injected failure")
        # booking_guard.appointment_validate: an AI field outside ai_booking_write is refused.
        if (
            doctype == "Appointment"
            and not self._booking_depth
            and any(values.get(f) for f in AI_APPOINTMENT_FIELDS)
        ):
            raise ProtectedFieldError("protected_field_insert")
        self._seq += 1
        prefix = doctype.replace(" ", "")[:6].upper()
        if doctype == "Customer":
            name: str = values["customer_name"]
        else:
            name = f"{prefix}-{self._seq:04d}"
        if name in self.records[doctype]:
            raise DuplicateNameError(name)
        row = copy.deepcopy(values)
        if doctype == "HD Ticket":
            row["status"] = "Open"  # Helpdesk forces new tickets to Open
            row["status_category"] = "Open"
        if doctype == "Appointment":
            event = f"EVT-{self._seq:04d}"
            row["calendar_event"] = event
            self.records["Event"][event] = {"starts_on": row["scheduled_time"]}
        self.records[doctype][name] = row
        self.tags[(doctype, name)] |= {TAG, ref_tag(ref)}
        if doctype == "Customer" and self.hd_sync:
            self.records["HD Customer"][f"HDC-{name}"] = {"erpnext_customer": name}
        self.writes += 1
        return name

    def save_doc(self, doctype: str, name: str, values: dict[str, Any]) -> None:
        self.records[doctype][name].update(values)
        self.writes += 1

    def update(self, doctype: str, name: str, values: dict[str, Any]) -> None:
        self.records[doctype][name].update(values)
        self.writes += 1

    def hd_customer_for(self, customer_name: str) -> str | None:
        for name, row in self.records["HD Customer"].items():
            if row.get("erpnext_customer") == customer_name:
                return name
        return None

    def tag(self, doctype: str, name: str, ref: str) -> None:
        self.tags[(doctype, name)] |= {TAG, ref_tag(ref)}
        self.writes += 1

    def count_tagged(self, doctype: str) -> int:
        return sum(1 for name in self.records[doctype] if TAG in self.tags[(doctype, name)])

    def tagged_values(self, doctype: str) -> list[dict[str, Any]]:
        return [
            row for name, row in self.records[doctype].items() if TAG in self.tags[(doctype, name)]
        ]

    def tagged_rows(self, doctype: str) -> list[tuple[str | None, dict[str, Any]]]:
        rows: list[tuple[str | None, dict[str, Any]]] = []
        for name, row in self.records[doctype].items():
            tags = self.tags[(doctype, name)]
            if TAG not in tags:
                continue
            refs = [t[len(TAG) + 1 :] for t in tags if t.startswith(f"{TAG}:")]
            rows.append((refs[0] if refs else None, row))
        return rows

    # transaction control
    def savepoint(self) -> None:
        self._snapshots.append((copy.deepcopy(dict(self.records)), copy.deepcopy(dict(self.tags))))

    def rollback_to_savepoint(self) -> None:
        records, tags = self._snapshots.pop()
        self.records = defaultdict(dict, records)
        self.tags = defaultdict(set, tags)

    def commit(self) -> None:
        self.commits += 1
        self._snapshots.clear()

    def rollback(self) -> None:
        self._snapshots.clear()


class FrappeBackend:
    """Native Frappe/Helpdesk backend. Imports frappe lazily and runs only inside a bench context.

    Not verified against a live insert. The first Preview run verifies it; any failure is reported
    as a step label with the exception type name.
    """

    def __init__(self, site: str) -> None:
        # importlib, not an import statement: mypy strict has no frappe stubs in this env.
        self.frappe: Any = importlib.import_module("frappe")
        self.frappe.init(site=site)
        self.frappe.connect()
        self.frappe.set_user("Administrator")

    def site_marker(self) -> bool:
        # Set once by the operator on the one target site: bench --site <site> set-config <key> 1
        return bool(self.frappe.conf.get(MARKER_KEY))

    def booking_write(self) -> AbstractContextManager[None]:
        guard = importlib.import_module("ai_call_center.booking_guard")
        cm: AbstractContextManager[None] = guard.ai_booking_write()
        return cm

    def exists(self, doctype: str, name: str) -> bool:
        return bool(self.frappe.db.exists(doctype, name))

    def get_value(self, doctype: str, name: str, field: str) -> Any:
        return self.frappe.db.get_value(doctype, name, field)

    def find_ref(self, doctype: str, ref: str) -> str | None:
        rows: list[str] = self.frappe.get_all(
            "Tag Link",
            filters={"document_type": doctype, "tag": ref_tag(ref)},
            pluck="document_name",
            limit=1,
        )
        return rows[0] if rows else None

    def _tag(self, doctype: str, name: str, ref: str) -> None:
        add_tag = importlib.import_module("frappe.desk.doctype.tag.tag").add_tag

        add_tag(TAG, doctype, name)
        add_tag(ref_tag(ref), doctype, name)

    def insert(self, doctype: str, values: dict[str, Any], ref: str) -> str:
        child_keys = ("email_ids", "phone_nos", "links")
        scalars = {k: v for k, v in values.items() if k not in child_keys}
        doc = self.frappe.get_doc({"doctype": doctype, **scalars})
        for key in child_keys:
            for row in values.get(key, []):
                doc.append(key, row)
        doc.insert(ignore_permissions=True)
        name: str = doc.name
        self._tag(doctype, name, ref)
        return name

    def save_doc(self, doctype: str, name: str, values: dict[str, Any]) -> None:
        doc = self.frappe.get_doc(doctype, name)
        doc.update(values)
        doc.save(ignore_permissions=True)

    def update(self, doctype: str, name: str, values: dict[str, Any]) -> None:
        self.frappe.db.set_value(doctype, name, values, update_modified=False)

    def hd_customer_for(self, customer_name: str) -> str | None:
        found: str | None = self.frappe.db.get_value(
            "HD Customer", {"erpnext_customer": customer_name}, "name"
        )
        return found

    def tag(self, doctype: str, name: str, ref: str) -> None:
        self._tag(doctype, name, ref)

    def _tagged_names(self, doctype: str) -> list[str]:
        names: list[str] = self.frappe.get_all(
            "Tag Link",
            filters={"document_type": doctype, "tag": TAG},
            pluck="document_name",
        )
        return names

    def count_tagged(self, doctype: str) -> int:
        return len(self._tagged_names(doctype))

    def tagged_values(self, doctype: str) -> list[dict[str, Any]]:
        names = self._tagged_names(doctype)
        if not names:
            return []
        rows: list[dict[str, Any]] = self.frappe.get_all(
            doctype, filters={"name": ["in", names]}, fields=["*"]
        )
        return rows

    def tagged_rows(self, doctype: str) -> list[tuple[str | None, dict[str, Any]]]:
        names = self._tagged_names(doctype)
        if not names:
            return []
        refs: dict[str, str] = {}
        links: list[dict[str, Any]] = self.frappe.get_all(
            "Tag Link",
            filters={"document_type": doctype, "tag": ["like", f"{TAG}:%"]},
            fields=["document_name", "tag"],
        )
        for link in links:
            refs.setdefault(link["document_name"], link["tag"][len(TAG) + 1 :])
        values = self.tagged_values(doctype)
        return [(refs.get(row["name"]), row) for row in values]

    def savepoint(self) -> None:
        self.frappe.db.savepoint("azh_step")

    def rollback_to_savepoint(self) -> None:
        self.frappe.db.rollback(save_point="azh_step")

    def commit(self) -> None:
        self.frappe.db.commit()

    def rollback(self) -> None:
        self.frappe.db.rollback()


# ------------------------------------------------------------------------------------------- CLI
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Load the synthetic Azure Haven demo data (S3-12). Dry-run by default."
    )
    parser.add_argument("--site", required=True, help="the one site to use; named explicitly")
    parser.add_argument("--confirm-site", default="", help="repeat --site to allow --apply")
    parser.add_argument(
        "--window-start",
        required=True,
        help="Jamaica-local date the round window starts (YYYY-MM-DD)",
    )
    parser.add_argument("--apply", action="store_true", help="write records (default: dry-run)")
    parser.add_argument(
        "--check-baseline",
        action="store_true",
        help="run the P-07 baseline check instead of the load",
    )
    return parser.parse_args(argv)


def main(
    argv: list[str] | None = None,
    backend_factory: Callable[[str], Backend] | None = None,
    clock: Callable[[], dt.datetime] = jamaica_now,
) -> int:
    args = parse_args(argv)
    refusal = check_site(args.site, args.confirm_site, args.apply and not args.check_baseline)
    if refusal:
        print(json.dumps({"ok": False, "refused": refusal}, sort_keys=True))
        return 2
    try:
        window_start = dt.date.fromisoformat(args.window_start)
    except ValueError:
        refused = "window start is not a YYYY-MM-DD date"
        print(json.dumps({"ok": False, "refused": refused}, sort_keys=True))
        return 2
    now = clock()
    backend = (backend_factory or FrappeBackend)(args.site)
    if not backend.site_marker():
        backend.rollback()
        refused = f"site is not marked with {MARKER_KEY}; the operator sets it on the target site"
        print(json.dumps({"ok": False, "refused": refused}, sort_keys=True))
        return 2
    if args.check_baseline:
        report = baseline_check(backend, now=now)
        backend.rollback()
        print(json.dumps(report, sort_keys=True))
        return 0 if report["ok"] else 1
    report = run_load(
        backend,
        load_fixtures(),
        window_start=window_start,
        now=now,
        apply=args.apply,
    )
    if args.apply and report["ok"]:
        backend.commit()  # only a clean load (no problems, no step failures) is kept
    else:
        backend.rollback()
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
