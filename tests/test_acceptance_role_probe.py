"""Offline tests for the Hub role probe (P-17, S3-5).

The fake site answers password sessions, the System Manager read-back and the report scripts with
synthetic ``*.example.test`` accounts. Nothing here opens a socket or reads a real credential.
"""

from __future__ import annotations

import copy
import json
import os
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import acc_client
from acc_client import Transport
from acc_config import ConfigError
from acc_docker import Runner
from acc_role_probe import (
    APPS_PATH,
    DEFAULT_EXPECTED,
    LOGIN_PATH,
    LOGOUT_PATH,
    REPORT_SCRIPT_PATH,
    SM_HOLDERS_VAR,
    PrincipalFacts,
    classify_app,
    classify_status,
    load_expected,
    load_probe_logins,
    main,
    parse_council_overrides,
    resolve_expectation,
    validate_expected,
)
from tests.acceptance_fake_site import apply_env, make_docker

GUEST_A = "guest.a@example.test"
GUEST_B = "guest.b@example.test"
D05 = "d05.agent@example.test"
AGENT_OTHER = "agent.other@example.test"
AGENT_MGR = "agent.mgr@example.test"
SUPERVISOR = "supervisor@example.test"
MIS_MGR = "mis.mgr@example.test"
SALES = "sales.user@example.test"
SYSMGR = "sysmgr@example.test"
ADMIN = "Administrator"

PROBE_ENV: dict[str, str] = {
    "ACC_PROBE_GUEST_A_USER": GUEST_A,
    "ACC_PROBE_GUEST_A_PASSWORD": "pw-guest-a-fixture-long",
    "ACC_PROBE_GUEST_B_USER": GUEST_B,
    "ACC_PROBE_GUEST_B_PASSWORD": "pw-guest-b-fixture-long",
    "ACC_PROBE_D05_USER": D05,
    "ACC_PROBE_D05_PASSWORD": "pw-d05-agent-long",
    "ACC_PROBE_AGENT_OTHER_USER": AGENT_OTHER,
    "ACC_PROBE_AGENT_OTHER_PASSWORD": "pw-agent-other-long",
    "ACC_PROBE_AGENT_MANAGER_USER": AGENT_MGR,
    "ACC_PROBE_AGENT_MANAGER_PASSWORD": "pw-agent-mgr-fixture",
    "ACC_PROBE_SUPERVISOR_USER": SUPERVISOR,
    "ACC_PROBE_SUPERVISOR_PASSWORD": "pw-supervisor-fixture",
    "ACC_PROBE_MIS_MGR_USER": MIS_MGR,
    "ACC_PROBE_MIS_MGR_PASSWORD": "pw-mis-mgr-fixture-x",
    "ACC_PROBE_SALES_USER": SALES,
    "ACC_PROBE_SALES_PASSWORD": "pw-sales-fixture-long",
    "ACC_PROBE_SYSMGR_USER": SYSMGR,
    "ACC_PROBE_SYSMGR_PASSWORD": "pw-sysmgr-fixture-long",
    "ACC_PROBE_SM_HOLDERS": SYSMGR,
}
SECRET_VALUES = [
    value
    for name, value in PROBE_ENV.items()
    if name.endswith(("_USER", "_PASSWORD")) or name == SM_HOLDERS_VAR
]


def _match(name: str, info: dict[str, Any], condition: list[Any]) -> bool:
    if condition[0] == "Has Role":
        return bool(condition[3] in info["roles"])
    if condition[0] == "enabled":
        return bool(info["enabled"] == condition[2])
    if condition[0] == "name" and condition[1] == "in":
        return bool(name in condition[2])
    return True


class FakeRoleSite:
    """Password sessions, the System Manager read-back and the report scripts, in memory."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {}
        self.teams: dict[str, list[str]] = {}
        self.agents_active: dict[str, bool] = {}
        self.login_status_override: dict[str, int] = {}
        self.requests: list[tuple[str, str, bool]] = []
        self.logouts = 0
        self.crash_on: str | None = None

    def add_user(
        self,
        name: str,
        password: str,
        *,
        roles: list[str],
        user_type: str = "System User",
        apps: set[str] | None = None,
        reports: set[str] | None = None,
        api_key: str = "",
    ) -> None:
        self.users[name] = {
            "password": password,
            "roles": list(roles),
            "user_type": user_type,
            "enabled": 1,
            "api_key": api_key,
            "apps": set(apps or ()),
            "reports": set(reports or ()),
        }

    def session(self) -> Transport:
        """A fresh session: its own state, like a fresh cookie jar."""
        state: dict[str, str | None] = {"user": None}

        def send(request: urllib.request.Request, timeout: float) -> tuple[int, str]:
            return self._answer(request, state)

        return send

    def _answer(
        self, request: urllib.request.Request, state: dict[str, str | None]
    ) -> tuple[int, str]:
        parts = urllib.parse.urlsplit(request.full_url)
        path = parts.path
        self.requests.append((request.get_method(), path, request.has_header("Authorization")))
        if self.crash_on is not None and path == self.crash_on:
            raise RuntimeError("fixture crash")
        if path == LOGIN_PATH:
            return self._login(request, state)
        if path == LOGOUT_PATH:
            state["user"] = None
            self.logouts += 1
            return 200, "{}"
        user = state.get("user")
        if path == APPS_PATH:
            if user is None:
                return 403, "{}"
            routes = sorted(self.users[user]["apps"])
            return 200, json.dumps({"message": [{"route": route} for route in routes]})
        if path in ("/app", "/helpdesk", "/crm", "/insights", "/flow", "/help"):
            return (302, "") if user is None else (200, "<html></html>")
        if path == REPORT_SCRIPT_PATH:
            query = urllib.parse.parse_qs(parts.query)
            report = query.get("report_name", [""])[0]
            if user is not None and report in self.users[user]["reports"]:
                return 200, "{}"
            return 403, "{}"
        if path.startswith("/api/resource/"):
            return self._resource(path, parts.query, user)
        return 404, "{}"

    def _login(
        self, request: urllib.request.Request, state: dict[str, str | None]
    ) -> tuple[int, str]:
        data = request.data
        body = data.decode("utf-8") if isinstance(data, bytes) else ""
        form = urllib.parse.parse_qs(body)
        usr = form.get("usr", [""])[0]
        pwd = form.get("pwd", [""])[0]
        if usr in self.login_status_override:
            return self.login_status_override[usr], ""
        info = self.users.get(usr)
        if info is not None and info["password"] == pwd:
            state["user"] = usr
            return 200, json.dumps({"message": "Logged In"})
        return 401, "{}"

    def _resource(self, path: str, query: str, user: str | None) -> tuple[int, str]:
        if user is None or "System Manager" not in self.users[user]["roles"]:
            return 403, "{}"
        params = urllib.parse.parse_qs(query)
        filters = json.loads(params.get("filters", ["[]"])[0])
        segments = [urllib.parse.unquote(s) for s in path[len("/api/resource/") :].split("/")]
        doctype = segments[0]
        if doctype == "User" and len(segments) == 1:
            names = [
                n for n, info in self.users.items() if all(_match(n, info, f) for f in filters)
            ]
            return 200, json.dumps({"data": [{"name": n} for n in sorted(names)]})
        if doctype == "User" and len(segments) == 2 and segments[1] in self.users:
            info = self.users[segments[1]]
            data = {
                "name": segments[1],
                "roles": [{"role": role} for role in info["roles"]],
                "user_type": info["user_type"],
                "enabled": info["enabled"],
                "api_key": info["api_key"],
            }
            return 200, json.dumps({"data": data})
        if doctype == "HD Team" and len(segments) == 1:
            return 200, json.dumps({"data": [{"name": t} for t in sorted(self.teams)]})
        if doctype == "HD Team" and len(segments) == 2 and segments[1] in self.teams:
            members = [{"user": u} for u in self.teams[segments[1]]]
            return 200, json.dumps({"data": {"name": segments[1], "users": members}})
        if doctype == "HD Agent" and len(segments) == 1:
            names = [n for n in self.users if all(_match(n, {}, f) for f in filters)]
            rows = [
                {"name": n, "is_active": 1 if self.agents_active.get(n, True) else 0}
                for n in sorted(names)
            ]
            return 200, json.dumps({"data": rows})
        return 404, "{}"


def _site() -> FakeRoleSite:
    site = FakeRoleSite()
    pw = PROBE_ENV
    site.add_user(
        GUEST_A, pw["ACC_PROBE_GUEST_A_PASSWORD"], roles=[], user_type="Website User", apps=set()
    )
    site.add_user(
        GUEST_B, pw["ACC_PROBE_GUEST_B_PASSWORD"], roles=[], user_type="Website User", apps=set()
    )
    site.add_user(
        D05,
        pw["ACC_PROBE_D05_PASSWORD"],
        roles=["Agent"],
        apps={"/app", "/helpdesk"},
    )
    site.add_user(
        AGENT_OTHER,
        pw["ACC_PROBE_AGENT_OTHER_PASSWORD"],
        roles=["Agent"],
        apps={"/app", "/helpdesk"},
    )
    site.add_user(
        AGENT_MGR,
        pw["ACC_PROBE_AGENT_MANAGER_PASSWORD"],
        roles=["Agent Manager"],
        apps={"/app", "/helpdesk", "/crm", "/insights"},
    )
    site.add_user(
        SUPERVISOR,
        pw["ACC_PROBE_SUPERVISOR_PASSWORD"],
        roles=["AI Team Supervisor"],
        apps={"/app", "/flow"},
        reports={"AI Team Queue"},
    )
    site.add_user(
        MIS_MGR,
        pw["ACC_PROBE_MIS_MGR_PASSWORD"],
        roles=["AI Operations Manager"],
        apps={"/app", "/insights", "/flow"},
        reports={"AI Operations KPIs", "AI Staffing Suggestion"},
    )
    site.add_user(
        SALES,
        pw["ACC_PROBE_SALES_PASSWORD"],
        roles=["Sales User"],
        apps={"/app", "/crm"},
    )
    site.add_user(
        SYSMGR,
        pw["ACC_PROBE_SYSMGR_PASSWORD"],
        roles=["System Manager"],
        apps={"/app", "/helpdesk", "/crm", "/insights"},
        reports={"AI Operations KPIs", "AI Staffing Suggestion", "AI Team Queue"},
    )
    site.add_user(ADMIN, "not-used-by-the-probe", roles=["System Manager"])
    site.teams["Front Desk"] = [D05, AGENT_MGR]
    return site


def _probe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    site: FakeRoleSite,
    run_id: str,
    *extra: str,
    env: dict[str, str] | None = None,
    runner: Runner | None = None,
) -> int:
    apply_env(monkeypatch, tmp_path, **(PROBE_ENV if env is None else env))
    argv = ["--run-id", run_id, *extra]
    return main(argv, session_factory=site.session, runner=runner or make_docker().runner)


def _bundle(tmp_path: Path, run_id: str) -> dict[str, Any]:
    text = (tmp_path / run_id / "role_probe.records.json").read_text(encoding="utf-8")
    data: dict[str, Any] = json.loads(text)
    return data


def _records(tmp_path: Path, run_id: str) -> list[dict[str, Any]]:
    return list(_bundle(tmp_path, run_id)["records"])


def _record(tmp_path: Path, run_id: str, element: str) -> dict[str, Any]:
    matches = [r for r in _records(tmp_path, run_id) if r["element"] == element]
    assert len(matches) == 1
    return matches[0]


def _written_text(tmp_path: Path, run_id: str) -> str:
    run_dir = tmp_path / run_id
    return (run_dir / "role_probe.md").read_text(encoding="utf-8") + (
        run_dir / "role_probe.records.json"
    ).read_text(encoding="utf-8")


def _surface(**overrides: Any) -> dict[str, Any]:
    surface: dict[str, Any] = {
        "kind": "app",
        "route": "/s",
        "apps_screen_route": "/s",
        "gate_method": None,
        "route_200_means_allow": False,
    }
    surface.update(overrides)
    return surface


# Expectation table and helpers.


def test_shipped_expected_table_is_valid() -> None:
    assert validate_expected(load_expected(DEFAULT_EXPECTED)) == []


def test_expected_table_keeps_the_p17_required_refusals() -> None:
    table = load_expected(DEFAULT_EXPECTED)
    principals = table["principals"]
    assert principals["d05"]["expect"]["insights"] == "refuse"
    assert principals["d05"]["expect"]["flow"] == "refuse"
    assert principals["d05"]["expect"]["crm"] == "council:agent_reaches_crm"
    for guest in ("guest_a", "guest_b"):
        for surface in ("desk", "crm", "insights", "flow"):
            assert principals[guest]["expect"][surface] == "refuse"
    for key, surface in table["surfaces"].items():
        if surface["kind"] == "app" and key != "help":
            assert principals["anonymous"]["expect"][key] == "refuse"
    assert table["council_defaults"]["agent_reaches_crm"] is False


def _unknown_expectation(table: dict[str, Any]) -> None:
    table["principals"]["d05"]["expect"]["desk"] = "maybe"


def _missing_surface(table: dict[str, Any]) -> None:
    del table["principals"]["d05"]["expect"]["help"]


def _unknown_council(table: dict[str, Any]) -> None:
    table["principals"]["d05"]["expect"]["crm"] = "council:nope"


def _extra_principal(table: dict[str, Any]) -> None:
    table["principals"]["zzz"] = copy.deepcopy(table["principals"]["anonymous"])


def _route_without_slash(table: dict[str, Any]) -> None:
    table["surfaces"]["desk"]["route"] = "app"


@pytest.mark.parametrize(
    "mutate",
    [
        _unknown_expectation,
        _missing_surface,
        _unknown_council,
        _extra_principal,
        _route_without_slash,
    ],
)
def test_validate_expected_reports_each_problem(mutate: Callable[[dict[str, Any]], None]) -> None:
    table = copy.deepcopy(load_expected(DEFAULT_EXPECTED))
    mutate(table)
    assert validate_expected(table) != []


def test_resolve_expectation_and_council_overrides() -> None:
    council = {"agent_reaches_crm": False}
    assert resolve_expectation("allow", council) == "allow"
    assert resolve_expectation("refuse", council) == "refuse"
    assert resolve_expectation("skip", council) is None
    assert resolve_expectation("council:agent_reaches_crm", council) == "refuse"
    overridden = parse_council_overrides(["agent_reaches_crm=true"], council)
    assert resolve_expectation("council:agent_reaches_crm", overridden) == "allow"
    with pytest.raises(ValueError):
        resolve_expectation("maybe", council)
    assert parse_council_overrides(["agent_reaches_crm=TRUE"], council)["agent_reaches_crm"]
    with pytest.raises(ConfigError):
        parse_council_overrides(["nope=true"], council)
    with pytest.raises(ConfigError):
        parse_council_overrides(["agent_reaches_crm=maybe"], council)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (200, "ALLOW"),
        (302, "REFUSE"),
        (401, "REFUSE"),
        (403, "REFUSE"),
        (404, "INDETERMINATE"),
        (500, "INDETERMINATE"),
        (0, "INDETERMINATE"),
    ],
)
def test_classify_status_table(status: int, expected: str) -> None:
    assert classify_status(status) == expected


def _facts(**fields: Any) -> PrincipalFacts:
    return PrincipalFacts("p", **fields)


@pytest.mark.parametrize(
    ("surface", "facts", "expected"),
    [
        # A gate answer of 200 beats an apps screen that does not list the route.
        (
            _surface(gate_method="/api/method/gate"),
            _facts(
                apps_status=200,
                apps_routes=frozenset({"/app"}),
                gate_status={"s": 200},
                route_status={"s": 302},
            ),
            "ALLOW",
        ),
        (
            _surface(),
            _facts(apps_status=200, apps_routes=frozenset({"/s"})),
            "ALLOW",
        ),
        (
            _surface(),
            _facts(apps_status=200, apps_routes=frozenset({"/app"})),
            "REFUSE",
        ),
        (_surface(), _facts(apps_status=403), "REFUSE"),
        (_surface(), _facts(apps_status=404, route_status={"s": 302}), "REFUSE"),
        (
            _surface(route_200_means_allow=False),
            _facts(apps_status=404, route_status={"s": 200}),
            "INDETERMINATE",
        ),
        (
            _surface(route_200_means_allow=True),
            _facts(apps_status=404, route_status={"s": 200}),
            "ALLOW",
        ),
        (_surface(), _facts(apps_status=404, route_status={"s": 0}), "INDETERMINATE"),
        (
            _surface(apps_screen_route="/s/"),
            _facts(apps_status=200, apps_routes=frozenset({"/s"})),
            "ALLOW",
        ),
    ],
)
def test_classify_app_rule_order(
    surface: dict[str, Any], facts: PrincipalFacts, expected: str
) -> None:
    assert classify_app("s", surface, facts) == expected


def test_load_probe_logins_names_only() -> None:
    password = PROBE_ENV["ACC_PROBE_D05_PASSWORD"]
    env = {"ACC_PROBE_D05_USER": D05, "ACC_PROBE_D05_PASSWORD": password}
    login = load_probe_logins(env, None, ["d05"])["d05"]
    assert login.user == D05
    for shown in (repr(login), str(login)):
        assert D05 not in shown
        assert password not in shown
    with pytest.raises(ConfigError) as partial:
        load_probe_logins({"ACC_PROBE_D05_USER": D05}, None, ["d05"])
    assert "ACC_PROBE_D05_PASSWORD" in str(partial.value)
    assert D05 not in str(partial.value)
    short = {"ACC_PROBE_D05_USER": D05, "ACC_PROBE_D05_PASSWORD": "too-short-1"}
    with pytest.raises(ConfigError):
        load_probe_logins(short, None, ["d05"])
    file_text = f"ACC_PROBE_D05_USER={D05}\nACC_PROBE_D05_PASSWORD=pw-from-file-long\n"
    assert load_probe_logins({}, file_text, ["d05"])["d05"].user == D05
    process_env = {
        "ACC_PROBE_D05_USER": "env.user@example.test",
        "ACC_PROBE_D05_PASSWORD": "pw-from-env-long",
    }
    winner = load_probe_logins(process_env, file_text, ["d05"])
    assert winner["d05"].user == "env.user@example.test"
    assert load_probe_logins({}, None, ["d05"]) == {}


def test_cookie_session_opener_is_isolated_and_never_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # With an environment proxy set, the default env-proxy handler (http_open) would appear.
    monkeypatch.setenv("http_proxy", "http://proxy.invalid:3128")
    first = acc_client.cookie_session_opener()
    second = acc_client.cookie_session_opener()
    assert first is not second
    jars = []
    for opener in (first, second):
        handlers: list[urllib.request.BaseHandler] = vars(opener)["handlers"]
        cookies = [h for h in handlers if isinstance(h, urllib.request.HTTPCookieProcessor)]
        assert len(cookies) == 1
        jars.append(cookies[0].cookiejar)
        proxies = [h for h in handlers if isinstance(h, urllib.request.ProxyHandler)]
        # build_opener skips its env-proxy default when given ProxyHandler({}), and add_handler
        # drops that empty handler because it has no *_open hooks, so no proxy handler is installed.
        assert not proxies
        assert any(isinstance(h, acc_client._NoRedirect) for h in handlers)
    assert jars[0] is not jars[1]


# The live-shaped run against the fake site.


def test_happy_path_every_principal_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    site = _site()
    assert _probe(monkeypatch, tmp_path, site, "p17-pass") == 0
    bundle = _bundle(tmp_path, "p17-pass")
    records = bundle["records"]
    assert len(records) == 13
    assert all(r["status"] == "PASS" for r in records)
    assert bundle["metadata"]["p17"]["status"] == "PASS"
    observed = bundle["metadata"]["observations"]["d05"]["insights"]
    assert observed == {"observed": "REFUSE", "expected": "refuse"}
    shown = _written_text(tmp_path, "p17-pass") + capsys.readouterr().out
    for value in SECRET_VALUES:
        assert value not in shown
    for token in ("sid", "Logged In", "Authorization"):
        assert token not in shown
    assert all(not has_auth for _method, _path, has_auth in site.requests)
    posts = {path for method, path, _ in site.requests if method == "POST"}
    assert posts == {LOGIN_PATH}
    assert {method for method, _path, _ in site.requests} <= {"GET", "POST"}
    assert site.logouts == 9


@pytest.mark.parametrize("mutation", ["extra_role", "api_key", "team", "user_type"])
def test_d05_identity_violations_fail_by_name_not_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mutation: str,
) -> None:
    site = _site()
    d05 = site.users[D05]
    if mutation == "extra_role":
        d05["roles"] = ["Agent", "System Manager"]
    elif mutation == "api_key":
        d05["api_key"] = "fixture-key-present"
    elif mutation == "team":
        site.teams["Billing"] = [D05]
    else:
        d05["user_type"] = "Website User"
    run_id = f"p17-d05-{mutation.replace('_', '-')}"
    assert _probe(monkeypatch, tmp_path, site, run_id) == 1
    record = _record(tmp_path, run_id, "P-17 identity")
    assert record["status"] == "FAIL"
    needle = {
        "extra_role": "System Manager",
        "api_key": "an API key is set",
        "team": "2 team(s)",
        "user_type": "Website User",
    }[mutation]
    assert needle in record["actual"]
    shown = _written_text(tmp_path, run_id) + capsys.readouterr().out
    assert D05 not in shown


def test_guest_with_a_desk_role_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    site = _site()
    site.users[GUEST_B]["roles"] = ["Agent"]
    site.users[GUEST_B]["user_type"] = "System User"
    assert _probe(monkeypatch, tmp_path, site, "p17-guest") == 1
    record = _record(tmp_path, "p17-guest", "P-17 identity")
    assert record["status"] == "FAIL"
    assert "extra role(s): Agent" in record["actual"]


def test_d05_reaching_insights_fails_and_crm_follows_the_council(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _site()
    site.users[D05]["apps"].add("/insights")
    assert _probe(monkeypatch, tmp_path, site, "p17-insights") == 1
    record = _record(tmp_path, "p17-insights", "P-17 apps:d05")
    assert record["status"] == "FAIL"
    assert "insights: observed ALLOW, expected REFUSE" in record["actual"]

    site = _site()
    site.users[D05]["apps"].add("/crm")
    assert _probe(monkeypatch, tmp_path, site, "p17-crm") == 1
    record = _record(tmp_path, "p17-crm", "P-17 apps:d05")
    assert "crm: observed ALLOW, expected REFUSE" in record["actual"]

    site = _site()
    site.users[D05]["apps"].add("/crm")
    site.users[AGENT_OTHER]["apps"].add("/crm")  # the council answer covers every plain Agent
    run_id = "p17-crm-council"
    council = ("--council", "agent_reaches_crm=true")
    assert _probe(monkeypatch, tmp_path, site, run_id, *council) == 0
    assert _record(tmp_path, run_id, "P-17 apps:d05")["status"] == "PASS"


def test_sm_holders_mismatch_fails_with_counts_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    other = "other.sm@example.test"
    env = {**PROBE_ENV, SM_HOLDERS_VAR: other}
    site = _site()
    assert _probe(monkeypatch, tmp_path, site, "p17-holders", env=env) == 1
    record = _record(tmp_path, "p17-holders", "P-17 sm-holders")
    assert record["status"] == "FAIL"
    assert "1 listed but not holding" in record["actual"]
    assert "1 holding but not listed" in record["actual"]
    shown = _written_text(tmp_path, "p17-holders") + capsys.readouterr().out
    assert other not in shown
    assert SYSMGR not in shown


def test_sm_owner_list_unset_is_partial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = {name: value for name, value in PROBE_ENV.items() if name != SM_HOLDERS_VAR}
    site = _site()
    assert _probe(monkeypatch, tmp_path, site, "p17-no-owner", env=env) == 1
    record = _record(tmp_path, "p17-no-owner", "P-17 sm-holders")
    assert record["status"] == "PARTIAL"
    assert any(SM_HOLDERS_VAR in missing for missing in record["missing"])


def test_routed_team_without_an_active_member_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _site()
    assert _probe(monkeypatch, tmp_path, site, "p17-billing", "--routed-team", "Billing") == 1
    record = _record(tmp_path, "p17-billing", "P-17 teams")
    assert record["status"] == "FAIL"
    assert "Billing: team not found" in record["actual"]

    site = _site()
    site.agents_active = {D05: False, AGENT_MGR: False}
    assert _probe(monkeypatch, tmp_path, site, "p17-idle") == 1
    record = _record(tmp_path, "p17-idle", "P-17 teams")
    assert record["status"] == "FAIL"
    assert "Front Desk: 0 active member(s)" in record["actual"]


def test_unconfigured_principal_is_partial_not_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = "ACC_PROBE_GUEST_B_"
    env = {name: value for name, value in PROBE_ENV.items() if not name.startswith(prefix)}
    site = _site()
    assert _probe(monkeypatch, tmp_path, site, "p17-unset", env=env) == 1
    record = _record(tmp_path, "p17-unset", "P-17 apps:guest_b")
    assert record["status"] == "PARTIAL"
    missing = " ".join(record["missing"])
    assert "ACC_PROBE_GUEST_B_USER" in missing
    assert "ACC_PROBE_GUEST_B_PASSWORD" in missing
    assert (
        _bundle(tmp_path, "p17-unset")["metadata"]["observations"]["guest_b"]["desk"]["observed"]
        == "NOT RUN"
    )


def test_login_refused_or_redirected_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = {**PROBE_ENV, "ACC_PROBE_SALES_PASSWORD": "not-the-fixture-password"}
    site = _site()
    site.login_status_override[SUPERVISOR] = 302
    assert _probe(monkeypatch, tmp_path, site, "p17-refused", env=env) == 1
    sales = _record(tmp_path, "p17-refused", "P-17 apps:sales")
    assert sales["status"] == "FAIL"
    assert "login failed (http=401)" in sales["actual"]
    supervisor = _record(tmp_path, "p17-refused", "P-17 apps:supervisor")
    assert supervisor["status"] == "FAIL"
    assert "login redirected (http=302)" in supervisor["actual"]
    # Anonymous plus the seven accounts that logged in: no surface request for the two refusals.
    apps_requests = [path for _method, path, _auth in site.requests if path == APPS_PATH]
    assert len(apps_requests) == 8


def test_without_sysmgr_identity_is_indeterminate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _site()
    run_id = "p17-no-sysmgr"
    args = ("--principal", "d05", "--principal", "guest_a")
    assert _probe(monkeypatch, tmp_path, site, run_id, *args) == 1
    for element in ("P-17 identity", "P-17 sm-holders", "P-17 teams"):
        record = _record(tmp_path, run_id, element)
        assert record["status"] == "PARTIAL"
        assert "sysmgr not selected" in record["actual"]


def test_dry_run_needs_no_env_and_no_network(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in list(os.environ):
        if name.startswith("ACC_"):
            monkeypatch.delenv(name)

    def no_session() -> Transport:
        raise AssertionError("a dry run must not open a session")

    assert main(["--run-id", "p17-dry", "--dry-run"], session_factory=no_session) == 0
    out = capsys.readouterr().out
    assert "ACC_PROBE_D05_USER" in out
    assert SM_HOLDERS_VAR in out
    assert "example.test" not in out


@pytest.mark.parametrize("case", ["bad-run-id", "bad-expected", "bad-council", "partial-env"])
def test_bad_inputs_exit_2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    site = _site()
    env: dict[str, str] = dict(PROBE_ENV)
    run_id = "p17-bad"
    argv: list[str] = []
    if case == "bad-run-id":
        run_id = "x"
    elif case == "bad-expected":
        bad = tmp_path / "bad-table.json"
        bad.write_text("[]", encoding="utf-8")
        argv = ["--expected", str(bad)]
    elif case == "bad-council":
        argv = ["--council", "bogus=true"]
    else:
        del env["ACC_PROBE_D05_PASSWORD"]
    apply_env(monkeypatch, tmp_path, **env)
    rc = main(
        ["--run-id", run_id, *argv],
        session_factory=site.session,
        runner=make_docker().runner,
    )
    assert rc == 2
    assert not (tmp_path / run_id).exists()
    assert site.requests == []


def test_crash_mid_run_still_writes_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _site()
    site.crash_on = APPS_PATH
    assert _probe(monkeypatch, tmp_path, site, "p17-crash") == 1
    bundle = _bundle(tmp_path, "p17-crash")
    assert bundle["metadata"]["exception_type"] == "RuntimeError"
    assert all(r["status"] != "PASS" for r in bundle["records"])
    shown = _written_text(tmp_path, "p17-crash")
    for name in (GUEST_A, D05, SYSMGR):
        assert name not in shown


def test_demo_site_check_runs_unless_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _site()
    assert _probe(monkeypatch, tmp_path, site, "p17-demo") == 0

    def refusing(argv: list[str], timeout: float) -> tuple[int, str]:
        return 1, ""

    refused_site = _site()
    apply_env(monkeypatch, tmp_path, **PROBE_ENV)
    rc = main(
        ["--run-id", "p17-refused-demo"],
        session_factory=refused_site.session,
        runner=refusing,
    )
    assert rc == 2
    assert refused_site.requests == []

    skipped_site = _site()
    assert _probe(monkeypatch, tmp_path, skipped_site, "p17-skip", "--skip-docker") == 0
    limitations = _records(tmp_path, "p17-skip")[0]["limitations"]
    assert "--skip-docker" in limitations
