"""Hub role and permission probe for preflight P-17 (S3-5). Read-only.

For each role account the driver opens a password session on the Preview site, one principal at a
time, and records ALLOW, REFUSE or INDETERMINATE for each surface: ``/app``, ``/helpdesk``,
``/crm``, ``/insights``, ``/flow``, ``/help`` and three ACC Script Reports. The verdicts are
compared with ``role_probe_expected.json``. The System Manager session then reads back the
identity facts:

- D-05 has exactly the roles in ``d05_roles_exact``, sits in exactly one team and has no API key;
- Guest A and Guest B are portal-only;
- the System Manager holders equal the owner's list (counts only);
- every routed team has an active member.

Verdict rules (first match wins): a surface gate method, when one is configured, decides by its
HTTP status. For an app surface with an apps-screen route, ``frappe.apps.get_apps`` decides.
Otherwise the route status decides: 3xx, 401 and 403 are REFUSE; 200 is ALLOW only where the table
says a 200 means allow (SPA shells answer 200 to every session), and anything else is
INDETERMINATE. A report script answers 200 to a session allowed to run it and 401/403 otherwise.

Environment variable NAMES (values come from the owner, are never printed and never recorded):
``ACC_PROBE_<PRINCIPAL>_USER`` and ``ACC_PROBE_<PRINCIPAL>_PASSWORD`` for each principal except
``anonymous`` (passwords at least 12 characters), and ``ACC_PROBE_SM_HOLDERS`` for the owner's
comma-separated System Manager list (Administrator excluded).

Side effects: login and logout write native ``Activity Log`` and session rows, and refused requests
may leave ``AI Action Log`` audit rows, so this driver is not strictly zero-write. It creates,
edits and deletes no document, and it never follows a redirect.

Usage::

    python scripts/acceptance/acc_role_probe.py --run-id p17-run --dry-run
    python scripts/acceptance/acc_role_probe.py --run-id p17-run \\
        --base-url https://<preview-host> --skip-docker
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from acc_client import Transport, cookie_session_transport, resource_path
from acc_config import ENV_FILE_VAR, ConfigError, parse_env_file, validate_run_id
from acc_docker import DockerRefused, Runner, default_runner, require_demo_site
from acc_evidence import (
    LABEL_LIVE,
    STATUS_FAIL,
    STATUS_PARTIAL,
    STATUS_PASS,
    EvidenceError,
    EvidenceRecord,
)
from acc_flow import Outcome
from acc_frappe_boundary import ProbeItem
from acc_gate_a import (
    aggregate_status,
    load_driver_settings,
    prepare_driver_run,
    record_crash,
    run_then_write,
    write_driver_evidence,
)

TIER = "product-host scripted"
ALLOW = "ALLOW"
REFUSE = "REFUSE"
INDETERMINATE = "INDETERMINATE"
NOT_RUN = "NOT RUN"
SKIPPED = "SKIPPED"
DEFAULT_EXPECTED = Path(__file__).with_name("role_probe_expected.json")
PRINCIPALS: tuple[str, ...] = (
    "anonymous",
    "guest_a",
    "guest_b",
    "d05",
    "agent_other",
    "agent_manager",
    "supervisor",
    "mis_mgr",
    "sales",
    "sysmgr",
)
USER_PRINCIPALS: tuple[str, ...] = ("d05", "guest_a", "guest_b")
ADMIN_PRINCIPAL = "sysmgr"
FRONT_DESK = "Front Desk"
ENV_PREFIX = "ACC_PROBE_"
USER_SUFFIX = "_USER"
PASSWORD_SUFFIX = "_PASSWORD"  # noqa: S105 - an env var name suffix, not a password
SM_HOLDERS_VAR = "ACC_PROBE_SM_HOLDERS"
MIN_PROBE_PASSWORD_LENGTH = 12
STANDARD_USERS = frozenset({"Administrator", "Guest"})
_STANDARD_FOLDED = frozenset(name.casefold() for name in STANDARD_USERS)
SYSTEM_MANAGER_ROLE = "System Manager"
LOGIN_PATH = "/api/method/login"
LOGOUT_PATH = "/api/method/logout"
APPS_PATH = "/api/method/frappe.apps.get_apps"
REPORT_SCRIPT_PATH = "/api/method/frappe.desk.query_report.get_script"
RECORD_FILES = ("role_probe.md", "role_probe.records.json")
SessionFactory = Callable[[], Transport]
_TOP_KEYS = (
    "council_defaults",
    "automatic_roles",
    "d05_roles_exact",
    "d05_teams_exact",
    "guest_allowed_roles",
    "routed_teams",
    "surfaces",
    "principals",
)
_LIST_KEYS = ("automatic_roles", "d05_roles_exact", "d05_teams_exact", "guest_allowed_roles")
_EXPECT_WORDS = ("allow", "refuse", "skip")
_COUNCIL_PREFIX = "council:"


# Credentials: names only. Nothing here prints, logs or records a username or a password.


class ProbeLogin:
    """A username/password pair for one principal. ``repr``/``str`` never show either value."""

    __slots__ = ("_password", "_user", "principal")

    def __init__(self, principal: str, user: str, password: str) -> None:
        self.principal = principal
        self._user = user
        self._password = password

    @property
    def user(self) -> str:
        return self._user

    def form_fields(self) -> dict[str, str]:
        return {"usr": self._user, "pwd": self._password}

    def secret_values(self) -> tuple[str, str]:
        """The raw username and password, for leak scanning of outgoing evidence only."""
        return (self._user, self._password)

    def __repr__(self) -> str:
        return f"ProbeLogin({self.principal!r}, <hidden>)"

    __str__ = __repr__


def login_var_names(principal: str) -> tuple[str, str]:
    """The ``(user, password)`` environment variable NAMES for one principal."""
    base = ENV_PREFIX + principal.upper()
    return base + USER_SUFFIX, base + PASSWORD_SUFFIX


def _merged_env(environ: Mapping[str, str], env_file_text: str | None) -> dict[str, str]:
    """The env file values, overlaid by the process environment (which wins)."""
    merged: dict[str, str] = {}
    if env_file_text is not None:
        merged.update(parse_env_file(env_file_text))
    merged.update(environ)
    return merged


def load_probe_logins(
    environ: Mapping[str, str], env_file_text: str | None, principals: Sequence[str]
) -> dict[str, ProbeLogin]:
    """Read the username/password pairs of the selected principals. Messages never show values."""
    merged = _merged_env(environ, env_file_text)
    logins: dict[str, ProbeLogin] = {}
    for principal in principals:
        if principal == "anonymous":
            continue
        user_var, password_var = login_var_names(principal)
        user = merged.get(user_var, "").strip()
        password = merged.get(password_var, "")
        if not user and not password:
            continue
        if not user or not password:
            raise ConfigError(f"{principal}: set both {user_var} and {password_var}")
        if user.casefold() in _STANDARD_FOLDED:
            raise ConfigError(f"{user_var} must name a role account, not a standard account")
        if len(password) < MIN_PROBE_PASSWORD_LENGTH:
            raise ConfigError(
                f"{password_var} is shorter than {MIN_PROBE_PASSWORD_LENGTH} characters"
            )
        logins[principal] = ProbeLogin(principal, user, password)
    return logins


def load_owner_sm_holders(
    environ: Mapping[str, str], env_file_text: str | None
) -> frozenset[str] | None:
    """The owner's System Manager list, casefolded. ``None`` when the variable is unset."""
    raw = _merged_env(environ, env_file_text).get(SM_HOLDERS_VAR, "").strip()
    if not raw:
        return None
    names = {entry.strip().casefold() for entry in raw.split(",")}
    return frozenset(name for name in names if name and name not in _STANDARD_FOLDED)


# Expectation table (pure).


def load_expected(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ConfigError("the expectation table must be a JSON object")
    return data


def validate_expected(table: Mapping[str, Any]) -> list[str]:
    """Every reason the table is not usable. An empty list means the table is valid."""
    missing = [key for key in _TOP_KEYS if key not in table]
    if missing:
        return ["missing keys: " + ", ".join(missing)]
    council = table["council_defaults"]
    if not isinstance(council, dict) or not all(isinstance(v, bool) for v in council.values()):
        return ["council_defaults must map each key to true or false"]
    surfaces = table["surfaces"]
    principals = table["principals"]
    if not isinstance(surfaces, dict) or not isinstance(principals, dict):
        return ["surfaces and principals must be objects"]
    problems: list[str] = []
    for key in _LIST_KEYS:
        value = table[key]
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            problems.append(f"{key} must be a list of strings")
    if set(principals) != set(PRINCIPALS):
        problems.append("principals must be exactly " + ", ".join(PRINCIPALS))
    for key, surface in surfaces.items():
        problems.extend(_surface_problems(str(key), surface))
    surface_keys = {str(key) for key in surfaces}
    council_keys = {str(key) for key in council}
    for name, spec in principals.items():
        problems.extend(_principal_problems(str(name), spec, surface_keys, council_keys))
    return problems


def _surface_problems(key: str, surface: object) -> list[str]:
    if not isinstance(surface, dict):
        return [f"surface {key}: must be an object"]
    if surface.get("kind") == "report":
        report = surface.get("report")
        if not isinstance(report, str) or not report:
            return [f"surface {key}: report must be a non-empty string"]
        return []
    if surface.get("kind") != "app":
        return [f"surface {key}: kind must be app or report"]
    problems: list[str] = []
    route = surface.get("route")
    if not isinstance(route, str) or not route.startswith("/"):
        problems.append(f"surface {key}: route must start with /")
    apps_route = surface.get("apps_screen_route")
    if apps_route is not None and (
        not isinstance(apps_route, str) or not apps_route.startswith("/")
    ):
        problems.append(f"surface {key}: apps_screen_route must be null or start with /")
    gate = surface.get("gate_method")
    if gate is not None and (
        not isinstance(gate, str) or not gate.startswith("/api/method/")
    ):
        problems.append(f"surface {key}: gate_method must be null or an /api/method/ path")
    if not isinstance(surface.get("route_200_means_allow"), bool):
        problems.append(f"surface {key}: route_200_means_allow must be true or false")
    return problems


def _principal_problems(
    name: str, spec: object, surface_keys: set[str], council_keys: set[str]
) -> list[str]:
    if not isinstance(spec, dict):
        return [f"principal {name}: must be an object"]
    problems: list[str] = []
    label = spec.get("label")
    if not isinstance(label, str) or not label.strip():
        problems.append(f"principal {name}: label must be a non-empty string")
    login = spec.get("login")
    if not isinstance(login, bool):
        problems.append(f"principal {name}: login must be true or false")
    elif name == "anonymous" and login:
        problems.append("principal anonymous: login must be false")
    elif name != "anonymous" and not login:
        problems.append(f"principal {name}: login must be true")
    expect = spec.get("expect")
    if not isinstance(expect, dict):
        problems.append(f"principal {name}: expect must be an object")
        return problems
    if {str(key) for key in expect} != surface_keys:
        problems.append(f"principal {name}: expect must name exactly the surfaces")
    for skey, value in expect.items():
        if not _valid_expectation(value, council_keys):
            problems.append(f"principal {name}: {skey} has an unknown expectation")
    return problems


def _valid_expectation(value: object, council_keys: Collection[str]) -> bool:
    if not isinstance(value, str):
        return False
    if value in _EXPECT_WORDS:
        return True
    if value.startswith(_COUNCIL_PREFIX):
        return value[len(_COUNCIL_PREFIX) :] in council_keys
    return False


def resolve_expectation(value: str, council: Mapping[str, bool]) -> str | None:
    """``allow`` or ``refuse``; ``None`` for ``skip`` (observed and recorded, never asserted)."""
    if value == "skip":
        return None
    if value in ("allow", "refuse"):
        return value
    if value.startswith(_COUNCIL_PREFIX):
        key = value[len(_COUNCIL_PREFIX) :]
        if key not in council:
            raise ValueError(f"unknown council key: {key}")
        return "allow" if council[key] else "refuse"
    raise ValueError(f"unknown expectation: {value}")


def parse_council_overrides(values: Sequence[str], defaults: Mapping[str, bool]) -> dict[str, bool]:
    """``KEY=true|false`` overrides merged over the defaults. Unknown keys are refused."""
    merged = dict(defaults)
    for raw in values:
        key, sep, value = raw.partition("=")
        key = key.strip()
        if not sep or key not in defaults:
            raise ConfigError(f"--council: unknown key {key!r}")
        lowered = value.strip().lower()
        if lowered not in ("true", "false"):
            raise ConfigError(f"--council {key}: the value must be true or false")
        merged[key] = lowered == "true"
    return merged


# Verdict rules (pure).


def classify_status(status: int) -> str:
    if status == 200:
        return ALLOW
    if _refused_status(status):
        return REFUSE
    return INDETERMINATE


def _refused_status(status: int) -> bool:
    return status in (401, 403) or 300 <= status < 400


def _normalize_route(route: str) -> str:
    stripped = route.rstrip("/")
    return stripped or "/"


@dataclass
class PrincipalFacts:
    """What one principal's session saw. HTTP statuses and route names only, never bodies."""

    principal: str
    configured: bool = False
    login_status: int = 0  # HTTP status of the login POST; 0 = not attempted or unreachable
    logged_in: bool = False
    apps_status: int = 0
    apps_routes: frozenset[str] | None = None
    gate_status: dict[str, int] = field(default_factory=dict)
    route_status: dict[str, int] = field(default_factory=dict)
    report_status: dict[str, int] = field(default_factory=dict)


def classify_app(key: str, surface: Mapping[str, Any], facts: PrincipalFacts) -> str:
    """The verdict for one app surface, by the rules in the module docstring."""
    gate = surface.get("gate_method")
    if gate and key in facts.gate_status:
        return classify_status(facts.gate_status[key])
    apps_route = surface.get("apps_screen_route")
    if apps_route:
        if facts.apps_status == 200 and facts.apps_routes is not None:
            listed = _normalize_route(str(apps_route)) in facts.apps_routes
            return ALLOW if listed else REFUSE
        if _refused_status(facts.apps_status):
            return REFUSE
    status = facts.route_status.get(key, 0)
    if _refused_status(status):
        return REFUSE
    if status == 200:
        return ALLOW if surface.get("route_200_means_allow") else INDETERMINATE
    return INDETERMINATE


def classify_report(facts: PrincipalFacts, key: str) -> str:
    return classify_status(facts.report_status.get(key, 0))


# Facts read through the sessions (no usernames in the verdict data, no response bodies).


@dataclass
class UserFacts:
    """A user record as the System Manager session read it. ``None`` means not readable."""

    roles: frozenset[str] | None = None
    user_type: str | None = None
    enabled: bool | None = None
    has_api_key: bool | None = None
    teams: tuple[str, ...] | None = None  # sorted HD Team names that list this user


@dataclass
class SiteFacts:
    admin_ok: bool = False  # the System Manager session logged in and the admin reads ran
    sm_holder_count: int | None = None
    sm_missing: int | None = None  # owner-listed names not holding System Manager
    sm_extra: int | None = None  # System Manager holders not on the owner list
    team_active_members: dict[str, int] | None = None  # team name -> active member count


@dataclass
class RoleProbeOutcome(Outcome):
    skip_docker: bool = False
    council: dict[str, bool] = field(default_factory=dict)
    routed_teams: list[str] = field(default_factory=list)
    principals_run: list[str] = field(default_factory=list)
    principal_facts: dict[str, PrincipalFacts] = field(default_factory=dict)
    user_facts: dict[str, UserFacts] = field(default_factory=dict)
    site: SiteFacts = field(default_factory=SiteFacts)
    # principal -> surface -> {"observed": ALLOW|REFUSE|INDETERMINATE|NOT RUN, "expected": ...}
    observations: dict[str, dict[str, dict[str, str]]] = field(default_factory=dict)
    items: list[ProbeItem] = field(default_factory=list)


def _add_item(outcome: RoleProbeOutcome, group: str, name: str, status: str, detail: str) -> None:
    outcome.items.append(ProbeItem(group=group, name=name, status=status, detail=detail))
    outcome.check(f"{group}:{name}", status == STATUS_PASS, detail)


def _listed(values: Iterable[str]) -> str:
    return ", ".join(values) or "none"


def _team_list(routed: Iterable[str]) -> list[str]:
    """The routed teams with Front Desk always included, duplicates removed, order kept."""
    return list(dict.fromkeys([*routed, FRONT_DESK]))


# Collection (network; tests drive it through a fake transport).


def _build(
    url: str,
    *,
    method: str,
    accept: str,
    data: bytes | None = None,
    content_type: str | None = None,
) -> urllib.request.Request:
    headers = {"Accept": accept}
    if content_type is not None:
        headers["Content-Type"] = content_type
    # The base URL was validated by acc_config before any call is made.
    return urllib.request.Request(url, data=data, method=method, headers=headers)  # noqa: S310


class RoleSession:
    """One cookie-carrying password session. No request carries an Authorization header."""

    def __init__(self, base_url: str, transport: Transport, *, timeout: float) -> None:
        self._base = base_url.rstrip("/")
        self._transport = transport
        self._timeout = timeout
        self.logged_in = False

    def _send(self, request: urllib.request.Request) -> tuple[int, str]:
        try:
            return self._transport(request, self._timeout)
        except OSError:
            return 0, ""  # unreachable, refused or timed out: never retried

    def login(self, login: ProbeLogin) -> int:
        data = urllib.parse.urlencode(login.form_fields()).encode("utf-8")
        request = _build(
            self._base + LOGIN_PATH,
            method="POST",
            accept="application/json",
            data=data,
            content_type="application/x-www-form-urlencoded",
        )
        status, _body = self._send(request)
        self.logged_in = status == 200
        return status

    def get(self, path: str, *, accept: str = "application/json") -> int:
        status, _body = self._send(_build(self._base + path, method="GET", accept=accept))
        return status

    def get_json(self, path: str) -> tuple[int, object]:
        request = _build(self._base + path, method="GET", accept="application/json")
        status, body = self._send(request)
        if status != 200:
            return status, None
        try:
            return status, json.loads(body)
        except ValueError:
            return status, None

    def logout(self) -> None:
        self._send(_build(self._base + LOGOUT_PATH, method="GET", accept="application/json"))
        self.logged_in = False


def collect_principal(
    session: RoleSession, principal: str, login: ProbeLogin | None, table: Mapping[str, Any]
) -> PrincipalFacts:
    """Log in (when there is a login) and read every surface. The caller logs out."""
    facts = PrincipalFacts(principal, configured=login is not None or principal == "anonymous")
    if not facts.configured:
        return facts
    if login is not None:
        facts.login_status = session.login(login)
        facts.logged_in = facts.login_status == 200
        if not facts.logged_in:
            return facts
    status, payload = session.get_json(APPS_PATH)
    facts.apps_status = status
    message = payload.get("message") if isinstance(payload, dict) else None
    if status == 200 and isinstance(message, list):
        facts.apps_routes = frozenset(
            _normalize_route(row["route"])
            for row in message
            if isinstance(row, dict) and isinstance(row.get("route"), str)
        )
    surfaces: Mapping[str, Any] = table["surfaces"]
    for key, surface in surfaces.items():
        if surface["kind"] == "app":
            if surface.get("gate_method"):
                facts.gate_status[key] = session.get(str(surface["gate_method"]))
            facts.route_status[key] = session.get(str(surface["route"]), accept="text/html")
        else:
            query = urllib.parse.urlencode({"report_name": str(surface["report"])})
            facts.report_status[key] = session.get(f"{REPORT_SCRIPT_PATH}?{query}")
    return facts


def _data_rows(payload: object) -> list[dict[str, Any]] | None:
    """The rows of a Frappe list answer, or ``None`` when the shape is not as expected."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, list):
        return None
    return [row for row in data if isinstance(row, dict)]


def _data_dict(payload: object) -> dict[str, Any] | None:
    """The ``data`` object of a Frappe document answer, or ``None``."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    return data if isinstance(data, dict) else None


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _hold(held: list[str], values: Iterable[str]) -> None:
    """Register usernames for the leak scan. Standard accounts are never registered."""
    for value in values:
        if value and value.casefold() not in _STANDARD_FOLDED:
            held.append(value)


def _list_rows(
    session: RoleSession,
    doctype: str,
    fields: list[str],
    filters: list[Any] | None = None,
) -> list[dict[str, Any]] | None:
    params: dict[str, str] = {"fields": json.dumps(fields), "limit_page_length": "0"}
    if filters is not None:
        params["filters"] = json.dumps(filters)
    query = urllib.parse.urlencode(params)
    _status, payload = session.get_json(f"{resource_path(doctype)}?{query}")
    return _data_rows(payload)


def _read_user(session: RoleSession, user: str) -> UserFacts:
    _status, payload = session.get_json(resource_path("User", user))
    data = _data_dict(payload)
    facts = UserFacts()
    if data is None:
        return facts
    roles = data.get("roles")
    if isinstance(roles, list):
        facts.roles = frozenset(
            str(row["role"])
            for row in roles
            if isinstance(row, dict) and isinstance(row.get("role"), str)
        )
    user_type = data.get("user_type")
    if isinstance(user_type, str):
        facts.user_type = user_type
    enabled = _as_int(data.get("enabled"))
    if enabled is not None:
        facts.enabled = bool(enabled)
    if "api_key" in data:
        facts.has_api_key = bool(data["api_key"])
    return facts


def _team_members(session: RoleSession, team: str, held: list[str]) -> set[str] | None:
    _status, payload = session.get_json(resource_path("HD Team", team))
    data = _data_dict(payload)
    rows = data.get("users") if data is not None else None
    if not isinstance(rows, list):
        return None
    members = {str(row["user"]) for row in rows if isinstance(row, dict) and "user" in row}
    _hold(held, members)
    return members


def _read_membership(session: RoleSession, held: list[str]) -> dict[str, set[str]] | None:
    """Every HD Team and its members, or ``None`` when any read fails."""
    rows = _list_rows(session, "HD Team", ["name"])
    if rows is None:
        return None
    membership: dict[str, set[str]] = {}
    for row in rows:
        name = row.get("name")
        if not isinstance(name, str):
            return None
        members = _team_members(session, name, held)
        if members is None:
            return None
        membership[name] = members
    return membership


def _active_counts(
    session: RoleSession, membership: Mapping[str, set[str]], teams: Sequence[str]
) -> dict[str, int] | None:
    """Active members (enabled user AND HD Agent ``is_active``) per routed team that exists."""
    present = [team for team in dict.fromkeys(teams) if team in membership]
    counts = {team: 0 for team in present}
    members = sorted({member for team in present for member in membership[team]})
    if not members:
        return counts
    enabled_rows = _list_rows(
        session, "User", ["name"], [["enabled", "=", 1], ["name", "in", members]]
    )
    agent_rows = _list_rows(
        session, "HD Agent", ["name", "is_active"], [["name", "in", members]]
    )
    if enabled_rows is None or agent_rows is None:
        return None
    enabled = {str(row["name"]).casefold() for row in enabled_rows if "name" in row}
    working = {
        str(row["name"]).casefold()
        for row in agent_rows
        if "name" in row and bool(row.get("is_active"))
    }
    active = enabled & working
    for team in present:
        counts[team] = sum(1 for member in membership[team] if member.casefold() in active)
    return counts


def collect_admin_facts(
    session: RoleSession,
    logins: Mapping[str, ProbeLogin],
    routed_teams: Sequence[str],
    owner_holders: frozenset[str] | None,
    held: list[str],
) -> tuple[dict[str, UserFacts], SiteFacts]:
    """The identity reads, made on the logged-in System Manager session before its logout."""
    users: dict[str, UserFacts] = {}
    for principal in USER_PRINCIPALS:
        login = logins.get(principal)
        if login is not None:
            users[principal] = _read_user(session, login.user)
    membership = _read_membership(session, held)
    if membership is not None:
        for principal, facts in users.items():
            user_key = logins[principal].user.casefold()
            facts.teams = tuple(
                sorted(
                    team
                    for team, members in membership.items()
                    if any(member.casefold() == user_key for member in members)
                )
            )
    site = SiteFacts()
    if membership is not None:
        site.team_active_members = _active_counts(session, membership, _team_list(routed_teams))
    rows = _list_rows(
        session,
        "User",
        ["name"],
        [["Has Role", "role", "=", SYSTEM_MANAGER_ROLE], ["enabled", "=", 1]],
    )
    if rows is not None:
        names = [str(row["name"]) for row in rows if "name" in row]
        _hold(held, names)
        observed = {name.casefold() for name in names} - _STANDARD_FOLDED
        site.sm_holder_count = len(observed)
        if owner_holders is not None:
            site.sm_missing = len(owner_holders - observed)
            site.sm_extra = len(observed - owner_holders)
    site.admin_ok = True
    return users, site


# Evaluation (pure, offline-testable; called after collection).


def _record_not_run(
    outcome: RoleProbeOutcome, principal: str, spec: Mapping[str, Any], surfaces: Mapping[str, Any]
) -> None:
    observed_map = outcome.observations.setdefault(principal, {})
    for skey in surfaces:
        observed_map[skey] = {
            "observed": NOT_RUN,
            "expected": _expected_text(spec["expect"][skey], outcome.council),
        }


def _expected_text(value: str, council: Mapping[str, bool]) -> str:
    resolved = resolve_expectation(value, council)
    return resolved if resolved is not None else "skip"


def _login_detail(status: int) -> str:
    if status == 0:
        return "login unreachable"
    if 300 <= status < 400:
        return f"login redirected (http={status})"
    return f"login failed (http={status})"


def evaluate_principal(outcome: RoleProbeOutcome, principal: str, table: Mapping[str, Any]) -> None:
    group = f"P-17 apps:{principal}"
    spec: Mapping[str, Any] = table["principals"][principal]
    surfaces: Mapping[str, Any] = table["surfaces"]
    facts = outcome.principal_facts.get(principal, PrincipalFacts(principal))
    if principal != "anonymous" and not facts.configured:
        user_var, password_var = login_var_names(principal)
        detail = f"not configured: set {user_var} and {password_var}"
        _add_item(outcome, group, "login", SKIPPED, detail)
        _record_not_run(outcome, principal, spec, surfaces)
        return
    if principal != "anonymous" and not facts.logged_in:
        _add_item(outcome, group, "login", STATUS_FAIL, _login_detail(facts.login_status))
        _record_not_run(outcome, principal, spec, surfaces)
        return
    observed_map = outcome.observations.setdefault(principal, {})
    for skey, surface in surfaces.items():
        is_app = surface["kind"] == "app"
        if is_app:
            observed = classify_app(skey, surface, facts)
        else:
            observed = classify_report(facts, skey)
        expected = resolve_expectation(str(spec["expect"][skey]), outcome.council)
        observed_map[skey] = {
            "observed": observed,
            "expected": expected if expected is not None else "skip",
        }
        if expected is None:
            continue
        if observed == INDETERMINATE:
            status = INDETERMINATE
        elif observed == expected.upper():
            status = STATUS_PASS
        else:
            status = STATUS_FAIL
        detail = f"observed {observed}, expected {expected.upper()}"
        if is_app:
            detail += f"; route http={facts.route_status.get(skey, 0)}"
        _add_item(outcome, group, skey, status, detail)


def _check_d05(
    outcome: RoleProbeOutcome,
    actual: frozenset[str],
    user_type: str,
    enabled: bool,
    has_key: bool,
    teams: tuple[str, ...],
    table: Mapping[str, Any],
) -> None:
    group = "P-17 identity"
    want_roles = frozenset(str(role) for role in table["d05_roles_exact"])
    if actual == want_roles:
        _add_item(outcome, group, "d05.roles", STATUS_PASS, "matches d05_roles_exact")
    else:
        unexpected = sorted(actual - want_roles)
        missing = sorted(want_roles - actual)
        detail = f"unexpected: {_listed(unexpected)}; missing: {_listed(missing)}"
        _add_item(outcome, group, "d05.roles", STATUS_FAIL, detail)
    if user_type == "System User" and enabled:
        _add_item(outcome, group, "d05.desk-user", STATUS_PASS, "System User, enabled")
    else:
        detail = f"user_type={user_type}; enabled={enabled}"
        _add_item(outcome, group, "d05.desk-user", STATUS_FAIL, detail)
    if has_key:
        _add_item(outcome, group, "d05.api-key", STATUS_FAIL, "an API key is set")
    else:
        _add_item(outcome, group, "d05.api-key", STATUS_PASS, "no API key")
    want_teams = tuple(sorted(str(team) for team in table["d05_teams_exact"]))
    detail = f"{len(teams)} team(s): {_listed(teams)}"
    status = STATUS_PASS if teams == want_teams else STATUS_FAIL
    _add_item(outcome, group, "d05.teams", status, detail)


def _check_guest(
    outcome: RoleProbeOutcome,
    principal: str,
    actual: frozenset[str],
    user_type: str,
    enabled: bool,
    has_key: bool,
    table: Mapping[str, Any],
) -> None:
    group = "P-17 identity"
    if user_type == "Website User" and enabled:
        _add_item(outcome, group, f"{principal}.portal-only", STATUS_PASS, "Website User, enabled")
    else:
        detail = f"user_type={user_type}; enabled={enabled}"
        _add_item(outcome, group, f"{principal}.portal-only", STATUS_FAIL, detail)
    allowed = {str(role) for role in table["guest_allowed_roles"]}
    extra = sorted(actual - allowed)
    if extra:
        detail = f"extra role(s): {_listed(extra)}"
        _add_item(outcome, group, f"{principal}.roles", STATUS_FAIL, detail)
    else:
        detail = "no role beyond guest_allowed_roles"
        _add_item(outcome, group, f"{principal}.roles", STATUS_PASS, detail)
    if has_key:
        _add_item(outcome, group, f"{principal}.api-key", STATUS_FAIL, "an API key is set")
    else:
        _add_item(outcome, group, f"{principal}.api-key", STATUS_PASS, "no API key")


def evaluate_identity(outcome: RoleProbeOutcome, table: Mapping[str, Any]) -> None:
    group = "P-17 identity"
    if not outcome.site.admin_ok:
        detail = "sysmgr session unavailable; identity not read"
        _add_item(outcome, group, "admin-session", INDETERMINATE, detail)
        return
    auto = {str(role) for role in table["automatic_roles"]}
    for principal in USER_PRINCIPALS:
        facts = outcome.user_facts.get(principal)
        if facts is None:
            _add_item(outcome, group, f"{principal}.read", SKIPPED, "no login configured")
            continue
        roles = facts.roles
        user_type = facts.user_type
        enabled = facts.enabled
        has_key = facts.has_api_key
        teams = facts.teams
        if (
            roles is None
            or user_type is None
            or enabled is None
            or has_key is None
            or teams is None
        ):
            detail = "user record not readable"
            _add_item(outcome, group, f"{principal}.read", INDETERMINATE, detail)
            continue
        actual = roles - auto
        if principal == "d05":
            _check_d05(outcome, actual, user_type, enabled, has_key, teams, table)
        else:
            _check_guest(outcome, principal, actual, user_type, enabled, has_key, table)


def evaluate_sm_holders(outcome: RoleProbeOutcome, owner_list_set: bool) -> None:
    group = "P-17 sm-holders"
    site = outcome.site
    if not site.admin_ok:
        _add_item(outcome, group, "holders", INDETERMINATE, "sysmgr session unavailable")
        return
    if site.sm_holder_count is None:
        _add_item(outcome, group, "holders", INDETERMINATE, "holder list not readable")
        return
    count = site.sm_holder_count
    detail = f"{count} holder(s), Administrator excluded"
    _add_item(outcome, group, "count", STATUS_PASS if count >= 1 else STATUS_FAIL, detail)
    if not owner_list_set:
        _add_item(outcome, group, "owner-list", INDETERMINATE, f"set {SM_HOLDERS_VAR}")
        return
    if site.sm_missing is None or site.sm_extra is None:
        _add_item(outcome, group, "owner-list", INDETERMINATE, "holder list not readable")
        return
    missing, extra = site.sm_missing, site.sm_extra
    detail = (
        f"{count} holder(s); {missing} listed but not holding; "
        f"{extra} holding but not listed"
    )
    status = STATUS_PASS if missing == 0 and extra == 0 else STATUS_FAIL
    _add_item(outcome, group, "owner-list", status, detail)


def evaluate_teams(outcome: RoleProbeOutcome) -> None:
    group = "P-17 teams"
    counts = outcome.site.team_active_members
    if not outcome.site.admin_ok or counts is None:
        _add_item(outcome, group, "teams", INDETERMINATE, "team membership not readable")
        return
    for team in _team_list(outcome.routed_teams):
        if team not in counts:
            _add_item(outcome, group, team, STATUS_FAIL, "team not found")
            continue
        active = counts[team]
        status = STATUS_PASS if active >= 1 else STATUS_FAIL
        _add_item(outcome, group, team, status, f"{active} active member(s)")


# Run, records and the P-17 summary.


def run_role_probe(
    *,
    base_url: str,
    logins: Mapping[str, ProbeLogin],
    table: Mapping[str, Any],
    principals: Sequence[str],
    owner_holders: frozenset[str] | None,
    session_factory: SessionFactory,
    timeout: float,
    outcome: RoleProbeOutcome,
) -> None:
    for login in logins.values():
        _hold(outcome.held, login.secret_values())
    if owner_holders is not None:
        _hold(outcome.held, sorted(owner_holders))
    ordered = [principal for principal in PRINCIPALS if principal in principals]
    for principal in ordered:
        login = logins.get(principal)
        session = RoleSession(base_url, session_factory(), timeout=timeout)
        try:
            facts = collect_principal(session, principal, login, table)
            outcome.principal_facts[principal] = facts
            if principal == ADMIN_PRINCIPAL and facts.logged_in and login is not None:
                users, site = collect_admin_facts(
                    session,
                    logins,
                    outcome.routed_teams,
                    owner_holders,
                    outcome.held,
                )
                outcome.user_facts = users
                outcome.site = site
        finally:
            if session.logged_in:
                session.logout()
        outcome.principals_run.append(principal)
    for principal in outcome.principals_run:
        evaluate_principal(outcome, principal, table)
    if ADMIN_PRINCIPAL in principals:
        evaluate_identity(outcome, table)
        evaluate_sm_holders(outcome, owner_holders is not None)
        evaluate_teams(outcome)
    else:
        for group in ("P-17 identity", "P-17 sm-holders", "P-17 teams"):
            _add_item(outcome, group, ADMIN_PRINCIPAL, SKIPPED, "sysmgr not selected")
    outcome.completed = True


def _group_status(items: list[ProbeItem]) -> tuple[str, tuple[str, ...]]:
    if not items or any(item.status == STATUS_FAIL for item in items):
        return STATUS_FAIL, ()
    open_items = [item for item in items if item.status in (INDETERMINATE, SKIPPED)]
    if open_items:
        missing = tuple(f"{item.status}: {item.name} ({item.detail})" for item in open_items)
        return STATUS_PARTIAL, missing
    return STATUS_PASS, ()


_IDENTITY_EXPECTED = (
    "D-05 has exactly the d05_roles_exact roles, sits in exactly the d05_teams_exact team and has "
    "no API key; Guest A and Guest B are portal-only Website Users with no extra role and no API "
    "key"
)
_HOLDERS_EXPECTED = "System Manager holders equal the owner's list (counts only)"
_TEAMS_EXPECTED = "every routed team has at least one active member"
_P17_LIMITATIONS = (
    "Single vantage; SPA shells answer 200 for every session, so app reach comes from "
    "frappe.apps.get_apps or a configured gate method (surface gates calibrated on Preview, see "
    "README)",
    "login/logout write native Activity Log and session rows; refused requests may leave "
    "AI Action Log audit rows",
    "names and counts only: usernames, passwords, cookies and response bodies are never recorded",
)


def build_records(
    outcome: RoleProbeOutcome, evidence_location: str, revision: str
) -> list[EvidenceRecord]:
    limitation_parts = list(_P17_LIMITATIONS)
    if outcome.skip_docker:
        limitation_parts.append(
            "--skip-docker was passed (backend container demo-site precheck skipped)"
        )
    limitations = "; ".join(limitation_parts)
    groups: list[tuple[str, str]] = [
        (f"P-17 apps:{principal}", "") for principal in outcome.principals_run
    ]
    groups.extend(
        [
            ("P-17 identity", _IDENTITY_EXPECTED),
            ("P-17 sm-holders", _HOLDERS_EXPECTED),
            ("P-17 teams", _TEAMS_EXPECTED),
        ]
    )
    records: list[EvidenceRecord] = []
    for group, fixed_expected in groups:
        items = [item for item in outcome.items if item.group == group]
        summary = "; ".join(f"{item.name}: {item.detail}" for item in items) or "no checks ran"
        if fixed_expected:
            expected = fixed_expected
        else:
            principal = group.removeprefix("P-17 apps:")
            asserted = outcome.observations.get(principal, {})
            expected = "; ".join(
                f"{skey}={view['expected'].upper()}"
                for skey, view in asserted.items()
                if view["expected"] != "skip"
            ) or "no assertions"
        status, missing = _group_status(items)
        if outcome.crash and status == STATUS_PASS:
            status = STATUS_PARTIAL
            missing = ("INDETERMINATE: the run crashed before all probes ran",)
        records.append(
            EvidenceRecord(
                element=group,
                requirement="Preflight P-17: Hub role probe matches the S3-4 matrix",
                method=(
                    "password-session HTTP probes (apps screen, routes, report scripts) + "
                    "System Manager read-back"
                ),
                tested_revision=revision,
                expected=expected,
                actual=summary,
                evidence_location=evidence_location,
                limitations=limitations,
                label=LABEL_LIVE,
                tier=TIER,
                status=status,
                missing=missing,
            )
        )
    return records


def p17_summary(records: Sequence[EvidenceRecord]) -> dict[str, Any]:
    """The P-17 result for the S2-9 preflight runner. Element names and counts only."""
    _passed, status = aggregate_status(records)
    return {
        "check": "P-17",
        "status": status,
        "failures": sorted(r.element for r in records if r.status == STATUS_FAIL),
        "partial": sorted(r.element for r in records if r.status == STATUS_PARTIAL),
        "counts": {
            "records": len(records),
            "pass": sum(1 for r in records if r.status == STATUS_PASS),
            "fail": sum(1 for r in records if r.status == STATUS_FAIL),
            "partial": sum(1 for r in records if r.status == STATUS_PARTIAL),
        },
    }


def plan_lines(principals: Sequence[str], table: Mapping[str, Any]) -> list[str]:
    lines = ["P-17 Hub role probe (read-only)", "  principals (environment variable NAMES only):"]
    for principal in principals:
        label = table["principals"][principal]["label"]
        if principal == "anonymous":
            names = "no login"
        else:
            user_var, password_var = login_var_names(principal)
            names = f"{user_var}, {password_var}"
        lines.append(f"    {principal}: {label} ({names})")
    lines.append("  surfaces:")
    for key, surface in table["surfaces"].items():
        if surface["kind"] == "app":
            gate = f", gate {surface['gate_method']}" if surface.get("gate_method") else ""
            lines.append(f"    {key}: {surface['route']}{gate}")
        else:
            lines.append(f"    {key}: report {surface['report']}")
    lines.extend(
        [
            "  sysmgr read-back (when sysmgr is selected): D-05, Guest A and Guest B user "
            "records; HD Team list and members; enabled System Manager holders; routed team "
            "members and HD Agent activity",
            f"  owner System Manager list: {SM_HOLDERS_VAR} (names are never printed)",
            "  no network in dry-run",
        ]
    )
    return lines


def main(
    argv: Sequence[str] | None = None,
    *,
    session_factory: SessionFactory | None = None,
    runner: Runner | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="Hub role and permission probe (preflight P-17).")
    parser.add_argument("--run-id", required=True, help="run namespace, e.g. p17-run")
    parser.add_argument("--base-url", default=None, help="override ACC_BASE_URL (Preview)")
    parser.add_argument(
        "--env-file", default=None, help="path to dotenv file (overrides ACC_ENV_FILE)"
    )
    parser.add_argument(
        "--expected", default=str(DEFAULT_EXPECTED), help="expectation table (JSON)"
    )
    parser.add_argument(
        "--council", action="append", default=[], help="council override KEY=true|false"
    )
    parser.add_argument(
        "--routed-team",
        action="append",
        default=[],
        help="replaces the table's routed teams (Front Desk is always checked)",
    )
    parser.add_argument(
        "--principal",
        action="append",
        choices=PRINCIPALS,
        default=[],
        help="principal to probe (default: all)",
    )
    parser.add_argument("--timeout", type=float, default=20.0, help="HTTP timeout in seconds")
    parser.add_argument(
        "--skip-docker", action="store_true", help="skip the backend demo-site precheck"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the plan; no network, no credentials"
    )
    args = parser.parse_args(argv)

    try:
        run_id = validate_run_id(args.run_id)
        table = load_expected(Path(args.expected))
        problems = validate_expected(table)
        if problems:
            raise ConfigError("; ".join(problems))
        council = parse_council_overrides(args.council, table["council_defaults"])
    except (ConfigError, EvidenceError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    principals = list(args.principal) or list(PRINCIPALS)
    routed = list(args.routed_team) or list(table["routed_teams"])

    if args.dry_run:
        print("\n".join(plan_lines(principals, table)))
        return 0

    try:
        env_path = args.env_file or os.environ.get(ENV_FILE_VAR)
        env_text = Path(env_path).read_text(encoding="utf-8") if env_path else None
        settings = load_driver_settings((), base_url=args.base_url, env_file=args.env_file)
        logins = load_probe_logins(os.environ, env_text, principals)
        owner_holders = load_owner_sm_holders(os.environ, env_text)
        run_dir = prepare_driver_run(settings, run_id, RECORD_FILES)
        if not args.skip_docker:
            require_demo_site(runner or default_runner, settings)
    except (ConfigError, EvidenceError, DockerRefused, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    outcome = RoleProbeOutcome(
        skip_docker=bool(args.skip_docker), council=council, routed_teams=routed
    )
    factory: SessionFactory = session_factory or cookie_session_transport

    def _run() -> None:
        try:
            run_role_probe(
                base_url=settings.base_url,
                logins=logins,
                table=table,
                principals=principals,
                owner_holders=owner_holders,
                session_factory=factory,
                timeout=float(args.timeout),
                outcome=outcome,
            )
        except Exception as exc:
            record_crash(outcome, exc)

    def _write() -> int:
        revision = settings.deployed_main_sha or "not recorded (set ACC_DEPLOYED_MAIN_SHA)"
        records = build_records(outcome, str(run_dir / RECORD_FILES[0]), revision)
        agg_passed, agg_status = aggregate_status(records)
        return write_driver_evidence(
            run_dir=run_dir,
            run_id=run_id,
            title=f"Role probe (P-17) run {run_id}",
            md_name=RECORD_FILES[0],
            json_name=RECORD_FILES[1],
            records=records,
            extra_json={
                "run_id": run_id,
                "skip_docker": outcome.skip_docker,
                "council": outcome.council,
                "routed_teams": outcome.routed_teams,
                "principals_run": outcome.principals_run,
                "expected_version": table["version"],
                "observations": outcome.observations,
                "p17": p17_summary(records),
                "completed": outcome.completed,
                "status": agg_status,
                "checks": [c.__dict__ for c in outcome.checks],
            },
            settings=settings,
            outcome=outcome,
            passed=bool(outcome.passed and agg_passed),
        )

    return run_then_write(outcome, _run, _write)


if __name__ == "__main__":
    raise SystemExit(main())
