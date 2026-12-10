"""Security guard: an AI principal is never given a staff or manager desk role.

The Frappe-side checks run in ``ai_call_center/tests/test_ai_principal_guard.py`` (Frappe CI
shards). These root tests assert the same rules against the pure functions in
``ai_principal_guard.py``, and against the hook the app ships, so a drift fails in the fast suite.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import re
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
PACKAGE = REPO / "apps" / "ai_call_center" / "ai_call_center"
SEED = PACKAGE / "seed"


def _load_guard() -> ModuleType:
    path = PACKAGE / "ai_principal_guard.py"
    spec = importlib.util.spec_from_file_location("ai_principal_guard_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load_guard()

STAFF = guard.STAFF_ROLE
MANAGER = guard.MANAGER_ROLE
FLOW_PILOT = "ACC Flow Pilot"


def _json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("role", sorted(guard.AI_PRINCIPAL_ROLES))
@pytest.mark.parametrize("desk", sorted(guard.DESK_ROLES))
def test_adding_a_desk_role_to_an_ai_principal_conflicts(role: str, desk: str) -> None:
    assert guard.staff_role_conflict([role, desk], [role]) == {desk}
    assert guard.staff_role_conflict([role, desk], []) == {desk}  # a new user
    assert guard.staff_role_conflict([role, desk], [desk]) == {desk}  # adding the AI role to staff


def test_unchanged_or_unrelated_roles_never_conflict() -> None:
    assert (
        guard.staff_role_conflict([MANAGER, "AI Receptionist"], [MANAGER, "AI Receptionist"])
        == frozenset()
    )
    assert (
        guard.staff_role_conflict(["AI Receptionist", "Sales User"], ["AI Receptionist"])
        == frozenset()
    )
    assert guard.staff_role_conflict([STAFF, MANAGER], [STAFF]) == frozenset()
    # Human Nod role holders are not AI principals.
    assert guard.staff_role_conflict(["AI Team Supervisor", STAFF], []) == frozenset()
    assert guard.staff_role_conflict(["AI Operations Manager", MANAGER], []) == frozenset()


def test_flow_pilot_role_is_not_guarded() -> None:
    assert FLOW_PILOT not in guard.DESK_ROLES
    assert (
        guard.staff_role_conflict(["AI Receptionist", FLOW_PILOT], ["AI Receptionist"])
        == frozenset()
    )


def test_ai_principal_roles_are_exactly_the_boundary_roles() -> None:
    # boundary.py uses syntax this interpreter cannot parse, so read the constants textually.
    source = (PACKAGE / "boundary.py").read_text(encoding="utf-8")
    found = {
        name: re.search(rf'^{name} = "([^"]+)"', source, re.MULTILINE)
        for name in ("AI_RECEPTIONIST", "AI_AUTOMATION", "AI_TRUSTED_RUNTIME")
    }
    expected = {m.group(1) for m in found.values() if m}
    assert len(expected) == 3
    assert "AI_ROLES = frozenset({AI_RECEPTIONIST, AI_AUTOMATION, AI_TRUSTED_RUNTIME})" in source
    assert expected == guard.AI_PRINCIPAL_ROLES


def test_guard_module_does_not_import_frappe_at_module_level() -> None:
    tree = ast.parse((PACKAGE / "ai_principal_guard.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Import):
            assert all(alias.name.split(".")[0] != "frappe" for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] != "frappe"


def test_guard_never_edits_roles_or_block_modules() -> None:
    # Read the code, not the docstring: no attribute access to block_modules, no mutating call.
    tree = ast.parse((PACKAGE / "ai_principal_guard.py").read_text(encoding="utf-8"))
    attrs = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert "block_modules" not in attrs
    assert not attrs & {"append", "remove", "insert", "extend", "pop", "save", "set_value"}


def test_user_validate_hook_is_registered() -> None:
    hooks_src = (PACKAGE / "hooks.py").read_text(encoding="utf-8")
    assert (
        '"validate": "ai_call_center.ai_principal_guard.refuse_staff_role_on_ai_principal"'
        in hooks_src
    )


def test_seeded_ai_principals_hold_no_staff_role() -> None:
    users = [row for row in _json(SEED / "02_user.json") if row.get("doctype") == "User"]
    ai_users = 0
    for user in users:
        roles = {row["role"] for row in user.get("roles", [])}
        if roles & guard.AI_PRINCIPAL_ROLES:
            ai_users += 1
            assert not roles & guard.DESK_ROLES, user["name"]
    # The receptionist and trusted runtime principals; the MIS manager is human.
    assert ai_users >= 2
