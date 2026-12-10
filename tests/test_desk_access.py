"""Unified Frappe desktop (D13): role visibility, checked without a bench.

The Frappe-side checks run in ``apps/ai_call_center/ai_call_center/tests/test_desk_visibility.py``
(Frappe CI shards). These root tests assert the same rules against the pure role table in
``desk_access.py``, and against the JSON and hook the app ships, so a drift fails in the fast suite.
"""

from __future__ import annotations

import ast
import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
PACKAGE = REPO / "apps" / "ai_call_center" / "ai_call_center"
MODULE_DIR = PACKAGE / "ai_call_center"
SEED = PACKAGE / "seed"


def _load_desk_access() -> ModuleType:
    path = PACKAGE / "desk_access.py"
    spec = importlib.util.spec_from_file_location("desk_access_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


da = _load_desk_access()

STAFF = da.STAFF_ROLE
MANAGER = da.MANAGER_ROLE
PILOT = da.FLOW_PILOT_ROLE
CALL = da.CALL_CENTER_WORKSPACE
MGMT = da.MANAGEMENT_WORKSPACE
FLOW = da.FLOW_WORKSPACE


def _scrub(name: str) -> str:
    return name.lower().replace(" ", "_")


def _json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _workspace(name: str) -> dict[str, Any]:
    workspace: dict[str, Any] = _json(
        MODULE_DIR / "workspace" / _scrub(name) / f"{_scrub(name)}.json"
    )
    return workspace


def _seed_role_names() -> dict[str, dict[str, Any]]:
    return {row["name"]: row for row in _json(SEED / "01_role.json")}


# --- the role table ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("roles", "expected"),
    [
        ([], set()),
        (["Sales User"], set()),
        ([STAFF], {CALL}),
        ([MANAGER], {CALL, MGMT}),
        ([PILOT], {FLOW}),
        ([STAFF, PILOT], {CALL, FLOW}),
        ([MANAGER, PILOT], {CALL, MGMT, FLOW}),
    ],
)
def test_staff_manager_and_pilot_see_their_workspaces(roles: list[str], expected: set[str]) -> None:
    assert da.visible_workspaces(roles) == frozenset(expected)


@pytest.mark.parametrize(
    "roles",
    [
        ["AI Receptionist", STAFF],
        ["AI Trusted Runtime", MANAGER, PILOT],
        ["AI Automation", STAFF],
        ["AI Team Supervisor", MANAGER],
        ["AI Operations Manager", MANAGER, PILOT],
    ],
)
def test_ai_principals_see_nothing_even_with_a_staff_role(roles: list[str]) -> None:
    assert da.visible_workspaces(roles) == frozenset()
    assert da.apps_screen_visible(roles) is False


def test_apps_screen_tile_follows_the_workspace_rule() -> None:
    assert da.apps_screen_visible([]) is False
    assert da.apps_screen_visible([STAFF]) is True
    assert da.apps_screen_visible([PILOT]) is True


def test_module_does_not_import_frappe_at_module_level() -> None:
    tree = ast.parse((PACKAGE / "desk_access.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Import):
            assert all(alias.name.split(".")[0] != "frappe" for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] != "frappe"


def test_every_workspace_role_exists() -> None:
    helpdesk_roles = {STAFF, MANAGER}  # defined by Helpdesk, not by this app
    seeded = _seed_role_names()
    for name, allowed in da.WORKSPACE_ROLES.items():
        for role in allowed:
            assert role in helpdesk_roles or role in seeded, f"{name} names undefined role {role!r}"


def test_flow_pilot_role_is_seeded_as_a_desk_role() -> None:
    row = _seed_role_names()[PILOT]
    assert row["is_custom"] == 1
    assert row["disabled"] == 0
    assert row["desk_access"] == 1


# --- the shipped Workspaces ---------------------------------------------------------------------


@pytest.mark.parametrize("name", [CALL, MGMT, FLOW])
def test_shipped_workspace_matches_the_role_table(name: str) -> None:
    doc = _workspace(name)
    assert doc["doctype"] == "Workspace"
    assert doc["name"] == doc["label"] == doc["title"] == name
    assert doc["module"] == "AI Call Center"
    assert doc["public"] == 0
    assert doc["standard"] == 1
    assert doc["type"] == "Workspace"
    assert {row["role"] for row in doc["roles"]} == set(da.WORKSPACE_ROLES[name])


def test_shipped_workspace_shortcuts_are_the_intended_targets() -> None:
    expected = {
        CALL: {
            ("URL", "/ai-call-center/join"),
            ("DocType", "TP Call Log"),
            ("DocType", "HD Ticket"),
        },
        MGMT: {
            ("URL", "/insights"),
            ("DocType", "AI Management Proposal"),
            ("DocType", "AI Action Log"),
        },
        FLOW: {("URL", "/flow")},
    }
    for name, targets in expected.items():
        doc = _workspace(name)
        got = set()
        for row in doc["shortcuts"]:
            got.add((row["type"], row["url"] if row["type"] == "URL" else row["link_to"]))
        assert got == targets, name


def test_workspace_content_blocks_name_only_existing_shortcuts() -> None:
    for name in (CALL, MGMT, FLOW):
        doc = _workspace(name)
        labels = {row["label"] for row in doc["shortcuts"]}
        blocks = json.loads(doc["content"])
        for block in blocks:
            if block["type"] == "shortcut":
                assert block["data"]["shortcut_name"] in labels, name


# --- the shipped Dock and the apps-screen hook ----------------------------------------------------


def test_shipped_dock_lists_exactly_the_three_workspaces() -> None:
    dock = _json(PACKAGE / "dock" / "ai_call_center" / "ai_call_center.json")
    assert dock["doctype"] == "Dock"
    assert dock["app"] == "ai_call_center"
    assert dock["name"] == "ai_call_center"
    assert dock["standard"] == 1
    items = dock["items"]
    assert {item["link_type"] for item in items} == {"Workspace"}
    assert {item["link_to"] for item in items} == set(da.WORKSPACE_ROLES)
    assert len(items) == len(da.WORKSPACE_ROLES)


def _hook_value(name: str) -> Any:
    tree = ast.parse((PACKAGE / "hooks.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"hooks.py defines no {name}")


def test_apps_screen_hook_points_at_the_visibility_function() -> None:
    entries = _hook_value("add_to_apps_screen")
    assert isinstance(entries, list) and len(entries) == 1
    entry = entries[0]
    assert entry["name"] == "ai_call_center"
    assert entry["title"] == "Call Center"
    assert entry["route"] == da.APPS_SCREEN_ROUTE == "/app/" + _scrub(CALL).replace("_", "-")
    assert entry["has_permission"] == "ai_call_center.desk_access.has_call_center_access"
    assert entry["logo"].startswith("/assets/ai_call_center/")
    assert hasattr(da, "has_call_center_access")
    assert (PACKAGE / "public" / "images" / "acc-call-center.svg").is_file()


# --- the seed: AI principals never hold a staff role ----------------------------------------------


def test_seeded_ai_principals_hold_no_staff_role() -> None:
    users = [row for row in _json(SEED / "02_user.json") if row.get("doctype") == "User"]
    ai_users = 0
    for user in users:
        roles = {row["role"] for row in user.get("roles", [])}
        if roles & da.AI_PRINCIPAL_ROLES:
            ai_users += 1
            assert not roles & {STAFF, MANAGER, PILOT}, user["name"]
    assert ai_users >= 3  # the receptionist, trusted runtime and MIS principals are seeded


# --- the server-side deny: AI principals get the ACC module blocked ---------------------------


class _Row:
    def __init__(self, **values: str) -> None:
        self.__dict__.update(values)


class _FakeUser:
    def __init__(self, name: str, roles: list[str], blocked: list[str] | None = None) -> None:
        self.name = name
        self.rows: dict[str, list[Any]] = {
            "roles": [_Row(role=r) for r in roles],
            "block_modules": [_Row(module=m) for m in blocked or []],
        }

    def get(self, field: str) -> list[Any]:
        return self.rows[field]

    def append(self, field: str, values: dict[str, str]) -> None:
        self.rows[field].append(_Row(**values))


def _block(user: _FakeUser, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    import sys

    fake = ModuleType("ai_call_center.boundary")
    fake.AI_ROLES = frozenset({"AI Receptionist", "AI Automation", "AI Trusted Runtime"})  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ai_call_center.boundary", fake)
    da.block_acc_module_for_ai_principals(user)
    return [row.module for row in user.get("block_modules")]


@pytest.mark.parametrize("role", sorted(da.AI_PRINCIPAL_ROLES))
def test_ai_principal_gets_the_acc_module_blocked_even_with_a_staff_role(
    role: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _FakeUser("ai@example.test", [role, STAFF, MANAGER])
    assert _block(user, monkeypatch) == [da.ACC_MODULE]


def test_block_is_added_once_and_never_for_staff_or_administrator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _block(
        _FakeUser("a@example.test", ["AI Receptionist"], [da.ACC_MODULE]), monkeypatch
    ) == [da.ACC_MODULE]
    assert _block(_FakeUser("s@example.test", [STAFF, MANAGER]), monkeypatch) == []
    assert _block(_FakeUser("Administrator", ["AI Receptionist"]), monkeypatch) == []


def test_user_validate_hook_and_patch_are_registered() -> None:
    hooks_src = (PACKAGE / "hooks.py").read_text(encoding="utf-8")
    assert (
        '"validate": "ai_call_center.desk_access.block_acc_module_for_ai_principals"' in hooks_src
    )
    patches = (PACKAGE / "patches.txt").read_text(encoding="utf-8")
    assert "ai_call_center.patches.v0_1.block_acc_module_for_ai_principals" in patches
    assert (PACKAGE / "patches" / "v0_1" / "block_acc_module_for_ai_principals.py").is_file()
