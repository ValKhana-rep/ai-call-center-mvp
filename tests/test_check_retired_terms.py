"""Tests for scripts/check_retired_terms.py (loaded by path; it is a standalone script)."""

import importlib.util
import shutil
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "check_retired_terms.py"
FIX = "one independent Opus exact-head review (AGENTS.md)"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_retired_terms", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


crt = _load()


def _repo(root: Path, files: dict[str, str | bytes]) -> Path:
    """Create ``files`` under ``root`` and track them in a fresh git repository."""
    git_path = shutil.which("git")
    assert git_path is not None, "git must be on PATH to run these tests"
    subprocess.run(  # noqa: S603 - argv list, no shell
        [git_path, "init", "-q"], cwd=root, check=True
    )
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
    subprocess.run(  # noqa: S603 - argv list, no shell
        [git_path, "add", "-A"], cwd=root, check=True
    )
    return root


def _run(root: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    code = crt.main(root)
    assert isinstance(code, int)
    return code, capsys.readouterr().out


def test_dual_review_gate_fails_and_names_the_fix(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path, {"docs/process.md": "Merge needs the dual-review gate.\n"})
    code, out = _run(root, capsys)
    assert code == 1
    assert f'docs/process.md:1: "dual-review" -> {FIX}' in out
    assert "1 retired term(s) or drive path(s)" in out


def test_templates_and_github_are_scanned(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(
        tmp_path,
        {
            "templates/ISSUE_TEMPLATE.md": "- [ ] independent dual-provider reviews\n",
            ".github/PULL_REQUEST_TEMPLATE.md": "Two-reviewer sign-off\n",
        },
    )
    code, out = _run(root, capsys)
    assert code == 1
    assert "templates/ISSUE_TEMPLATE.md:1:" in out
    assert ".github/PULL_REQUEST_TEMPLATE.md:1:" in out


def test_reviewer_letters_and_fallback_fail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(
        tmp_path,
        {
            "docs/review.md": "reviewer A approved; reviewer B asked for changes.\n"
            "fallback reviewer\n"
        },
    )
    code, out = _run(root, capsys)
    assert code == 1
    assert out.count(FIX) == 3


def test_local_drive_paths_fail_and_name_the_fix(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(
        tmp_path,
        {"docs/setup.md": "Run from E:\\acc-work\\x or C:/Users/me/y.\n"},
    )
    code, out = _run(root, capsys)
    assert code == 1
    assert "use a repo-relative path; never a local drive path" in out
    assert out.count("docs/setup.md:1:") == 2


def test_allowlisted_history_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _repo(
        tmp_path,
        {"CHANGELOG.md": "- Review round (reviewer B, dual-review gate) on 2026-12-03.\n"},
    )
    assert _run(root, capsys)[0] == 0


def test_urls_untracked_and_out_of_scope_files_are_ignored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(
        tmp_path,
        {
            "docs/links.md": "See https://example.com/a and wss://host/x for the gate.\n",
            "src/app.py": "# dual-review and E:\\path\n",
            "docs/binary.md": b"\x00dual-review\n",
        },
    )
    (root / "docs" / "untracked.md").write_text("dual-review\n", encoding="utf-8")
    code, out = _run(root, capsys)
    assert code == 0, out


def test_only_scans_named_tracked_paths(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _repo(
        tmp_path,
        {"docs/bad.md": "dual-review\n", "docs/good.md": "one independent review\n"},
    )
    assert crt.main(root, only=["docs/good.md"]) == 0
    assert crt.main(root, only=["docs/bad.md"]) == 1
    capsys.readouterr()
    assert crt.main(root, only=["docs/missing.md"]) == 2
    assert "not tracked: docs/missing.md" in capsys.readouterr().out


def test_repository_passes_the_check(capsys: pytest.CaptureFixture[str]) -> None:
    code, out = _run(REPO, capsys)
    assert code == 0, out
