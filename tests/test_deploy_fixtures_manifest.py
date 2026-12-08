"""A-10 acceptance fixtures: due dates, free slots, manifest, identities, SUP-A, Nod map, reruns.

Covers deploy/refresh/fixtures.py. That file runs inside the Hub's backend container, where frappe
is importable. Here it is loaded with a stub `frappe` module. The stub is a small in-memory site, so
the membership-only SUP-A path, the HD Agent rule, the appointment reruns and the identity reads run
with no database, network or live site.

The stub models what matters for this file:
  * an HD Agent insert adds the `Agent` role (Helpdesk hd_agent.py set_user_roles), which is why no
    AI Team Supervisor may get one (SEC-02d would then clear its key);
  * an Appointment insert into an occupied slot is refused (capacity 1, seed 03), as ERPNext does.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
import types
import zoneinfo
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = REPO_ROOT / "deploy" / "refresh" / "fixtures.py"
SCRIPT = REPO_ROOT / "deploy" / "refresh.sh"
SCRIPT_TEXT = SCRIPT.read_text(encoding="utf-8")
NOW = datetime(2026, 12, 7, 10, 0, 0)  # a Monday
DAYS = [date(2026, 12, 14), date(2026, 12, 15)]  # a Monday and a Tuesday
SUP_ROLE = "AI Team Supervisor"


def _no_database(**_kwargs: object) -> None:
    raise AssertionError("frappe.init must not run on a refused site")


def _fixed_jamaica(name: str) -> timezone:
    # Jamaica keeps UTC-5 all year (no DST). A fixed offset keeps the tests off the OS tz database.
    assert name == "America/Jamaica"
    return timezone(timedelta(hours=-5), "JM")


def _load_fixtures(monkeypatch: pytest.MonkeyPatch) -> Any:
    fake = types.ModuleType("frappe")
    setattr(fake, "init", _no_database)  # noqa: B010 - stub module, attributes set dynamically
    setattr(fake, "conf", {})  # noqa: B010
    monkeypatch.setitem(sys.modules, "frappe", fake)
    monkeypatch.setattr(zoneinfo, "ZoneInfo", _fixed_jamaica)
    monkeypatch.delenv("SITE", raising=False)
    spec = importlib.util.spec_from_file_location("fixtures_under_test", FIXTURES)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def fx(monkeypatch: pytest.MonkeyPatch) -> Any:
    return _load_fixtures(monkeypatch)


class _Row:
    """Attribute-style row, as frappe returns them (row.user, row.parent, row.customer_name)."""

    def __init__(self, **fields: Any) -> None:
        self.__dict__.update(fields)


class _TeamDoc:
    def __init__(self, team: dict[str, Any]) -> None:
        self._team = team

    @property
    def users(self) -> list[_Row]:
        return [_Row(user=u) for u in self._team["users"]]

    def append(self, _field: str, row: dict[str, Any]) -> None:
        self._team["users"].append(row["user"])

    def save(self, **_kwargs: Any) -> None:
        return None


class _PendingDoc:
    """What frappe.get_doc({...}) returns before insert(). insert() writes to the fake site."""

    def __init__(self, site: FakeSite, data: dict[str, Any]) -> None:
        self._site = site
        self._data = data
        self.name = ""

    def insert(self, **_kwargs: Any) -> _PendingDoc:
        site, data = self._site, self._data
        kind = data["doctype"]
        if kind == "User":
            site.users[data["email"]] = {"enabled": 1, "roles": [r["role"] for r in data["roles"]]}
            self.name = data["email"]
        elif kind == "HD Agent":
            user = data["user"]
            site.hd_agent_inserts.append(user)
            if user in site.users and "Agent" not in site.users[user]["roles"]:
                site.users[user]["roles"].append("Agent")  # Helpdesk hd_agent.py set_user_roles
            site.hd_agents.append({"user": user, "is_active": data.get("is_active", 1)})
            self.name = user
        elif kind == "HD Team":
            self.name = f"HD-TEAM-{len(site.teams) + 1}"
            site.teams[self.name] = {
                "team_name": data["team_name"],
                "users": [r["user"] for r in data["users"]],
            }
        elif kind == "Appointment":
            taken = [
                a
                for a in site.appointments
                if a["scheduled_time"] == data["scheduled_time"] and a["status"] == "Open"
            ]
            if len(taken) >= site.appointment_capacity:
                raise RuntimeError("Appointment slot is full")  # ERPNext refuses the insert
            site.appointments.append({**data, "status": "Open"})
            self.name = f"APPT-{len(site.appointments)}"
        else:
            raise AssertionError(f"unexpected doctype {kind}")
        return self


class _FakeDB:
    def __init__(self, site: FakeSite) -> None:
        self._site = site

    def exists(self, doctype: str, filters: Any = None) -> bool:
        site = self._site
        if doctype == "User":
            return filters in site.users
        if doctype == "Role":
            return filters in site.known_roles
        if doctype == "HD Agent":
            return any(_match(a, filters) for a in site.hd_agents)
        return False

    def get_value(self, doctype: str, filters: Any, fieldname: str | None = None) -> Any:
        if doctype == "User":
            user = self._site.users.get(filters)
            return None if user is None or fieldname is None else user.get(fieldname)
        if doctype == "HD Team":
            for name, team in self._site.teams.items():
                if team["team_name"] == filters["team_name"]:
                    return name
        return None

    def get_single_value(self, doctype: str, fieldname: str) -> Any:
        return self._site.singles.get(doctype, {}).get(fieldname)

    def savepoint(self, _name: str) -> None:
        return None

    def rollback(self, save_point: str | None = None) -> None:
        return None

    def commit(self) -> None:
        return None

    def set_value(self, doctype: str, name: str, values: dict[str, Any], **_kwargs: Any) -> None:
        if doctype == "HD Ticket":
            self._site.ticket_dates[name] = dict(values)


def _match(record: dict[str, Any], filters: dict[str, Any]) -> bool:
    for field, condition in filters.items():
        value = record.get(field)
        if isinstance(condition, list):
            operator, argument = condition[0], condition[1]
            if operator == "between":
                ok = argument[0] <= str(value) <= argument[1]
            elif operator == "like":
                ok = str(value).startswith(str(argument).rstrip("%"))
            else:
                raise AssertionError(f"unsupported operator {operator}")
        else:
            ok = value == condition
        if not ok:
            return False
    return True


class FakeSite:
    """In-memory stand-in for frappe: the db, get_all and get_doc that fixtures.py uses."""

    def __init__(self) -> None:
        self.known_roles: set[str] = {"Agent", SUP_ROLE, "AI Operations Manager", "Agent Manager"}
        self.users: dict[str, dict[str, Any]] = {}
        self.hd_agents: list[dict[str, Any]] = []
        self.hd_agent_inserts: list[str] = []
        self.teams: dict[str, dict[str, Any]] = {}
        self.appointments: list[dict[str, Any]] = []
        self.appointment_capacity = 1  # seed 03: one booking per slot
        self.singles: dict[str, dict[str, Any]] = {}
        self.ticket_dates: dict[str, dict[str, Any]] = {}
        self.db = _FakeDB(self)

    def add_user(self, email: str, roles: list[str]) -> None:
        self.users[email] = {"enabled": 1, "roles": list(roles)}

    def add_team(self, name: str, title: str, users: list[str]) -> None:
        self.teams[name] = {"team_name": title, "users": list(users)}

    def get_all(
        self,
        doctype: str,
        filters: dict[str, Any] | None = None,
        pluck: str | None = None,
        fields: list[str] | None = None,
        **_kwargs: Any,
    ) -> list[Any]:
        filters = filters or {}
        if doctype == "Has Role":
            user = self.users.get(str(filters.get("parent")), {"roles": []})
            return list(user["roles"]) if pluck == "role" else []
        if doctype == "HD Team Member":
            if "parent" in filters:
                members = self.teams.get(filters["parent"], {"users": []})["users"]
                return list(members) if pluck == "user" else []
            return [
                name for name, team in self.teams.items() if filters.get("user") in team["users"]
            ]
        if doctype == "Appointment":
            rows = [a for a in self.appointments if _match(a, filters)]
            if pluck:
                return [row[pluck] for row in rows]
            if fields:
                return [_Row(**{f: row.get(f) for f in fields}) for row in rows]
            return rows
        return []

    def get_doc(self, arg: Any, name: str | None = None) -> Any:
        if isinstance(arg, dict):
            return _PendingDoc(self, arg)
        assert arg == "HD Team", arg
        assert name is not None
        return _TeamDoc(self.teams[name])


@pytest.fixture()
def site(fx: Any, monkeypatch: pytest.MonkeyPatch) -> FakeSite:
    fake_site = FakeSite()
    monkeypatch.setattr(fx, "frappe", fake_site)
    fx.REPORT.clear()
    fx.FAILURES.clear()
    fx.TEAM_NAMES.clear()
    fx.NOD_STATE["ready"] = False
    return fake_site


def _with_team_a(fake_site: FakeSite, fx: Any, members: list[str] | None = None) -> None:
    fake_site.add_team("HD-TEAM-A", fx.TEAM_A, members or [])
    fx.TEAM_NAMES[fx.TEAM_A] = "HD-TEAM-A"


def _state_of(fx: Any, subject: str) -> str:
    response_by, resolution_by = fx.due_dates(NOW, subject)
    return str(fx.due_state(NOW, response_by, resolution_by))


def _open_appointment(
    site: FakeSite,
    scheduled: str,
    customer: str = "Demo FX Patient 02",
    email: str = "demo-fx-patient-02@example.test",
) -> None:
    site.appointments.append(
        {
            "customer_name": customer,
            "customer_email": email,
            "customer_phone_number": "+1-876-555-0101",
            "scheduled_time": scheduled,
            "status": "Open",
        }
    )


def test_writer_refuses_without_the_demo_site_before_any_database_call(fx: Any) -> None:
    with pytest.raises(SystemExit, match="refusing: SITE must be"):
        fx.main()


def test_overdue_subset_is_exact_and_deterministic(fx: Any) -> None:
    states = {subject: _state_of(fx, subject) for subject, _t, _a, _k in fx.TICKETS}
    overdue = sorted(s for s, state in states.items() if state == "overdue")
    response_only = sorted(s for s, state in states.items() if state == "response_overdue")
    assert overdue == ["complaint-2", "in-team-1", "out-of-team-1"]
    assert response_only == ["report-1"]
    others = [state for s, state in states.items() if s not in overdue + response_only]
    assert others and set(others) == {"on_time"}


def test_each_team_has_overdue_and_on_time_tickets(fx: Any) -> None:
    for team in (fx.TEAM_A, fx.TEAM_B):
        members = [s for s, t, _a, _k in fx.TICKETS if t == team]
        states = {_state_of(fx, s) for s in members}
        assert "overdue" in states, team
        assert "on_time" in states, team


def test_due_state_boundaries(fx: Any) -> None:
    before = NOW.replace(hour=9)
    after = NOW.replace(hour=11)
    assert fx.due_state(NOW, None, None) == "no_due_date"
    assert fx.due_state(NOW, after, after) == "on_time"
    assert fx.due_state(NOW, before, after) == "response_overdue"
    assert fx.due_state(NOW, before, before) == "overdue"
    assert fx.due_state(NOW, after, before) == "overdue"


def test_due_dates_are_relative_to_run_time(fx: Any) -> None:
    later = NOW.replace(day=8)
    response_by, resolution_by = fx.due_dates(later, "in-team-1")
    assert response_by < later and resolution_by < later  # still overdue a day later
    assert fx.due_dates(NOW, "unlisted-subject")[1] > NOW  # default is on time


def test_free_slots_keep_a_free_slot_every_day_and_never_the_appointment_time(fx: Any) -> None:
    assert fx.APPT_TIME not in fx.FREE_SLOT_TIMES
    slots = fx.free_slots(DAYS, booked=set())
    for day in DAYS:
        starts = [s["start"] for s in slots if s["date"] == day.isoformat()]
        assert starts == ["14:00", "15:00", "16:00"]


def test_one_booked_candidate_leaves_the_others_free(fx: Any) -> None:
    booked = {"2026-12-14 14:00:00"}
    slots = fx.free_slots(DAYS, booked=booked)
    monday = [s["start"] for s in slots if s["date"] == "2026-12-14"]
    assert monday == ["15:00", "16:00"]


def test_all_candidates_booked_leaves_no_free_slot_for_that_day(fx: Any) -> None:
    booked = {f"2026-12-14 {t}" for t in fx.FREE_SLOT_TIMES}
    slots = fx.free_slots(DAYS, booked=booked)
    assert [s for s in slots if s["date"] == "2026-12-14"] == []
    assert len([s for s in slots if s["date"] == "2026-12-15"]) == len(fx.FREE_SLOT_TIMES)


def test_open_1345_appointment_overlaps_the_1400_slot_on_30_minute_slots(fx: Any) -> None:
    slots = fx.free_slots(DAYS, booked={"2026-12-14 13:45:00"}, duration=30)
    monday = [s["start"] for s in slots if s["date"] == "2026-12-14"]
    assert monday == ["15:00", "16:00"]  # 14:00 overlaps 13:45 (15 minutes apart, slot is 30)
    # 13:30 ends as 14:00 starts: no overlap, so 14:00 stays free.
    touching = fx.free_slots(DAYS, booked={"2026-12-14 13:30:00"}, duration=30)
    assert [s["start"] for s in touching if s["date"] == "2026-12-14"] == [
        "14:00",
        "15:00",
        "16:00",
    ]


def test_booking_duration_comes_from_settings_and_falls_back_to_30_minutes(
    fx: Any, site: FakeSite
) -> None:
    assert fx.booking_duration() == 30  # no settings row readable
    site.singles["Appointment Booking Settings"] = {"appointment_duration": 45}
    assert fx.booking_duration() == 45
    slots = fx.free_slots(DAYS, booked={"2026-12-14 13:30:00"}, duration=45)
    assert [s["start"] for s in slots if s["date"] == "2026-12-14"] == ["15:00", "16:00"]
    site.singles["Appointment Booking Settings"] = {"appointment_duration": "not a number"}
    assert fx.booking_duration() == 30


def test_nod_test_map_names_only_fixtures_that_exist_and_uses_sup_a(fx: Any) -> None:
    subjects = {subject for subject, _t, _a, _k in fx.TICKETS}
    seen = set()
    for entry in fx.NOD_TEST_MAP:
        seen.add(entry["nod_test"])
        assert entry["principal"] == fx.SUP_A == "nod-feasibility-sup@example.test", entry[
            "nod_test"
        ]
        for key in ("ticket", "own_team_ticket", "out_of_team_ticket"):
            if key in entry:
                assert entry[key] in subjects, (entry["nod_test"], entry[key])
    assert {"TKT-01", "FRP-01", "FRP-02", "PRM-01", "TKT-03", "TKT-05"} == seen


def test_sup_a_is_never_created_or_keyed_by_the_fixtures(fx: Any) -> None:
    assert fx.SUP_A not in [email for email, _f, _l, _r in fx.USERS]
    for members in fx.TEAMS.values():
        assert fx.SUP_A not in members
    assert "ai.supervisor@example.test" not in {p["principal"] for p in fx.NOD_TEST_MAP}


def test_sup_a_with_the_role_is_a_membership_only_change_and_gets_no_hd_agent(
    fx: Any, site: FakeSite
) -> None:
    site.add_user(fx.SUP_A, [SUP_ROLE])
    _with_team_a(site, fx)
    fx.ensure_sup_a(fx.SUP_A)
    assert site.users[fx.SUP_A]["roles"] == [SUP_ROLE]  # roles untouched
    assert site.hd_agents == [] and site.hd_agent_inserts == []  # never an HD Agent
    assert fx.SUP_A in site.teams["HD-TEAM-A"]["users"]
    assert fx.NOD_STATE["ready"] is True
    assert fx.FAILURES == []


def test_sup_a_ignores_automatic_roles_but_not_any_other_extra_role(
    fx: Any, site: FakeSite
) -> None:
    site.add_user(fx.SUP_A, [SUP_ROLE, "Desk User"])  # Frappe-added, not a fixture grant
    _with_team_a(site, fx)
    fx.ensure_sup_a(fx.SUP_A)
    assert fx.NOD_STATE["ready"] is True
    site.add_user(fx.SUP_A, [SUP_ROLE, "Agent"])
    fx.NOD_STATE["ready"] = False
    fx.ensure_sup_a(fx.SUP_A)
    assert fx.REPORT[-1] == "SUP-A missing or wrong role: skipped"
    assert fx.NOD_STATE["ready"] is False


def test_sup_a_missing_is_skipped_not_created_and_marks_the_map_not_ready(
    fx: Any, site: FakeSite
) -> None:
    _with_team_a(site, fx)
    fx.ensure_sup_a(fx.SUP_A)
    assert fx.SUP_A not in site.users
    assert fx.SUP_A not in site.teams["HD-TEAM-A"]["users"]
    assert fx.REPORT == ["SUP-A missing or wrong role: skipped"]
    assert fx.NOD_STATE["ready"] is False
    assert fx.FAILURES == []


def test_sup_a_without_the_supervisor_role_is_skipped_and_roles_are_kept(
    fx: Any, site: FakeSite
) -> None:
    site.add_user(fx.SUP_A, ["Agent"])
    _with_team_a(site, fx)
    fx.ensure_sup_a(fx.SUP_A)
    assert site.users[fx.SUP_A]["roles"] == ["Agent"]
    assert site.hd_agent_inserts == []
    assert fx.SUP_A not in site.teams["HD-TEAM-A"]["users"]
    assert fx.REPORT == ["SUP-A missing or wrong role: skipped"]
    assert fx.NOD_STATE["ready"] is False


def test_sup_a_disabled_is_skipped_and_the_map_is_not_ready(fx: Any, site: FakeSite) -> None:
    site.add_user(fx.SUP_A, [SUP_ROLE])
    site.users[fx.SUP_A]["enabled"] = 0
    _with_team_a(site, fx)
    fx.ensure_sup_a(fx.SUP_A)
    assert site.users[fx.SUP_A]["enabled"] == 0  # not re-enabled, not otherwise changed
    assert site.users[fx.SUP_A]["roles"] == [SUP_ROLE]
    assert site.hd_agent_inserts == []
    assert fx.SUP_A not in site.teams["HD-TEAM-A"]["users"]
    assert fx.REPORT == ["SUP-A disabled: skipped"]
    assert fx.NOD_STATE["ready"] is False
    assert fx.FAILURES == []


def test_sup_a_already_a_member_is_a_no_op(fx: Any, site: FakeSite) -> None:
    site.add_user(fx.SUP_A, [SUP_ROLE])
    _with_team_a(site, fx, members=[fx.SUP_A])
    fx.ensure_sup_a(fx.SUP_A)
    assert fx.REPORT == []
    assert site.teams["HD-TEAM-A"]["users"] == [fx.SUP_A]
    assert fx.NOD_STATE["ready"] is True


def test_sup_a_with_an_active_hd_agent_is_not_usable_and_not_ready(fx: Any, site: FakeSite) -> None:
    site.add_user(fx.SUP_A, [SUP_ROLE])
    # a leftover record, not made by the writer
    site.hd_agents.append({"user": fx.SUP_A, "is_active": 1})
    _with_team_a(site, fx)
    assert fx.sup_a_usable(fx.SUP_A) is False
    fx.ensure_sup_a(fx.SUP_A)
    # no membership change while the record is active
    assert fx.SUP_A not in site.teams["HD-TEAM-A"]["users"]
    assert fx.REPORT == ["SUP-A active HD Agent: skipped (deactivate it by hand, see README)"]
    assert fx.NOD_STATE["ready"] is False
    assert site.users[fx.SUP_A]["roles"] == [SUP_ROLE]  # roles untouched
    # record neither deleted nor changed
    assert len(site.hd_agents) == 1 and site.hd_agents[0]["is_active"] == 1
    assert fx.collect_manifest(NOW, DAYS)["nod_test_map_ready"] is False
    assert fx.FAILURES == []


def test_sup_a_becoming_active_after_its_membership_step_makes_the_map_not_ready(
    fx: Any, site: FakeSite
) -> None:
    site.add_user(fx.SUP_A, [SUP_ROLE])
    _with_team_a(site, fx)
    fx.ensure_sup_a(fx.SUP_A)
    assert fx.NOD_STATE["ready"] is True
    site.hd_agents.append({"user": fx.SUP_A, "is_active": 1})  # appears later in the run
    assert fx.collect_manifest(NOW, DAYS)["nod_test_map_ready"] is False


def test_sup_a_with_an_inactive_hd_agent_is_still_usable(fx: Any, site: FakeSite) -> None:
    site.add_user(fx.SUP_A, [SUP_ROLE])
    site.hd_agents.append({"user": fx.SUP_A, "is_active": 0})
    _with_team_a(site, fx)
    assert fx.sup_a_usable(fx.SUP_A) is True
    fx.ensure_sup_a(fx.SUP_A)
    assert fx.NOD_STATE["ready"] is True


def test_hd_agent_insert_adds_the_agent_role_as_helpdesk_does(fx: Any, site: FakeSite) -> None:
    site.add_user("support.one@example.test", [])
    fx.ensure_hd_agent("support.one@example.test")
    assert site.users["support.one@example.test"]["roles"] == ["Agent"]


def test_ensure_hd_agent_refuses_a_supervisor_before_any_insert(fx: Any, site: FakeSite) -> None:
    site.add_user(fx.SUP_B, [SUP_ROLE])
    fx.attempt(f"HD Agent {fx.SUP_B}", fx.ensure_hd_agent, fx.SUP_B)
    assert site.hd_agent_inserts == []
    assert site.users[fx.SUP_B]["roles"] == [SUP_ROLE]  # the Agent role was never added
    expected = [f"HD Agent {fx.SUP_B}: RuntimeError"]
    assert sorted(fx.FAILURES) == expected


def test_supervisors_never_get_an_hd_agent_and_keep_their_roles(fx: Any, site: FakeSite) -> None:
    for user, first, last, roles in fx.USERS:
        fx.ensure_user(user, first, last, roles)
    fx.ensure_hd_agents()
    assert site.hd_agent_inserts  # staff do get one
    assert not set(site.hd_agent_inserts) & fx.SUPERVISORS
    for supervisor in (fx.SUP_B, fx.SUP_OUT):
        assert site.users[supervisor]["roles"] == [SUP_ROLE]
    for staff in ("support.one", "support.two", "support.three", "support.four"):
        assert f"{staff}@example.test" in site.hd_agent_inserts
    assert fx.FAILURES == []


def test_sup_b_keeps_its_own_team_and_the_legacy_identity_is_labelled(fx: Any) -> None:
    sup_b = [u for u in fx.USERS if u[0] == fx.SUP_B]
    assert sup_b == [(fx.SUP_B, "AI", "Supervisor", [SUP_ROLE])]
    assert "ops.manager@example.test" in fx.LEGACY_NOTE
    assert "mis.mgr" in fx.LEGACY_NOTE["ops.manager@example.test"]
    assert fx.MIS == "mis.mgr@example.test"
    assert fx.MIS not in [email for email, _f, _l, _r in fx.USERS]


def test_sup_out_is_an_out_of_team_supervisor_created_with_the_role_only(fx: Any) -> None:
    created = [u for u in fx.USERS if u[0] == fx.SUP_OUT]
    assert created == [(fx.SUP_OUT, "AI", "Supervisor B", [SUP_ROLE])]
    assert fx.SUP_OUT in fx.TEAMS[fx.TEAM_B]
    assert fx.SUP_OUT not in fx.TEAMS[fx.TEAM_A]
    assert fx.SUP_B in fx.TEAMS[fx.TEAM_A] and fx.SUP_B not in fx.TEAMS[fx.TEAM_B]


def test_read_identity_reports_existence_roles_and_teams_without_secrets(
    fx: Any, site: FakeSite
) -> None:
    site.add_user(fx.SUP_OUT, [SUP_ROLE])
    site.hd_agents.append({"user": fx.SUP_OUT})
    site.add_team("HD-TEAM-B", fx.TEAM_B, [fx.SUP_OUT])
    titles = {"HD-TEAM-B": fx.TEAM_B}
    row = fx.read_identity(fx.SUP_OUT, titles)
    assert row == {
        "user": fx.SUP_OUT,
        "present": True,
        "enabled": True,
        "roles": [SUP_ROLE],
        "hd_agent": True,
        "teams": [fx.TEAM_B],
    }
    assert fx.read_identity(fx.MIS, titles) == {"user": fx.MIS, "present": False}


def test_manifest_identities_block_and_overdue_lists_are_separate(fx: Any) -> None:
    tickets = []
    for subject, team, assignee, kind in fx.TICKETS:
        response_by, resolution_by = fx.due_dates(NOW, subject)
        tickets.append(
            {
                "id": f"HD-TICKET-{subject}",
                "subject": f"demo-fx-{subject}",
                "fixture": subject,
                "kind": kind,
                "team": team,
                "assignees": [assignee] if assignee else [],
                "response_by": str(response_by),
                "resolution_by": str(resolution_by),
                "due_state": fx.due_state(NOW, response_by, resolution_by),
            }
        )
    identities = {
        "SUP-A": {"user": fx.SUP_A, "present": False},
        "SUP-B": {
            "user": fx.SUP_B,
            "present": True,
            "roles": [SUP_ROLE],
            "hd_agent": False,
            "teams": [fx.TEAM_A],
        },
        "SUP-OUT": {
            "user": fx.SUP_OUT,
            "present": True,
            "roles": [SUP_ROLE],
            "hd_agent": False,
            "teams": [fx.TEAM_B],
        },
        "MIS": {"user": fx.MIS, "present": True, "roles": ["AI Operations Manager"]},
        "STAFF-1": {"user": fx.STAFF_1, "present": True, "roles": ["Agent"]},
        "READBACK": {"user": fx.READBACK, "present": True, "roles": ["ACC Readback"]},
    }
    manifest = fx.build_manifest(
        "2026-12-07T10:00:00-05:00",
        users=[],
        teams=[],
        tickets=tickets,
        user_permissions=[],
        bookings=[],
        slots=[],
        customers=[],
        identities=identities,
        nod_ready=False,
    )
    assert set(manifest["identities"]) == {
        "SUP-A",
        "SUP-B",
        "SUP-OUT",
        "MIS",
        "STAFF-1",
        "READBACK",
    }
    assert manifest["identities"]["SUP-A"]["present"] is False
    assert manifest["overdue_ids"] == {
        "overdue_resolution": [
            "HD-TICKET-complaint-2",
            "HD-TICKET-in-team-1",
            "HD-TICKET-out-of-team-1",
        ],
        "overdue_response": ["HD-TICKET-report-1"],
    }
    assert "response-only" in manifest["overdue_definition"]["overdue_response"]
    assert manifest["overdue_definition"]["listed_separately"] is True
    assert manifest["nod_test_map_ready"] is False
    assert manifest["nod_test_map_principal"] == fx.SUP_A
    dumped = json.dumps(manifest, sort_keys=True).lower()
    for forbidden in ("password", "api_key", "api_secret", "token", "secret", "+1-876"):
        assert forbidden not in dumped, forbidden


def test_manifest_user_rows_use_the_key_user_not_email(fx: Any) -> None:
    manifest = fx.build_manifest(
        "t",
        users=[
            {
                "user": "support.one@example.test",
                "present": True,
                "enabled": True,
                "roles": ["Agent"],
            }
        ],
        teams=[],
        tickets=[],
        user_permissions=[],
        bookings=[],
        slots=[],
        customers=[],
        identities={"SUP-A": {"user": fx.SUP_A, "present": False}},
    )
    assert manifest["users"][0]["user"] == "support.one@example.test"
    assert all("email" not in row for row in manifest["users"])
    assert all("email" not in row for row in manifest["identities"].values())


def test_nod_ready_flag_follows_sup_a_state(fx: Any) -> None:
    args: list[Any] = ["t", [], [], [], [], [], [], []]
    assert fx.build_manifest(*args, nod_ready=True)["nod_test_map_ready"] is True
    assert fx.build_manifest(*args)["nod_test_map_ready"] is False


def test_collected_manifest_is_ready_only_while_sup_a_roles_are_exact(
    fx: Any, site: FakeSite
) -> None:
    site.add_user(fx.SUP_A, [SUP_ROLE])
    _with_team_a(site, fx)
    fx.ensure_sup_a(fx.SUP_A)
    assert fx.collect_manifest(NOW, DAYS)["nod_test_map_ready"] is True
    site.users[fx.SUP_A]["roles"].append("Agent")  # changed after the membership step
    assert fx.collect_manifest(NOW, DAYS)["nod_test_map_ready"] is False
    assert fx.FAILURES == []


def test_collected_manifest_is_not_ready_when_sup_a_is_absent(fx: Any, site: FakeSite) -> None:
    _with_team_a(site, fx)
    fx.ensure_sup_a(fx.SUP_A)
    assert fx.collect_manifest(NOW, DAYS)["nod_test_map_ready"] is False


def test_manifest_bookings_carry_no_contact_fields(fx: Any, site: FakeSite) -> None:
    _open_appointment(site, "2026-12-14 10:00:00")
    manifest = fx.collect_manifest(NOW, DAYS)
    assert manifest["bookings"] == [
        {"customer_name": "Demo FX Patient 02", "scheduled_time": "2026-12-14 10:00:00"}
    ]
    dumped = json.dumps(manifest)
    assert "+1-876" not in dumped
    assert "demo-fx-patient-02" not in dumped
    monday = [s["start"] for s in manifest["free_slots"] if s["date"] == "2026-12-14"]
    assert monday == ["14:00", "15:00", "16:00"]


def test_each_team_has_overdue_and_on_time_split_per_definition(fx: Any) -> None:
    tickets = []
    for subject, team, _assignee, _kind in fx.TICKETS:
        response_by, resolution_by = fx.due_dates(NOW, subject)
        tickets.append(
            {
                "id": f"ID-{subject}",
                "subject": f"demo-fx-{subject}",
                "fixture": subject,
                "kind": "",
                "team": team,
                "assignees": [],
                "response_by": None,
                "resolution_by": None,
                "due_state": fx.due_state(NOW, response_by, resolution_by),
            }
        )
    manifest = fx.build_manifest("t", [], [], tickets, [], [], [], [])
    assert manifest["team_queues"][fx.TEAM_A]["overdue_resolution"] == [
        "ID-complaint-2",
        "ID-in-team-1",
    ]
    assert manifest["team_queues"][fx.TEAM_A]["overdue_response"] == ["ID-report-1"]
    assert manifest["team_queues"][fx.TEAM_B]["overdue_resolution"] == ["ID-out-of-team-1"]
    assert manifest["team_queues"][fx.TEAM_B]["overdue_response"] == []
    assert "overdue" not in manifest["team_queues"][fx.TEAM_A]


def test_overdue_lists_count_only_open_tickets_like_the_team_queue_report(fx: Any) -> None:
    # Overdue by its dates but resolved (or paused): not in the AI Team Queue report
    # (status_category = Open), so the manifest must not list it as overdue either.
    tickets = []
    for subject, team, _assignee, _kind in fx.TICKETS:
        response_by, resolution_by = fx.due_dates(NOW, subject)
        status = {"in-team-1": "Resolved", "report-1": "Paused"}.get(subject, "Open")
        tickets.append(
            {
                "id": f"ID-{subject}",
                "subject": f"demo-fx-{subject}",
                "fixture": subject,
                "kind": "",
                "team": team,
                "assignees": [],
                "response_by": None,
                "resolution_by": None,
                "status_category": status,
                "due_state": fx.due_state(NOW, response_by, resolution_by),
            }
        )
    manifest = fx.build_manifest("t", [], [], tickets, [], [], [], [])
    assert manifest["team_queues"][fx.TEAM_A]["overdue_resolution"] == ["ID-complaint-2"]
    assert manifest["team_queues"][fx.TEAM_A]["overdue_response"] == []
    assert manifest["overdue_ids"]["overdue_resolution"] == [
        "ID-complaint-2",
        "ID-out-of-team-1",
    ]
    assert manifest["overdue_ids"]["overdue_response"] == []
    # The filter only drops the list entry; the resolved ticket stays in the stored ticket rows.
    assert any(
        t["id"] == "ID-in-team-1" and t["status_category"] == "Resolved"
        for t in manifest["tickets"]
    )


def test_manifest_is_json_and_carries_no_contact_details_or_secrets(fx: Any) -> None:
    tickets = []
    for subject, team, assignee, kind in fx.TICKETS:
        response_by, resolution_by = fx.due_dates(NOW, subject)
        tickets.append(
            {
                "id": f"HD-TICKET-{subject}",
                "subject": f"demo-fx-{subject}",
                "fixture": subject,
                "kind": kind,
                "team": team,
                "assignees": [assignee] if assignee else [],
                "response_by": str(response_by),
                "resolution_by": str(resolution_by),
                "due_state": fx.due_state(NOW, response_by, resolution_by),
            }
        )
    manifest = fx.build_manifest(
        "2026-12-07T10:00:00-05:00",
        users=[
            {
                "user": "support.one@example.test",
                "present": True,
                "enabled": True,
                "roles": ["Agent"],
            }
        ],
        teams=[{"team": fx.TEAM_A, "members": ["support.one@example.test"]}],
        tickets=tickets,
        user_permissions=[],
        bookings=[],
        slots=fx.free_slots(DAYS, booked=set()),
        customers=list(fx.CUSTOMERS),
    )
    dumped = json.dumps(manifest, sort_keys=True)
    assert json.loads(dumped)["schema"] == fx.MANIFEST_SCHEMA
    lowered = dumped.lower()
    for forbidden in ("+1-876", "phone", "api_key", "password", "secret"):
        assert forbidden not in lowered, forbidden
    assert "@example.test" in dumped  # synthetic addresses only


def test_failure_output_carries_the_type_name_only_never_the_message(
    fx: Any, site: FakeSite, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = "SECRET-MARKER-7f3a9c"

    def leaky_step() -> None:
        raise RuntimeError(f"api_secret={marker}")

    fx.attempt("synthetic step", leaky_step)

    def leaky_collect(*_args: Any) -> None:
        raise RuntimeError(f"password={marker}")

    monkeypatch.setattr(fx, "collect_manifest", leaky_collect)
    assert fx.collect_or_record(NOW, DAYS) is None
    fx.print_report(None)
    out = capsys.readouterr().out
    assert fx.FAILURES == ["synthetic step: RuntimeError", "manifest: RuntimeError"]
    assert marker not in out
    assert marker not in " ".join(fx.FAILURES)


def test_writer_prints_the_manifest_marker_and_refresh_saves_it() -> None:
    fx_text = FIXTURES.read_text(encoding="utf-8")
    assert 'MANIFEST_MARK = "@@MANIFEST@@"' in fx_text
    assert "print(MANIFEST_MARK + json.dumps(manifest, sort_keys=True))" in fx_text
    assert "extract_fixture_manifest()" in SCRIPT_TEXT
    assert "$SNAP/fixtures-manifest.json" in SCRIPT_TEXT
    assert "sed '/^@@MANIFEST@@/d; s/^/   /'" in SCRIPT_TEXT
    # grep exits 1 on no match and would abort under pipefail, so it must not be in that pipeline.
    assert "grep -v '^@@MANIFEST@@'" not in SCRIPT_TEXT


def test_customer_is_chosen_by_weekday_not_by_window_position(fx: Any) -> None:
    assert fx.customer_for(date(2026, 12, 14)) == fx.customer_for(
        date(2026, 12, 21)
    )  # both Mondays
    assert fx.customer_for(date(2026, 12, 14))[0] == fx.CUSTOMERS[0]


def test_sunday_run_then_monday_run_does_not_collide_on_the_10am_slot(
    fx: Any, site: FakeSite
) -> None:
    sunday, monday = date(2026, 12, 6), date(2026, 12, 7)
    fx.ensure_appointments(list(fx.weekdays_after(sunday)))
    assert fx.FAILURES == []
    first_run = {a["scheduled_time"]: a["customer_name"] for a in site.appointments}
    assert len(first_run) == 10  # Dec 7 to 11 and Dec 14 to 18

    fx.ensure_appointments(list(fx.weekdays_after(monday)))
    assert fx.FAILURES == []  # no ERPNext capacity refusal on the rerun
    stamps = [a["scheduled_time"] for a in site.appointments]
    assert len(stamps) == len(set(stamps)) == 11  # one new appointment, on Dec 21
    assert "2026-12-21 10:00:00" in stamps
    for stamp, customer in first_run.items():
        assert {a["scheduled_time"]: a["customer_name"] for a in site.appointments}[
            stamp
        ] == customer


def test_rerun_on_the_same_day_adds_nothing(fx: Any, site: FakeSite) -> None:
    days = list(fx.weekdays_after(date(2026, 12, 6)))
    fx.ensure_appointments(days)
    count = len(site.appointments)
    fx.ensure_appointments(days)
    assert len(site.appointments) == count
    assert fx.FAILURES == []


def test_open_fixture_booking_for_another_customer_counts_as_present(
    fx: Any, site: FakeSite
) -> None:
    _open_appointment(
        site,
        "2026-12-14 10:00:00",
        customer="Demo FX Patient 03",
        email="demo-fx-patient-03@example.test",
    )
    fx.ensure_appointments([date(2026, 12, 14)])
    assert len(site.appointments) == 1
    assert fx.FAILURES == []


def test_an_open_non_fixture_booking_at_the_slot_is_not_treated_as_present(
    fx: Any, site: FakeSite
) -> None:
    _open_appointment(
        site, "2026-12-14 10:00:00", customer="Real Patient", email="someone@clinic.test"
    )
    fx.ensure_appointments([date(2026, 12, 14)])
    assert fx.FAILURES == [
        "appointment 2026-12-14: RuntimeError"
    ]  # refused by capacity, type name only


def _posix_bash() -> str | None:
    """A real POSIX bash (Git Bash, MSYS, Linux). WSL's bash on Windows is refused.

    Same probe as tests/test_deploy_refresh.py: `uname -s` must answer; on win32 Linux means WSL.
    """
    found = shutil.which("bash")
    if not found:
        return None
    probe = subprocess.run([found, "-c", "uname -s"], capture_output=True, text=True, check=False)  # noqa: S603
    if probe.returncode != 0:
        return None
    if sys.platform == "win32" and "Linux" in probe.stdout:
        return None
    return found


def test_refresh_manifest_extraction_takes_only_the_marked_line() -> None:
    bash = _posix_bash()
    if bash is None:
        pytest.skip("no usable POSIX bash (Git Bash/MSYS/Linux) on PATH; WSL bash is refused")
    extract = re.search(r"sed -n '(s/\^@@MANIFEST@@//p)'", SCRIPT_TEXT)
    assert extract is not None
    sample = 'fixtures report:\n - a\n@@MANIFEST@@{"schema": 1}\n!FAILED\n'
    # Fixed bash path from shutil.which and constant arguments; the sample is test data.
    result = subprocess.run(  # noqa: S603
        [bash, "-c", f"printf '%s' \"$1\" | sed -n '{extract.group(1)}'", "_", sample],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == '{"schema": 1}\n'


def _manifest_shell_functions() -> str:
    """The two manifest functions from refresh.sh, copied verbatim (everything before cid_of)."""
    start = SCRIPT_TEXT.index("manifest_is_one_json_line() {")
    end = SCRIPT_TEXT.index("cid_of() {")
    return SCRIPT_TEXT[start:end]


def _json_tool_shim(tmp_path: Path) -> str:
    """A `python3` on PATH running the test interpreter, so refresh.sh's python3 check runs here."""
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    shim = shim_dir / "python3"
    shim.write_text(f'#!/bin/sh\nexec "{Path(sys.executable).as_posix()}" "$@"\n', encoding="utf-8")
    shim.chmod(0o755)
    return shim_dir.as_posix()


def _run_extract(
    tmp_path: Path, fixtures_out: str, dest_name: str, *, python: bool = True
) -> tuple[int, Path]:
    """Runs extract_fixture_manifest. python=True puts a python3 shim first on PATH; python=False
    puts a python3 stub that always fails first on PATH (hosts such as Ubuntu CI have
    /usr/bin/python3), so the no-python3 path is the one exercised."""
    bash = _posix_bash()
    if bash is None:
        pytest.skip("no usable POSIX bash (Git Bash/MSYS/Linux) on PATH; WSL bash is refused")
    snap = tmp_path / "snap"
    snap.mkdir(parents=True, exist_ok=True)
    (snap / "fixtures.out").write_text(fixtures_out, encoding="utf-8")
    funcs = tmp_path / "funcs.sh"
    funcs.write_text(_manifest_shell_functions(), encoding="utf-8")
    dest = snap / dest_name
    if python:
        shim = f"{_json_tool_shim(tmp_path)}:"
    else:
        stub_dir = tmp_path / "no-python"
        stub_dir.mkdir(parents=True, exist_ok=True)
        stub = stub_dir / "python3"
        stub.write_text("#!/bin/sh\nexit 127\n", encoding="utf-8", newline="\n")
        stub.chmod(0o755)
        shim = f"{stub_dir.as_posix()}:"
    path = f"{shim}{Path(bash).parent.as_posix()}:/usr/bin:/bin"
    env = {"PATH": path}
    # Constant script; the paths are test-created temp files, no user input.
    script = (
        'SNAP="$1"; . "$2"; if extract_fixture_manifest "$3"; then echo OK; else echo FAILED; fi'
    )
    result = subprocess.run(  # noqa: S603
        [bash, "-c", script, "_", snap.as_posix(), funcs.as_posix(), dest.as_posix()],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    return (0 if result.stdout.strip() == "OK" else 1), dest


def test_refresh_manifest_must_be_exactly_one_line_of_valid_json(tmp_path: Path) -> None:
    good = 'fixtures report:\n - a\n@@MANIFEST@@{"schema": 1, "tickets": []}\n'
    code, dest = _run_extract(tmp_path, good, "fixtures-manifest.json")
    assert code == 0
    assert dest.read_text(encoding="utf-8") == '{"schema": 1, "tickets": []}\n'

    two = good + '@@MANIFEST@@{"schema": 1}\n'
    code, dest = _run_extract(tmp_path / "two", two, "fixtures-manifest.json")
    assert code == 1 and not dest.exists()

    broken = 'x\n@@MANIFEST@@{"schema": 1,\n'
    code, dest = _run_extract(tmp_path / "broken", broken, "fixtures-manifest.json")
    assert code == 1 and not dest.exists()

    pretty = 'x\n@@MANIFEST@@{\n@@MANIFEST@@  "schema": 1\n'
    code, dest = _run_extract(tmp_path / "pretty", pretty, "fixtures-manifest.json")
    assert code == 1 and not dest.exists()


@pytest.mark.parametrize(
    "bad",
    [
        '{"schema": NaN}',
        '{"schema": Infinity}',
        '{"schema": -Infinity}',
        '[{"schema": 1}]',
        '{"schema": 1}{"schema": 2}',
        '{"schema": 1} {"schema": 2}',
    ],
)
def test_manifest_validator_refuses_nan_infinity_arrays_and_several_values(
    tmp_path: Path, bad: str
) -> None:
    code, dest = _run_extract(tmp_path, f"x\n@@MANIFEST@@{bad}\n", "fixtures-manifest.json")
    assert code == 1 and not dest.exists()


def test_manifest_validator_accepts_one_plain_object_with_python(tmp_path: Path) -> None:
    code, dest = _run_extract(tmp_path, '@@MANIFEST@@{"schema": 1, "x": null}\n', "m.json")
    assert code == 0
    assert dest.read_text(encoding="utf-8") == '{"schema": 1, "x": null}\n'


def test_manifest_validator_fails_closed_without_python(tmp_path: Path) -> None:
    """No jq fallback (some jq builds accept NaN): no python3, no manifest."""
    code, dest = _run_extract(tmp_path, '@@MANIFEST@@{"schema": 1}\n', "m.json", python=False)
    assert code == 1 and not dest.exists()


def test_postcheck_and_fixtures_have_no_undefined_names() -> None:
    """Both Hub helpers are excluded from the repo-wide ruff run; check undefined names (F821)."""
    for helper in ("deploy/refresh/postcheck.py", "deploy/refresh/fixtures.py"):
        result = subprocess.run(  # noqa: S603 - fixed argv, repo-local ruff
            [sys.executable, "-m", "ruff", "check", "--isolated", "--select", "F821", helper],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout


def test_failed_run_manifest_is_saved_under_the_failed_name_only() -> None:
    assert 'extract_fixture_manifest "$SNAP/fixtures-manifest.FAILED.json" || true' in SCRIPT_TEXT
    assert 'extract_fixture_manifest "$SNAP/fixtures-manifest.json" || fail_changed' in SCRIPT_TEXT
    # The normal name is removed before a run, so a stale manifest never passes for this run.
    assert (
        'rm -f "$SNAP/fixtures-manifest.json" "$SNAP/fixtures-manifest.FAILED.json"' in SCRIPT_TEXT
    )
    # The failure branch never writes the normal name.
    failure = SCRIPT_TEXT[SCRIPT_TEXT.index("if ! run_fixtures; then") :]
    failure = failure[: failure.index("fi\n")]
    assert 'fixtures-manifest.json"' not in failure.replace('FAILED.json"', "")
