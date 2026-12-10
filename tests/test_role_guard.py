"""Security guard: protected ACC roles are never renamed or merged (``role_guard.py``).

Runs in the fast root suite with a stub ``frappe``; the guard imports Frappe only to raise.
"""

from __future__ import annotations

import ast
import importlib.util
import sys
import types
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
PACKAGE = REPO / "apps" / "ai_call_center" / "ai_call_center"


class _Refused(Exception):
    pass


def _load_guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "role_guard_under_test", PACKAGE / "role_guard.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load_guard()


@pytest.fixture(autouse=True)
def _stub_frappe(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = types.ModuleType("frappe")

    def throw(msg: str, exc: type[Exception] = Exception) -> None:
        raise exc(msg)

    setattr(fake, "PermissionError", _Refused)  # noqa: B010 - stub module
    setattr(fake, "throw", throw)  # noqa: B010
    monkeypatch.setitem(sys.modules, "frappe", fake)


class _Doc:
    def __init__(self, name: str) -> None:
        self.name = name


def _rename(old: str, new: str, merge: bool) -> None:
    guard.before_role_rename(_Doc(old), "before_rename", old, new, merge)


PROTECTED = sorted(guard.PROTECTED_ROLES)


def test_protected_set_covers_ai_nod_and_desk_roles() -> None:
    for role in (
        "AI Receptionist",
        "AI Automation",
        "AI Trusted Runtime",
        "AI Team Supervisor",
        "AI Operations Manager",
        "Agent",
        "Agent Manager",
    ):
        assert role in guard.PROTECTED_ROLES
    assert "ACC Flow Pilot" not in guard.PROTECTED_ROLES


@pytest.mark.parametrize("role", PROTECTED)
def test_renaming_a_protected_role_is_refused(role: str) -> None:
    with pytest.raises(_Refused):
        _rename(role, "Some Other Name", merge=False)


@pytest.mark.parametrize("role", PROTECTED)
def test_renaming_to_a_protected_name_is_refused(role: str) -> None:
    with pytest.raises(_Refused):
        _rename("Unrelated Role", role, merge=False)


@pytest.mark.parametrize("target", PROTECTED)
def test_merging_into_a_protected_role_is_refused(target: str) -> None:
    # The bypass: merge an AI role (or any role) into Agent.
    with pytest.raises(_Refused):
        _rename("Unrelated Role", target, merge=True)
    with pytest.raises(_Refused):
        _rename("AI Receptionist", target, merge=True)


def test_merging_a_protected_role_into_an_unrelated_role_is_refused() -> None:
    with pytest.raises(_Refused):
        _rename("AI Receptionist", "Unrelated Role", merge=True)


def test_the_refusal_names_the_roles_only() -> None:
    with pytest.raises(_Refused) as excinfo:
        _rename("AI Receptionist", "Agent", merge=True)
    assert (
        str(excinfo.value)
        == "A protected role cannot be renamed or merged (AI Receptionist, Agent)."
    )


def test_renaming_or_merging_unrelated_roles_is_allowed() -> None:
    # Positive control: nothing protected on either side.
    assert (
        guard.before_role_rename(
            _Doc("Unrelated Role"), "before_rename", "Unrelated Role", "Renamed Role", False
        )
        is None
    )
    assert (
        guard.before_role_rename(
            _Doc("Unrelated Role"), "before_rename", "Unrelated Role", "Other Role", True
        )
        is None
    )
    assert guard.protected_names("Unrelated Role", "Renamed Role") == frozenset()


def test_keyword_arguments_are_honoured() -> None:
    with pytest.raises(_Refused):
        guard.before_role_rename(
            _Doc("Unrelated Role"), "before_rename", old="Unrelated Role", new="Agent", merge=True
        )


def test_hook_is_registered_for_the_role_doctype() -> None:
    tree = ast.parse((PACKAGE / "hooks.py").read_text(encoding="utf-8"))
    events: Any = None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "doc_events" for t in node.targets
        ):
            events = ast.literal_eval(node.value)
    assert events is not None
    assert events["Role"]["before_rename"] == "ai_call_center.role_guard.before_role_rename"
    # The existing Role handlers are still registered.
    assert events["Role"]["on_update"] == "ai_call_center.staff_sessions.on_role_change"


def test_protected_roles_match_the_app_sources() -> None:
    boundary = (PACKAGE / "boundary.py").read_text(encoding="utf-8")
    nod = (PACKAGE / "nod_access.py").read_text(encoding="utf-8")
    for role in guard.AI_SERVICE_ROLES:
        assert f'"{role}"' in boundary
    for role in guard.NOD_ROLES:
        assert f'"{role}"' in nod
