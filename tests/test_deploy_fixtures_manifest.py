"""A-10 acceptance fixtures: due dates, free slots, manifest, Nod test-ID map.

Covers deploy/refresh/fixtures.py. That file runs inside the Hub's backend container, where frappe
is importable. Here it is loaded with a stub `frappe` module, so only the pure helpers, the refusal
before any database call, and the static wiring in deploy/refresh.sh are exercised. No database,
no network, no live site.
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


def test_nod_test_map_names_only_fixtures_that_exist(fx: Any) -> None:
    subjects = {subject for subject, _t, _a, _k in fx.TICKETS}
    seen = set()
    for entry in fx.NOD_TEST_MAP:
        seen.add(entry["nod_test"])
        assert entry["principal"] == fx.SUPERVISOR
        for key in ("ticket", "own_team_ticket", "out_of_team_ticket"):
            if key in entry:
                assert entry[key] in subjects, (entry["nod_test"], entry[key])
    assert {"TKT-01", "FRP-01", "FRP-02", "PRM-01"} <= seen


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


def test_team_queues_split_overdue_ids_per_team(fx: Any) -> None:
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
    assert manifest["team_queues"][fx.TEAM_A]["overdue"] == ["ID-complaint-2", "ID-in-team-1"]
    assert manifest["team_queues"][fx.TEAM_A]["response_overdue"] == ["ID-report-1"]
    assert manifest["team_queues"][fx.TEAM_B]["overdue"] == ["ID-out-of-team-1"]


def test_writer_prints_the_manifest_marker_and_refresh_saves_it() -> None:
    fx_text = FIXTURES.read_text(encoding="utf-8")
    assert 'MANIFEST_MARK = "@@MANIFEST@@"' in fx_text
    assert "print(MANIFEST_MARK + json.dumps(manifest, sort_keys=True))" in fx_text
    assert "extract_fixture_manifest()" in SCRIPT_TEXT
    assert "$SNAP/fixtures-manifest.json" in SCRIPT_TEXT
    assert "grep -v '^@@MANIFEST@@'" in SCRIPT_TEXT


def test_refresh_manifest_extraction_takes_only_the_marked_line() -> None:
    bash = shutil.which("bash")
    # WSL's bash has different paths; Git Bash is needed.
    if bash is None or "system32" in bash.lower():
        pytest.skip("no Git Bash on PATH")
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
