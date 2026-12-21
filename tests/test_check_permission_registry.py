"""Tests for scripts/check_permission_registry.py (loaded by path; it is a standalone script)."""

import importlib.util
import json
import re
from pathlib import Path
from types import ModuleType

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "check_permission_registry.py"
CI_YML = REPO / ".github" / "workflows" / "ci.yml"
NEXT_JOB_RE = re.compile(r"\n  [a-z][a-z-]*:\n")
ALLOWED = frozenset({"Agent", "System Manager"})


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_permission_registry", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cpr = _load()


def _row(role: str) -> dict[str, object]:
    return {"role": role, "permlevel": 0, "read": 1, "write": 0, "create": 0, "delete": 0}


def _write_doctype(root: Path, name: str, doc: dict[str, object]) -> None:
    folder = root / "apps" / "ai_call_center" / "ai_call_center" / "doctype" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.json").write_text(json.dumps(doc), encoding="utf-8")


def _write_registry(root: Path, roles: list[str]) -> None:
    path = root / "scripts" / "permission_registry.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"allowed_roles": roles}), encoding="utf-8")


def test_repository_passes() -> None:
    """The real tree passes: every ACC DocType grant is allowlisted or a child table."""
    assert cpr.main(["check_permission_registry.py", str(REPO)]) == 0


def test_allowed_role_passes(tmp_path: Path) -> None:
    _write_registry(tmp_path, sorted(ALLOWED))
    _write_doctype(tmp_path, "ai_thing", {"doctype": "DocType", "permissions": [_row("Agent")]})
    assert cpr.check_tree(tmp_path, ALLOWED) == []


def test_missing_permissions_fails_with_fix(tmp_path: Path) -> None:
    _write_doctype(tmp_path, "ai_thing", {"doctype": "DocType", "permissions": []})
    violations = cpr.check_tree(tmp_path, ALLOWED)
    assert len(violations) == 1
    assert "no explicit permissions rows" in violations[0]
    assert "add a permissions row for an allowlisted role" in violations[0]


def test_child_table_without_permissions_is_exempt(tmp_path: Path) -> None:
    _write_doctype(tmp_path, "ai_child", {"doctype": "DocType", "istable": 1, "permissions": []})
    assert cpr.check_tree(tmp_path, ALLOWED) == []


def test_role_outside_registry_fails_with_fix(tmp_path: Path) -> None:
    # "All" is the broad role that lets any portal guest read a booking Event (L-21 pattern).
    _write_doctype(tmp_path, "ai_thing", {"doctype": "DocType", "permissions": [_row("All")]})
    violations = cpr.check_tree(tmp_path, ALLOWED)
    assert len(violations) == 1
    assert "grants role 'All'" in violations[0]
    assert "grant an allowlisted role instead" in violations[0]
    assert "owner approval" in violations[0]


def test_row_without_role_fails(tmp_path: Path) -> None:
    _write_doctype(tmp_path, "ai_thing", {"doctype": "DocType", "permissions": [{"read": 1}]})
    violations = cpr.check_tree(tmp_path, ALLOWED)
    assert len(violations) == 1
    assert "has no role" in violations[0]


def test_one_bad_row_among_good_rows_is_reported(tmp_path: Path) -> None:
    rows = [_row("Agent"), _row("Guest"), _row("System Manager")]
    _write_doctype(tmp_path, "ai_thing", {"doctype": "DocType", "permissions": rows})
    violations = cpr.check_tree(tmp_path, ALLOWED)
    assert len(violations) == 1
    assert "'Guest'" in violations[0]


def test_registry_file_drives_the_allowlist(tmp_path: Path) -> None:
    _write_registry(tmp_path, ["Agent"])
    assert cpr.load_allowed_roles(tmp_path / "scripts" / "permission_registry.json") == {"Agent"}


def test_ci_root_checks_runs_the_registry_check() -> None:
    """Removing the step from root-checks must fail this test (the same command runs on Main)."""
    text = CI_YML.read_text(encoding="utf-8")
    root_start = text.index("\n  root-checks:\n")
    next_job = NEXT_JOB_RE.search(text, root_start + 1)
    assert next_job is not None
    root_block = text[root_start : next_job.start()]
    assert root_block.count("run: uv run python scripts/check_permission_registry.py") == 1
