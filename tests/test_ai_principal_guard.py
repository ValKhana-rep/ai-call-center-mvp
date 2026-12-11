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
import unicodedata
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


def test_has_role_hooks_are_registered() -> None:
    # A direct Has Role REST write skips User.validate, so the row has its own
    # before_insert and validate hooks.
    hooks_src = (PACKAGE / "hooks.py").read_text(encoding="utf-8")
    row_hook = "ai_call_center.ai_principal_guard.refuse_staff_role_on_ai_principal_row"
    start = hooks_src.index('"Has Role": {')
    block = hooks_src[start : hooks_src.index('"User Permission": {', start)]
    assert f'"before_insert": "{row_hook}"' in block
    assert f'"validate": "{row_hook}"' in block


class _Doc(dict[str, Any]):
    __getattr__ = dict.get

    def __setattr__(self, key: str, value: Any) -> None:
        self[key] = value

    def is_new(self) -> bool:
        return self.get("name") is None


class _Refused(Exception):
    pass


def _collate(value: Any) -> str:
    """Stand-in for ``utf8mb4_unicode_ci``: case, accents, width, ignorables, trailing pad."""
    text = unicodedata.normalize("NFKD", str(value))
    text = "".join(
        c for c in text if not unicodedata.combining(c) and unicodedata.category(c) != "Cf"
    )
    return text.casefold().rstrip(" ")


_DOCTYPES = ("User", "Role Profile", "Has Role")


def _fake_db_get_value(users: tuple[str, ...], log: list[str]) -> Any:
    def get_value(doctype: str, name: Any, field: str, for_update: bool = False) -> str | None:
        if doctype == "DocType":
            return next((d for d in _DOCTYPES if _collate(d) == _collate(name)), None)
        if doctype == "DocField":
            assert name["parent"] == "User"
            return "roles" if _collate(name["fieldname"]) == "roles" else None
        log.append(f"lock:{name}" if for_update else f"read:{name}")
        return next((u for u in users if _collate(u) == _collate(name)), None)

    return get_value


def _run_row_hook(
    monkeypatch: pytest.MonkeyPatch,
    stored: list[tuple[str, str]],
    doc: dict[str, Any],
    users: tuple[str, ...] = ("u", "Administrator"),
) -> tuple[str | None, _Doc, list[str]]:
    """Run the Has Role row hook against a fake ``frappe``.

    ``db.get_value`` resolves a user, DocType and field the way the collation does (``_collate``).
    ``db.sql`` returns ``stored``.
    Returns (refusal, the document after the hook, call log)."""
    import sys
    import types

    log: list[str] = []

    def throw(message: str, exc: type[Exception] = Exception) -> None:
        raise exc(message)

    get_value = _fake_db_get_value(users, log)

    def sql(query: str, values: Any = None) -> list[tuple[str, str]]:
        assert "FOR UPDATE" in query, "the stored roles must be a current (locking) read"
        log.append(f"rows:{values[0]}")
        return list(stored)

    fake = types.ModuleType("frappe")
    fake.PermissionError = _Refused  # type: ignore[attr-defined]
    fake.throw = throw  # type: ignore[attr-defined]
    fake.db = types.SimpleNamespace(get_value=get_value, sql=sql)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "frappe", fake)
    row = _Doc(doc)
    try:
        guard.refuse_staff_role_on_ai_principal_row(row)
    except _Refused as exc:
        return str(exc), row, log
    return None, row, log


_U = {"parent": "u", "parenttype": "User", "parentfield": "roles"}


@pytest.mark.parametrize(
    ("stored", "doc", "refused"),
    [
        # insert: an AI principal given a desk role, and a desk holder given an AI role
        ([("r1", "AI Receptionist")], {**_U, "role": STAFF}, True),
        ([("r1", MANAGER)], {**_U, "role": "AI Automation"}, True),
        # insert: unrelated roles, and a role the user already holds
        ([("r1", "AI Receptionist")], {**_U, "role": "Sales User"}, False),
        ([("r1", STAFF)], {**_U, "role": "Sales User"}, False),
        ([("r1", MANAGER)], {**_U, "role": MANAGER}, False),
        # update: the stored row is re-pointed at a desk role (the PUT bypass), or left as it is
        (
            [("r1", "AI Receptionist"), ("r2", "Sales User")],
            {**_U, "name": "r2", "role": STAFF},
            True,
        ),
        (
            [("r1", "AI Receptionist"), ("r2", "Sales User")],
            {**_U, "name": "r2", "role": "Sales User"},
            False,
        ),
        # legacy user with both roles: re-saving a row without changing it is not refused
        ([("r1", "AI Receptionist"), ("r2", STAFF)], {**_U, "name": "r2", "role": STAFF}, False),
        # other parents and Administrator are skipped
        (
            [("r1", "AI Receptionist")],
            {"parent": "u", "parenttype": "Role Profile", "role": STAFF},
            False,
        ),
        ([("r1", "AI Receptionist")], {**_U, "parent": "Administrator", "role": STAFF}, False),
        # variant-case or padded metadata is the same row for the database: still refused
        ([("r1", "AI Receptionist")], {**_U, "parenttype": "\u00dcser", "role": STAFF}, True),
        (
            [("r1", "AI Receptionist")],
            {**_U, "parenttype": "\uff35\uff53\uff45\uff52", "role": STAFF},
            True,
        ),
        ([("r1", "AI Receptionist")], {**_U, "parenttype": "Us\u00ader", "role": MANAGER}, True),
        ([("r1", MANAGER)], {**_U, "parenttype": "U\u200bser", "role": "AI Automation"}, True),
        ([("r1", "AI Receptionist")], {**_U, "parentfield": "R\u00f4les", "role": STAFF}, True),
        (
            [("r1", "AI Receptionist")],
            {**_U, "parenttype": "\u00dcser", "role": "Sales User"},
            False,
        ),
        ([("r1", "AI Receptionist")], {**_U, "parenttype": "user", "role": STAFF}, True),
        (
            [("r1", "AI Receptionist")],
            {**_U, "parenttype": "USER ", "parentfield": "Roles", "role": STAFF},
            True,
        ),
        (
            [("r1", "AI Receptionist")],
            {**_U, "parenttype": "uSeR", "parentfield": "", "role": MANAGER},
            True,
        ),
        ([("r1", MANAGER)], {**_U, "parenttype": "uSER", "role": "AI Trusted Runtime"}, True),
        # the parent is resolved by its stored name, so a differently cased parent is the same user
        ([("r1", "AI Receptionist")], {**_U, "parent": "U", "role": STAFF}, True),
        ([("r1", "AI Receptionist")], {**_U, "parent": "ADMINISTRATOR", "role": STAFF}, False),
        # positive controls on a variant row: a harmless role is accepted
        ([("r1", "AI Receptionist")], {**_U, "parenttype": "USER", "role": "Sales User"}, False),
        # a User parent in some other table is ambiguous: refused with its own message
        (
            [("r1", "AI Receptionist")],
            {**_U, "parentfield": "block_modules", "role": "Sales User"},
            True,
        ),
    ],
)
def test_has_role_row_hook_applies_the_same_rule(
    monkeypatch: pytest.MonkeyPatch,
    stored: list[tuple[str, str]],
    doc: dict[str, Any],
    refused: bool,
) -> None:
    refusal, _row, _log = _run_row_hook(monkeypatch, stored, doc)
    assert (refusal is not None) is refused


def test_has_role_row_hook_refuses_with_the_guard_message(monkeypatch: pytest.MonkeyPatch) -> None:
    message, _row, _log = _run_row_hook(
        monkeypatch, [("r1", "AI Receptionist")], {**_U, "role": STAFF}
    )
    assert message is not None and "An AI principal cannot also hold a staff role" in message


@pytest.mark.parametrize(
    "parenttype",
    ["user", "USER", "User ", "uSeR  ", "\u00dcser", "\uff35\uff53\uff45\uff52", "Us\u00ader"],
)
def test_has_role_row_hook_canonicalises_matching_metadata(
    monkeypatch: pytest.MonkeyPatch, parenttype: str
) -> None:
    message, row, _log = _run_row_hook(
        monkeypatch,
        [("r1", "AI Receptionist")],
        {
            **_U,
            "parent": "U",
            "parenttype": parenttype,
            "parentfield": "ROLES",
            "role": "Sales User",
        },
    )
    assert message is None
    assert (row["parenttype"], row["parentfield"], row["parent"]) == ("User", "roles", "u")


def test_has_role_row_hook_refuses_an_orphan_user_row(monkeypatch: pytest.MonkeyPatch) -> None:
    message, _row, log = _run_row_hook(
        monkeypatch, [], {**_U, "parent": "ghost", "role": "Sales User"}
    )
    assert message is not None and "existing user" in message
    assert log == ["lock:ghost"]


def test_has_role_row_hook_leaves_other_parents_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    message, row, log = _run_row_hook(
        monkeypatch,
        [],
        {"parent": "rp", "parenttype": "Role Profile", "parentfield": "roles", "role": STAFF},
    )
    assert message is None and log == []
    assert (row["parenttype"], row["parentfield"], row["parent"]) == ("Role Profile", "roles", "rp")


def test_has_role_row_hook_locks_the_user_before_it_reads_the_roles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _message, _row, log = _run_row_hook(
        monkeypatch, [("r1", "AI Receptionist")], {**_U, "role": "Sales User"}
    )
    assert log == ["lock:u", "rows:u"]
    # writes to a different user lock a different row and never the first one
    _message, _row, log = _run_row_hook(
        monkeypatch, [], {**_U, "parent": "v", "role": "Sales User"}, users=("u", "v")
    )
    assert log == ["lock:v", "rows:v"]


@pytest.mark.parametrize(
    "module", ["staff_sessions.py", "booking_guard.py"], ids=["staff-sessions", "booking-guard"]
)
def test_role_change_side_effects_classify_rows_with_the_shared_matcher(module: str) -> None:
    source = (PACKAGE / module).read_text(encoding="utf-8")
    assert "is_user_role_row" in source
    assert 'get("parenttype") == "User"' not in source
    assert 'get("parenttype") != "User"' not in source


def test_row_matcher_asks_the_database(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types

    fake = types.ModuleType("frappe")
    log: list[str] = []
    fake.db = types.SimpleNamespace(get_value=_fake_db_get_value((), log))  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "frappe", fake)
    for value in (
        "User",
        "user",
        "USER",
        "User  ",
        "\u00dcser",
        "\uff35\uff53\uff45\uff52",
        "Us\u00ader",
    ):
        assert guard.is_user_role_row({"parenttype": value}), value
    for other in ("Role Profile", "Users", " User", "", None):
        assert not guard.is_user_role_row({"parenttype": other}), other
    # the exact strings never reach the database
    fake.db = types.SimpleNamespace(get_value=lambda *a, **k: pytest.fail("queried"))  # type: ignore[attr-defined]
    assert guard.is_user_role_row({"parenttype": "User"})
    assert guard.resolve_roles_field("roles") == "roles"
