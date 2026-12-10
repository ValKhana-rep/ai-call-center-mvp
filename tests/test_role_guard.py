"""Security guard: protected ACC roles are never renamed or merged (``role_guard.py``).

Runs in the fast root suite with a stub ``frappe``; the guard imports Frappe only to raise.
"""

from __future__ import annotations

import ast
import importlib.util
import re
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
    # frappe.db.exists("Role", name): the stored name of a matching Role (case-insensitive).
    stored = {guard.normalize(role): role for role in guard.PROTECTED_ROLES}
    stored[guard.normalize("Unrelated Role")] = "Unrelated Role"

    def exists(doctype: str, name: str) -> str | None:
        return stored.get(guard.normalize(name)) if doctype == "Role" else None

    setattr(fake, "db", types.SimpleNamespace(exists=exists))  # noqa: B010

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


@pytest.mark.parametrize(
    "spelling", ["agent", "AGENT", " Agent ", "Agent	", "agent  manager", "AGENT MANAGER"]
)
def test_destination_case_and_whitespace_variants_are_refused(spelling: str) -> None:
    with pytest.raises(_Refused):
        _rename("Unrelated Role", spelling, merge=True)
    with pytest.raises(_Refused):
        _rename("Unrelated Role", spelling, merge=False)


@pytest.mark.parametrize("stored", PROTECTED)
def test_source_is_judged_by_the_stored_name_not_the_request_spelling(stored: str) -> None:
    # Frappe loads the document (doc.name is the stored name) whatever spelling the request used.
    for spelling in (stored.lower(), stored.upper(), f" {stored} "):
        with pytest.raises(_Refused):
            guard.before_role_rename(
                _Doc(stored), "before_rename", spelling, "Some Other Name", False
            )


def test_a_destination_that_resolves_to_a_protected_stored_name_is_refused() -> None:
    # An accent variant: the database matches the stored Role, so the guard follows its name.
    assert guard.normalize("Ágent") == "agent"
    with pytest.raises(_Refused):
        _rename("Unrelated Role", "Ágent", merge=True)


def test_variants_of_unrelated_roles_stay_allowed() -> None:
    for spelling in ("unrelated role", " Unrelated  Role ", "Agents", "Agent Managers"):
        assert (
            guard.before_role_rename(
                _Doc("Unrelated Role"), "before_rename", "Unrelated Role", spelling, False
            )
            is None
        )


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


def _read(module: str) -> str:
    return (PACKAGE / module).read_text(encoding="utf-8")


def _constant(module: str, name: str) -> str:
    """The string value of a module-level ``NAME = "value"`` constant. Text match: some app sources
    use syntax newer than the root suite's interpreter, so ``ast`` cannot parse them here."""
    match = re.search(rf'^{name}\s*=\s*"([^"]+)"', _read(module), flags=re.MULTILINE)
    assert match is not None, f"{module}:{name} not found"
    return match.group(1)


def test_protected_roles_match_the_app_sources_in_both_directions() -> None:
    ai_roles = {
        _constant("boundary.py", name)
        for name in ("AI_RECEPTIONIST", "AI_AUTOMATION", "AI_TRUSTED_RUNTIME")
    }
    nod_roles = {
        _constant("nod_access.py", "SUPERVISOR_ROLE"),
        _constant("nod_access.py", "MANAGER_ROLE"),
    }
    # The app's AI_ROLES is exactly these three constants (so they are the whole set).
    assert re.search(
        r"^AI_ROLES\s*=\s*frozenset\(\{AI_RECEPTIONIST, AI_AUTOMATION, AI_TRUSTED_RUNTIME\}\)",
        _read("boundary.py"),
        flags=re.MULTILINE,
    )
    # app -> guard: every role the app keys a permission decision on is protected.
    assert ai_roles <= guard.PROTECTED_ROLES
    assert nod_roles <= guard.PROTECTED_ROLES
    block = re.search(
        r"^ACC_ROLES\s*=\s*frozenset\(.*?^\)", _read("flow_guard.py"), re.MULTILINE | re.DOTALL
    )
    assert block is not None
    flow_literals = set(re.findall(r'"([^"]+)"', block.group(0)))
    assert flow_literals and flow_literals <= guard.PROTECTED_ROLES
    # guard -> app: the guarded service and Nod roles are exactly the roles the app defines.
    assert ai_roles == guard.AI_SERVICE_ROLES
    assert nod_roles == guard.NOD_ROLES
