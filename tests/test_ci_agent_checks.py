"""Tests for scripts/ci_agent_checks.py (loaded by path; it is a standalone script)."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ci_agent_checks.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ci_agent_checks", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cac = _load()


def test_passes_visibly_when_agent_directory_is_absent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cac.main([str(tmp_path)]) == 0
    assert "no agent project on this ref" in capsys.readouterr().out


def test_passes_visibly_when_agent_directory_is_empty(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "agent").mkdir()
    assert cac.main([str(tmp_path)]) == 0
    assert "no agent project on this ref" in capsys.readouterr().out


def test_fails_when_agent_is_not_a_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "agent").write_text("not a dir", encoding="utf-8")
    assert cac.main([str(tmp_path)]) == 1
    assert "not a directory" in capsys.readouterr().err


def test_fails_when_agent_has_files_without_pyproject(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tests_dir = tmp_path / "agent" / "tests"
    tests_dir.mkdir(parents=True)
    (tests_dir / "test_placeholder.py").write_text("def test_x() -> None: pass\n", encoding="utf-8")
    assert cac.main([str(tmp_path)]) == 1
    assert "without agent/pyproject.toml" in capsys.readouterr().err


def test_fails_when_pyproject_exists_without_uv_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "pyproject.toml").write_text("[project]\nname = 'a'\n", encoding="utf-8")
    assert cac.main([str(tmp_path)]) == 1
    assert "without agent/uv.lock" in capsys.readouterr().err


def test_fails_when_uv_is_missing_for_agent_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "pyproject.toml").write_text("[project]\nname = 'a'\n", encoding="utf-8")
    (agent_dir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    assert cac.main([str(tmp_path)]) == 1
    assert "'uv' is required" in capsys.readouterr().err


def test_runs_all_agent_checks_in_order_when_project_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "pyproject.toml").write_text("[project]\nname = 'a'\n", encoding="utf-8")
    (agent_dir / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    calls: list[tuple[list[str], Path, str | None]] = []

    def fake_run(
        argv: list[str], *, cwd: Path, env: dict[str, str], check: bool
    ) -> subprocess.CompletedProcess[bytes]:
        assert not check
        calls.append((argv, cwd, env.get("UV_FROZEN")))
        return subprocess.CompletedProcess(args=argv, returncode=0)

    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/uv")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("UV_FROZEN", "1")

    assert cac.main([str(tmp_path)]) == 0
    assert calls == [
        (["/usr/bin/uv", "sync", "--locked", "--directory", "agent"], tmp_path, None),
        (["/usr/bin/uv", "run", "--directory", "agent", "ruff", "check", "."], tmp_path, "1"),
        (
            ["/usr/bin/uv", "run", "--directory", "agent", "ruff", "format", "--check", "."],
            tmp_path,
            "1",
        ),
        (["/usr/bin/uv", "run", "--directory", "agent", "mypy"], tmp_path, "1"),
        (["/usr/bin/uv", "run", "--directory", "agent", "pytest"], tmp_path, "1"),
    ]


@pytest.mark.parametrize("fail_index", [0, 1, 2, 3, 4])
def test_stops_and_fails_on_first_failing_agent_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_index: int
) -> None:
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "pyproject.toml").write_text("[project]\nname = 'a'\n", encoding="utf-8")
    (agent_dir / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    seen = 0

    def fake_run(
        argv: list[str], *, cwd: Path, env: dict[str, str], check: bool
    ) -> subprocess.CompletedProcess[bytes]:
        nonlocal seen
        rc = 2 if seen == fail_index else 0
        seen += 1
        return subprocess.CompletedProcess(args=argv, returncode=rc)

    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/uv")
    monkeypatch.setattr(subprocess, "run", fake_run)

    assert cac.main([str(tmp_path)]) == 2
    assert seen == fail_index + 1


def _cli(
    *args: str, cwd: Path, path_prefix: Path | None = None
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if path_prefix is not None:
        env["PATH"] = f"{path_prefix}{os.pathsep}{env.get('PATH', '')}"
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        [sys.executable, str(SCRIPT), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("explicit_root", [True, False])
def test_cli_reports_absent_agent_project_for_a_temporary_root(
    tmp_path: Path, explicit_root: bool
) -> None:
    # Independent of this checkout: a real agent/ project on the branch must not change it.
    # Without an argument the root is the working directory, as in the CI step.
    args = (str(tmp_path),) if explicit_root else ()
    proc = _cli(*args, cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "agent: no agent project on this ref"


FAKE_UV = """\
import json, os, sys
with open(os.environ["FAKE_UV_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps([sys.argv[1:], os.getcwd(), os.environ.get("UV_FROZEN")]) + "\\n")
fail_on = os.environ.get("FAKE_UV_FAIL_ON")
sys.exit(3 if fail_on and fail_on in sys.argv[1:] else 0)
"""


def _fake_uv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A fake `uv` executable (POSIX script or Windows .bat) that logs its calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    impl = bin_dir / "fake_uv.py"
    impl.write_text(FAKE_UV, encoding="utf-8")
    if os.name == "nt":
        (bin_dir / "uv.bat").write_text(
            f'@"{sys.executable}" "{impl}" %*\r\n@exit /b %ERRORLEVEL%\r\n', encoding="utf-8"
        )
    else:
        uv = bin_dir / "uv"
        uv.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{impl}" "$@"\n', encoding="utf-8")
        uv.chmod(0o755)
    log = tmp_path / "uv-calls.jsonl"
    monkeypatch.setenv("FAKE_UV_LOG", str(log))
    monkeypatch.setenv("UV_FROZEN", "1")
    return bin_dir, log


def _agent_project(root: Path) -> None:
    agent_dir = root / "agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "pyproject.toml").write_text("[project]\nname = 'a'\n", encoding="utf-8")
    (agent_dir / "uv.lock").write_text("version = 1\n", encoding="utf-8")


def test_cli_runs_every_agent_check_with_fake_uv_when_project_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir, log = _fake_uv(tmp_path, monkeypatch)
    root = tmp_path / "repo"
    _agent_project(root)
    proc = _cli(cwd=root, path_prefix=bin_dir)
    assert proc.returncode == 0, proc.stderr
    assert "no agent project on this ref" not in proc.stdout
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [argv for argv, _cwd, _frozen in calls] == [
        ["sync", "--locked", "--directory", "agent"],
        ["run", "--directory", "agent", "ruff", "check", "."],
        ["run", "--directory", "agent", "ruff", "format", "--check", "."],
        ["run", "--directory", "agent", "mypy"],
        ["run", "--directory", "agent", "pytest"],
    ]
    assert {Path(cwd).resolve() for _argv, cwd, _frozen in calls} == {root.resolve()}
    assert [frozen for _argv, _cwd, frozen in calls] == [None, "1", "1", "1", "1"]


def test_cli_fails_with_fake_uv_when_an_agent_check_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir, log = _fake_uv(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_UV_FAIL_ON", "mypy")
    root = tmp_path / "repo"
    _agent_project(root)
    proc = _cli(str(root), cwd=tmp_path, path_prefix=bin_dir)
    assert proc.returncode == 3
    calls = [json.loads(line)[0] for line in log.read_text(encoding="utf-8").splitlines()]
    assert calls[-1] == ["run", "--directory", "agent", "mypy"]
    assert ["run", "--directory", "agent", "pytest"] not in calls
