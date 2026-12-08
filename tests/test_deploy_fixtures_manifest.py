"""A-10 acceptance fixtures: due dates, free slots, manifest, identities, SUP-A, Nod test-ID map.

Covers deploy/refresh/fixtures.py. That file runs inside the Hub's backend container, where frappe
is importable. Here it is loaded with a stub `frappe` module. The stub is a small in-memory site, so
the membership-only SUP-A path and the identity reads run with no database, network or live site.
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
NOW = datetime(2026, 12, 7, 10, 0, 0)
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
    """Attribute-style child row, as frappe returns them (row.user, row.parent)."""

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
            site.hd_agents.append({"user": data["user"]})
            self.name = data["user"]
        elif kind == "HD Team":
            self.name = f"HD-TEAM-{len(site.teams) + 1}"
            site.teams[self.name] = {
                "team_name": data["team_name"],
                "users": [r["user"] for r in data["users"]],
            }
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
            return any(a["user"] == filters["user"] for a in site.hd_agents)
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

    def savepoint(self, _name: str) -> None:
        return None

    def rollback(self, save_point: str | None = None) -> None:
        return None

    def commit(self) -> None:
        return None


class FakeSite:
    """In-memory stand-in for frappe: the db, get_all and get_doc that fixtures.py uses."""

    def __init__(self) -> None:
        self.known_roles: set[str] = {"Agent", SUP_ROLE, "AI Operations Manager", "Agent Manager"}
        self.users: dict[str, dict[str, Any]] = {}
        self.hd_agents: list[dict[str, Any]] = []
        self.teams: dict[str, dict[str, Any]] = {}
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
        **_kwargs: Any,
    ) -> list[str]:
        filters = filters or {}
        if doctype == "Has Role":
            user = self.users.get(str(filters.get("parent")), {"roles": []})
            return list(user["roles"]) if pluck == "role" else []
        if doctype == "HD Team Member":
            return [
                name for name, team in self.teams.items() if filters.get("user") in team["users"]
            ]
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


def test_sup_a_with_the_role_is_a_membership_only_change(fx: Any, site: FakeSite) -> None:
    site.add_user(fx.SUP_A, [SUP_ROLE])
    _with_team_a(site, fx)
    fx.ensure_sup_a(fx.SUP_A)
    assert site.users[fx.SUP_A]["roles"] == [SUP_ROLE]  # roles untouched
    assert {"user": fx.SUP_A} in site.hd_agents
    assert fx.SUP_A in site.teams["HD-TEAM-A"]["users"]
    assert fx.NOD_STATE["ready"] is True
    assert fx.FAILURES == []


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
    assert {"user": fx.SUP_A} not in site.hd_agents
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
    assert {"user": fx.SUP_A} not in site.hd_agents
    assert fx.SUP_A not in site.teams["HD-TEAM-A"]["users"]
    assert fx.REPORT == ["SUP-A disabled: skipped"]
    assert fx.NOD_STATE["ready"] is False
    assert fx.FAILURES == []


def test_sup_a_already_set_up_is_a_no_op(fx: Any, site: FakeSite) -> None:
    site.add_user(fx.SUP_A, [SUP_ROLE])
    site.hd_agents.append({"user": fx.SUP_A})
    _with_team_a(site, fx, members=[fx.SUP_A])
    fx.ensure_sup_a(fx.SUP_A)
    assert fx.REPORT == []
    assert site.teams["HD-TEAM-A"]["users"] == [fx.SUP_A]
    assert fx.NOD_STATE["ready"] is True


def test_sup_out_is_an_out_of_team_supervisor_created_with_the_role_only(
    fx: Any, site: FakeSite
) -> None:
    created = [u for u in fx.USERS if u[0] == fx.SUP_OUT]
    assert created == [(fx.SUP_OUT, "AI", "Supervisor B", [SUP_ROLE])]
    assert fx.SUP_OUT in fx.TEAMS[fx.TEAM_B]
    assert fx.SUP_OUT not in fx.TEAMS[fx.TEAM_A]
    assert fx.SUP_B in fx.TEAMS[fx.TEAM_A] and fx.SUP_B not in fx.TEAMS[fx.TEAM_B]
    fx.ensure_user(fx.SUP_OUT, "AI", "Supervisor B", [SUP_ROLE])
    fx.ensure_hd_agent(fx.SUP_OUT)
    assert site.users[fx.SUP_OUT]["roles"] == [SUP_ROLE]
    assert {"user": fx.SUP_OUT} in site.hd_agents


def test_sup_b_keeps_its_own_team_and_the_legacy_identity_is_labelled(fx: Any) -> None:
    sup_b = [u for u in fx.USERS if u[0] == fx.SUP_B]
    assert sup_b == [(fx.SUP_B, "AI", "Supervisor", [SUP_ROLE])]
    assert "ops.manager@example.test" in fx.LEGACY_NOTE
    assert "mis.mgr" in fx.LEGACY_NOTE["ops.manager@example.test"]
    assert fx.MIS == "mis.mgr@example.test"
    assert fx.MIS not in [email for email, _f, _l, _r in fx.USERS]


def test_read_identity_reports_existence_roles_and_teams_without_secrets(
    fx: Any, site: FakeSite
) -> None:
    site.add_user(fx.SUP_OUT, [SUP_ROLE])
    site.hd_agents.append({"user": fx.SUP_OUT})
    site.add_team("HD-TEAM-B", fx.TEAM_B, [fx.SUP_OUT])
    titles = {"HD-TEAM-B": fx.TEAM_B}
    row = fx.read_identity(fx.SUP_OUT, titles)
    assert row == {
        "email": fx.SUP_OUT,
        "present": True,
        "enabled": True,
        "roles": [SUP_ROLE],
        "hd_agent": True,
        "teams": [fx.TEAM_B],
    }
    assert fx.read_identity(fx.MIS, titles) == {"email": fx.MIS, "present": False}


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
        "SUP-A": {"email": fx.SUP_A, "present": False},
        "SUP-B": {
            "email": fx.SUP_B,
            "present": True,
            "roles": [SUP_ROLE],
            "hd_agent": True,
            "teams": [fx.TEAM_A],
        },
        "SUP-OUT": {
            "email": fx.SUP_OUT,
            "present": True,
            "roles": [SUP_ROLE],
            "hd_agent": True,
            "teams": [fx.TEAM_B],
        },
        "MIS": {"email": fx.MIS, "present": True, "roles": ["AI Operations Manager"]},
        "STAFF-1": {"email": fx.STAFF_1, "present": True, "roles": ["Agent"]},
        "READBACK": {"email": fx.READBACK, "present": True, "roles": ["ACC Readback"]},
    }
    manifest = fx.build_manifest(
        "2026-12-07T10:00:00-05:00",
        users=[],
        teams=[],
        tickets=tickets,
        user_permissions=[],
        appointments=[],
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


def test_nod_ready_flag_follows_sup_a_state(fx: Any) -> None:
    args: list[Any] = ["t", [], [], [], [], [], [], []]
    assert fx.build_manifest(*args, nod_ready=True)["nod_test_map_ready"] is True
    assert fx.build_manifest(*args)["nod_test_map_ready"] is False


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
                "email": "support.one@example.test",
                "present": True,
                "enabled": True,
                "roles": ["Agent"],
            }
        ],
        teams=[{"team": fx.TEAM_A, "members": ["support.one@example.test"]}],
        tickets=tickets,
        user_permissions=[],
        appointments=[],
        slots=fx.free_slots(DAYS, booked=set()),
        customers=list(fx.CUSTOMERS),
    )
    dumped = json.dumps(manifest, sort_keys=True)
    assert json.loads(dumped)["schema"] == fx.MANIFEST_SCHEMA
    lowered = dumped.lower()
    for forbidden in ("+1-876", "phone", "api_key", "password", "secret"):
        assert forbidden not in lowered, forbidden
    assert "@example.test" in dumped  # synthetic addresses only


def test_writer_prints_the_manifest_marker_and_refresh_saves_it() -> None:
    fx_text = FIXTURES.read_text(encoding="utf-8")
    assert 'MANIFEST_MARK = "@@MANIFEST@@"' in fx_text
    assert "print(MANIFEST_MARK + json.dumps(manifest, sort_keys=True))" in fx_text
    assert "extract_fixture_manifest()" in SCRIPT_TEXT
    assert "$SNAP/fixtures-manifest.json" in SCRIPT_TEXT
    assert "sed '/^@@MANIFEST@@/d; s/^/   /'" in SCRIPT_TEXT
    # grep exits 1 on no match and would abort under pipefail, so it must not be in that pipeline.
    assert "grep -v '^@@MANIFEST@@'" not in SCRIPT_TEXT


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
