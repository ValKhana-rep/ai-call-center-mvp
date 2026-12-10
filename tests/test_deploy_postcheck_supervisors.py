"""Supervisor checks of deploy/refresh/postcheck.py (the verify-fixtures gate), with a stub frappe.

postcheck.py runs inside the Hub's backend container. Here it is loaded with an in-memory stand-in
for the database calls the supervisor checks make, so the gate runs with no site, network or Docker.

What is pinned:
  * SUP-B (ai.supervisor) and SUP-OUT (ai.supervisor.b) must have NO active HD Agent record. A
    leftover active record fails the gate; an inactive one does not (the operator deactivates it by
    hand, see deploy/README.md).
  * SUP-A (nod-feasibility-sup) is checked when it exists: no active HD Agent, member of Demo
    Support A only, non-automatic roles exactly {AI Team Supervisor}. When it does not exist the
    gate records that.
  * the identity literals agree with fixtures.py (postcheck's docstring asks for that).
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
POSTCHECK = REPO_ROOT / "deploy" / "refresh" / "postcheck.py"
FIXTURES = REPO_ROOT / "deploy" / "refresh" / "fixtures.py"
SUP_ROLE = "AI Team Supervisor"
TEAM_A = "Demo Support A"
TEAM_B = "Demo Support B"
SUP_A = "nod-feasibility-sup@example.test"
SUP_B = "ai.supervisor@example.test"
SUP_OUT = "ai.supervisor.b@example.test"


class _Site:
    """Users, roles, HD Agent records and HD Teams: enough for the supervisor checks only."""

    def __init__(self) -> None:
        self.users: dict[str, list[str]] = {}
        self.hd_agents: list[dict[str, Any]] = []
        self.teams: dict[str, dict[str, Any]] = {
            "HD-TEAM-A": {"team_name": TEAM_A, "users": []},
            "HD-TEAM-B": {"team_name": TEAM_B, "users": []},
        }
        self.db = _Db(self)

    def agent_rows(self, filters: dict[str, Any]) -> list[dict[str, Any]]:
        rows = list(self.hd_agents)
        if "user" in filters:
            rows = [r for r in rows if r["user"] == filters["user"]]
        if "is_active" in filters:
            rows = [r for r in rows if r["is_active"] == filters["is_active"]]
        return rows

    def get_all(
        self, doctype: str, filters: dict[str, Any] | None = None, pluck: str | None = None
    ) -> list[Any]:
        filters = filters or {}
        if doctype == "Has Role":
            owner = str(filters.get("parent", ""))
            return list(self.users.get(owner, [])) if pluck == "role" else []
        if doctype == "HD Team Member":
            member = filters.get("user")
            return [name for name, team in self.teams.items() if member in team["users"]]
        return []  # DocPerm and Custom DocPerm: no level-9 read grant on the stub site

    def add_member(self, team_title: str, user: str) -> None:
        for team in self.teams.values():
            if team["team_name"] == team_title:
                team["users"].append(user)


class _Db:
    def __init__(self, site: _Site) -> None:
        self._site = site

    def exists(self, doctype: str, filters: Any = None) -> bool:
        if doctype == "User":
            return filters in self._site.users
        if doctype == "HD Agent":
            return bool(self._site.agent_rows(filters))
        return False

    def count(self, doctype: str, filters: dict[str, Any] | None = None) -> int:
        if doctype == "HD Agent":
            return len(self._site.agent_rows(filters or {}))
        return 0  # DocShare: the stub site never shares a ticket

    def get_value(self, doctype: str, filters: Any, fieldname: str | None = None) -> Any:
        if doctype == "HD Team":
            for name, team in self._site.teams.items():
                if team["team_name"] == filters["team_name"]:
                    return name
        return None


def _clean_site() -> _Site:
    site = _Site()
    site.users[SUP_B] = [SUP_ROLE]
    site.users[SUP_OUT] = [SUP_ROLE]
    site.users[SUP_A] = [
        SUP_ROLE,
        "Desk User",
    ]  # a Frappe-added automatic role is allowed for SUP-A
    site.add_member(TEAM_A, SUP_B)
    site.add_member(TEAM_A, SUP_A)
    site.add_member(TEAM_B, SUP_OUT)
    return site


def _load_postcheck(
    monkeypatch: pytest.MonkeyPatch,
    site: _Site,
    common: dict[str, Any] | None = None,
    site_conf: dict[str, Any] | None = None,
) -> Any:
    fake = types.ModuleType("frappe")
    setattr(fake, "db", site.db)  # noqa: B010 - stub module, attributes set dynamically
    # get_common_site_config() reads common_site_config.json only; frappe.conf adds the site on top.
    setattr(fake, "get_common_site_config", lambda *a, **k: dict(common or {}))  # noqa: B010
    setattr(fake, "conf", {**(common or {}), **(site_conf or {})})  # noqa: B010
    setattr(fake, "get_all", site.get_all)  # noqa: B010
    monkeypatch.setitem(sys.modules, "frappe", fake)
    monkeypatch.setenv("SITE", "demo-clinic.localhost")
    spec = importlib.util.spec_from_file_location("postcheck_under_test", POSTCHECK)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(monkeypatch: pytest.MonkeyPatch, site: _Site) -> tuple[Any, dict[str, bool]]:
    pc = _load_postcheck(monkeypatch, site)
    pc.fx_supervisors()
    return pc, {c["check"]: c["ok"] for c in pc.CHECKS}


def _named(results: dict[str, bool], fragment: str) -> list[bool]:
    return [ok for name, ok in results.items() if fragment in name]


def test_clean_site_passes_every_supervisor_check(monkeypatch: pytest.MonkeyPatch) -> None:
    pc, _results = _run(monkeypatch, _clean_site())
    assert all(c["ok"] for c in pc.CHECKS), [c for c in pc.CHECKS if not c["ok"]]
    # SUP-B 6, SUP-OUT 3, SUP-A 1 (no active HD Agent) + 2 (role, membership: it exists)
    assert len(pc.CHECKS) == 12


def test_clean_site_without_sup_a_passes_and_records_it(monkeypatch: pytest.MonkeyPatch) -> None:
    site = _clean_site()
    del site.users[SUP_A]
    site.teams["HD-TEAM-A"]["users"].remove(SUP_A)
    pc, results = _run(monkeypatch, site)
    assert all(c["ok"] for c in pc.CHECKS)
    assert len(pc.CHECKS) == 11  # SUP-A contributes its HD Agent check and one absent note
    assert any("SUP-A: absent" in name for name in results)


def test_leftover_active_hd_agent_for_sup_b_fails_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    site = _clean_site()
    site.hd_agents.append({"user": SUP_B, "is_active": 1})
    pc, results = _run(monkeypatch, site)
    assert results["supervisor SUP-B: no active HD Agent record"] is False
    assert not all(c["ok"] for c in pc.CHECKS)


def test_inactive_hd_agent_for_sup_b_does_not_fail_the_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = _clean_site()
    site.hd_agents.append({"user": SUP_B, "is_active": 0})
    pc, results = _run(monkeypatch, site)
    assert results["supervisor SUP-B: no active HD Agent record"] is True
    assert all(c["ok"] for c in pc.CHECKS)


@pytest.mark.parametrize(("user", "label"), [(SUP_OUT, "SUP-OUT"), (SUP_A, "SUP-A")])
def test_leftover_active_hd_agent_for_other_supervisors_fails(
    monkeypatch: pytest.MonkeyPatch, user: str, label: str
) -> None:
    site = _clean_site()
    site.hd_agents.append({"user": user, "is_active": 1})
    pc, results = _run(monkeypatch, site)
    assert results[f"supervisor {label}: no active HD Agent record"] is False
    assert not all(c["ok"] for c in pc.CHECKS)


def test_sup_out_in_team_a_as_well_fails_the_membership_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = _clean_site()
    site.add_member(TEAM_A, SUP_OUT)
    _pc, results = _run(monkeypatch, site)
    assert _named(results, "SUP-OUT: member of Demo Support B only") == [False]


def test_sup_a_in_team_b_as_well_fails_the_membership_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = _clean_site()
    site.add_member(TEAM_B, SUP_A)
    _pc, results = _run(monkeypatch, site)
    assert _named(results, "SUP-A: member of Demo Support A only") == [False]


def test_sup_a_with_an_extra_non_automatic_role_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    site = _clean_site()
    site.users[SUP_A] = [SUP_ROLE, "Agent"]
    _pc, results = _run(monkeypatch, site)
    assert _named(results, "SUP-A: non-automatic roles exactly AI Team Supervisor") == [False]


def test_postcheck_and_fixtures_agree_on_the_supervisor_identities() -> None:
    # Both files spell the identities as literals; drift between them is what this guards against.
    pc_text = POSTCHECK.read_text(encoding="utf-8")
    fx_text = FIXTURES.read_text(encoding="utf-8")
    for line in (
        f'SUP_A = "{SUP_A}"',
        f'SUP_B = "{SUP_B}"',
        f'SUP_OUT = "{SUP_OUT}"',
        f'SUP_ROLE = "{SUP_ROLE}"',
    ):
        assert line in pc_text, line
        assert line in fx_text, line


@pytest.mark.parametrize(
    ("delivery_enabled", "expected_ok"),
    [
        (0, True),
        (1, True),
        ("0", True),
        ("1", True),
        (False, True),
        (True, True),
        (None, True),
        (2, False),
    ],
)
def test_runtime_checks_records_delivery_state_for_both_zero_and_one(
    monkeypatch: pytest.MonkeyPatch, delivery_enabled: object, expected_ok: bool
) -> None:
    pc = _load_postcheck(monkeypatch, _clean_site())
    pc.runtime_checks(
        {
            "time_zone": pc.EXPECT_TZ,
            "pause_scheduler": False,
            "mute_emails": 1,
            "outgoing_email_accounts": [],
            "allow_tests": False,
            "developer_mode": False,
            "delivery_enabled": delivery_enabled,
            "demo_user_present": True,
        }
    )
    delivery_checks = [
        c
        for c in pc.CHECKS
        if c["check"] == "delivery state recorded (AI Automation Settings.enabled)"
    ]
    assert len(delivery_checks) == 1
    assert delivery_checks[0]["ok"] is expected_ok
    assert delivery_checks[0]["detail"] == f"enabled={delivery_enabled}"


@pytest.mark.parametrize(
    ("state_extra", "expected_ok", "expected_detail"),
    [
        ({}, True, "server_script_enabled truthy=False"),  # key absent from the site config
        ({"server_script_enabled": False}, True, "server_script_enabled truthy=False"),
        ({"server_script_enabled": True}, False, "server_script_enabled truthy=True"),
    ],
)
def test_runtime_checks_requires_server_script_off(
    monkeypatch: pytest.MonkeyPatch,
    state_extra: dict[str, object],
    expected_ok: bool,
    expected_detail: str,
) -> None:
    pc = _load_postcheck(monkeypatch, _clean_site())
    pc.runtime_checks(
        {
            "time_zone": pc.EXPECT_TZ,
            "pause_scheduler": False,
            "mute_emails": 1,
            "outgoing_email_accounts": [],
            "allow_tests": False,
            "developer_mode": False,
            "delivery_enabled": 0,
            "demo_user_present": True,
            **state_extra,
        }
    )
    checks = [c for c in pc.CHECKS if c["check"] == "server_script_enabled is absent or off"]
    assert len(checks) == 1
    assert checks[0]["ok"] is expected_ok
    assert checks[0]["detail"] == expected_detail


_ABSENT = object()


def _server_script_verdict(
    monkeypatch: pytest.MonkeyPatch, common: object, site_conf: object
) -> tuple[bool, dict[str, Any]]:
    """Capture the state as postcheck does, then verify it; return the result and the check."""
    common_conf: dict[str, Any] = {} if common is _ABSENT else {"server_script_enabled": common}
    site_values: dict[str, Any] = (
        {} if site_conf is _ABSENT else {"server_script_enabled": site_conf}
    )
    pc = _load_postcheck(monkeypatch, _clean_site(), common_conf, site_values)
    captured = pc.server_script_enabled()
    assert isinstance(captured, bool)
    pc.runtime_checks(
        {
            "time_zone": pc.EXPECT_TZ,
            "pause_scheduler": False,
            "mute_emails": 1,
            "outgoing_email_accounts": [],
            "allow_tests": False,
            "developer_mode": False,
            "delivery_enabled": 0,
            "demo_user_present": True,
            "server_script_enabled": captured,
        }
    )
    checks = [c for c in pc.CHECKS if c["check"] == "server_script_enabled is absent or off"]
    assert len(checks) == 1
    return checks[0]["ok"], checks[0]


@pytest.mark.parametrize(
    ("common", "site_conf", "passes"),
    [
        (_ABSENT, _ABSENT, True),  # missing
        (0, _ABSENT, True),  # false
        (False, _ABSENT, True),
        (
            "0",
            _ABSENT,
            False,
        ),  # a "0" string is non-empty, so Frappe's bool() enables Server Scripts
        (1, _ABSENT, False),  # true
        (True, _ABSENT, False),
        ("false", _ABSENT, False),  # Frappe's bool(): any non-empty string enables Server Scripts
        ("on", _ABSENT, False),
        ("enabled", _ABSENT, False),
        (1, 0, False),  # common=1, site=0: Frappe reads common only, so scripts run
        (
            _ABSENT,
            1,
            True,
        ),  # site=1, common absent: Frappe ignores the site value, scripts stay disabled
        (0, 1, True),
    ],
)
def test_server_script_check_follows_frappes_common_config_predicate(
    monkeypatch: pytest.MonkeyPatch, common: object, site_conf: object, passes: bool
) -> None:
    ok, check = _server_script_verdict(monkeypatch, common, site_conf)
    assert ok is passes
    # key name and boolean only: the configured value never reaches the output
    assert check["detail"] == f"server_script_enabled truthy={not passes}"
