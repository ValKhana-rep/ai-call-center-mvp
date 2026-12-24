"""Tests for scripts/ci_agent_checks.py (loaded by path; it is a standalone script)."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ci_agent_checks.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ci_agent_checks", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their own module up there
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


def test_fails_and_runs_nothing_more_when_sync_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir, log = _fake_uv(tmp_path, monkeypatch, fail_on="sync")
    root = tmp_path / "repo"
    _agent_project(root)
    proc = _cli(cwd=root, path_prefix=bin_dir)
    assert proc.returncode == 3
    assert [argv for argv, _cwd, _frozen in _calls(log)] == [
        ["sync", "--locked", "--directory", "agent"]
    ]


@pytest.mark.parametrize("fail_on", ["check", "format", "mypy"])
def test_a_failing_static_check_is_red_and_does_not_hide_the_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_on: str
) -> None:
    proc, log = _run_fake(tmp_path, monkeypatch, fail_on=fail_on)
    assert proc.returncode == 3, proc.stderr
    parts = _part_files(log)
    assert sorted(f for part in parts for f in part) == sorted(FILES)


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


# One file per line of the fake collection, as `pytest --collect-only -q` prints it.
FILES = {
    "tests/test_a.py": 5,
    "tests/test_b.py": 4,
    "tests/test_c.py": 3,
    "tests/test_d.py": 2,
    "tests/test_e.py": 1,
    "tests/sub/test_f.py": 2,
}

# The fake `uv`: logs every call, plays the static checks, the collection and the pytest parts.
# FAKE_SPEC (JSON): files, fail_on, collect_rc, collect_out, modes (file -> what its part does).
FAKE_UV = """\
import json, os, signal, subprocess, sys, time
from pathlib import Path

args = sys.argv[1:]
spec = json.loads(os.environ["FAKE_SPEC"])
with open(os.environ["FAKE_UV_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps([args, os.getcwd(), os.environ.get("UV_FROZEN")]) + "\\n")
if spec["fail_on"] and spec["fail_on"] in args:
    sys.exit(3)
if "pytest" not in args:
    sys.exit(0)
if "--collect-only" in args:
    out = spec["collect_out"]
    if out is None:
        out = "".join(f"{name}: {n}\\n" for name, n in spec["files"].items())
        out += "\\n=== warnings summary ===\\nsome warning\\n"
    sys.stdout.write(out)
    sys.exit(spec["collect_rc"])

files = [a for a in args if a.endswith(".py")]
report = next(a.split("=", 1)[1] for a in args if a.startswith("--junitxml="))
modes = {spec["modes"][f] for f in files if f in spec["modes"]}
marks = Path(os.environ["FAKE_UV_LOG"]).parent
if "barrier" in set(spec["modes"].values()):
    # Passes only when four parts run at the same time.
    (marks / f"started-{os.getpid()}").touch()
    deadline = time.monotonic() + 30
    while len(list(marks.glob("started-*"))) < 4:
        if time.monotonic() > deadline:
            sys.exit(9)
        time.sleep(0.02)
if "hang" in set(spec["modes"].values()):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    print("MARKER-output-before-hang", flush=True)
    (marks / f"pids-{os.getpid()}").write_text(f"{os.getpid()} {child.pid}")
    time.sleep(120)
if "slow" in modes:
    time.sleep(1)
    (marks / "slow-finished").touch()
for name in files:
    print(f"ran {name}")
if "signal" in modes:
    sys.stdout.flush()
    os.kill(os.getpid(), signal.SIGKILL)
if "noreport" in modes:
    sys.exit(0)
if "broken" in modes:
    Path(report).write_text("<testsuites><testsuite>", encoding="utf-8")
    sys.exit(0)
cases = []
for name in files:
    n = spec["files"][name]
    n += {"short": -1, "extra": 1}.get(spec["modes"].get(name), 0)
    cls = name[:-3].replace("/", ".")
    for i in range(n):
        body = "<skipped/>" if i == 0 else ""
        # Every other case sits in a test class: its classname has one more part.
        owner = f"{cls}.TestGroup" if i % 2 else cls
        cases.append(f'<testcase classname="{owner}" name="t{i}">{body}</testcase>')
if "empty" in modes:
    cases = []
if "stray" in modes:
    cases.append('<testcase classname="tests.test_stray" name="t"/>')
Path(report).write_text(
    "<testsuites><testsuite>" + "".join(cases) + "</testsuite></testsuites>", encoding="utf-8"
)
if "fail" in modes:
    print("FAILED tests/x.py::test_y - MARKER-failure")
    sys.exit(1)
sys.exit(0)
"""


def _fake_uv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    files: dict[str, int] | None = None,
    fail_on: str | None = None,
    collect_rc: int = 0,
    collect_out: str | None = None,
    modes: dict[str, str] | None = None,
) -> tuple[Path, Path]:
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
    spec = {
        "files": FILES if files is None else files,
        "fail_on": fail_on,
        "collect_rc": collect_rc,
        "collect_out": collect_out,
        "modes": modes or {},
    }
    monkeypatch.setenv("FAKE_SPEC", json.dumps(spec))
    return bin_dir, log


def _agent_project(root: Path) -> None:
    agent_dir = root / "agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "pyproject.toml").write_text("[project]\nname = 'a'\n", encoding="utf-8")
    (agent_dir / "uv.lock").write_text("version = 1\n", encoding="utf-8")


def _calls(log: Path) -> list[tuple[list[str], str, str | None]]:
    return [tuple(json.loads(line)) for line in log.read_text(encoding="utf-8").splitlines()]


def _part_files(log: Path) -> list[list[str]]:
    """The test files each pytest part was given (the collection call is not a part)."""
    return [
        [a for a in argv if a.endswith(".py")]
        for argv, _cwd, _frozen in _calls(log)
        if "pytest" in argv and "--collect-only" not in argv
    ]


def _run_fake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **spec: Any
) -> tuple[subprocess.CompletedProcess[str], Path]:
    bin_dir, log = _fake_uv(tmp_path, monkeypatch, **spec)
    root = tmp_path / "repo"
    _agent_project(root)
    return _cli(str(root), cwd=tmp_path, path_prefix=bin_dir), log


def test_cli_runs_every_agent_check_with_fake_uv_when_project_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir, log = _fake_uv(tmp_path, monkeypatch)
    root = tmp_path / "repo"
    _agent_project(root)
    proc = _cli(cwd=root, path_prefix=bin_dir)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "no agent project on this ref" not in proc.stdout
    calls = _calls(log)
    argvs = [argv for argv, _cwd, _frozen in calls]
    assert argvs[:4] == [
        ["sync", "--locked", "--directory", "agent"],
        ["run", "--directory", "agent", "ruff", "check", "."],
        ["run", "--directory", "agent", "ruff", "format", "--check", "."],
        ["run", "--directory", "agent", "mypy"],
    ]
    pytest_prefix = ["run", "--directory", "agent", "pytest"]
    assert argvs[4][:4] == pytest_prefix
    assert "--collect-only" in argvs[4]
    assert len(argvs) == 9
    assert all(argv[:4] == pytest_prefix for argv in argvs[5:])
    assert all("--collect-only" not in argv for argv in argvs[5:])
    assert {Path(cwd).resolve() for _argv, cwd, _frozen in calls} == {root.resolve()}
    assert [frozen for _argv, _cwd, frozen in calls] == [None] + ["1"] * 8
    # Nothing but test files and these options: no selection, deselection or early stop.
    for argv in argvs[5:]:
        options = [a for a in argv[4:] if not a.endswith(".py")]
        assert options[:2] == ["-p", "no:cacheprovider"]
        assert [o.split("=")[0] for o in options[2:]] == ["--basetemp", "--junitxml"]
    for name, count in FILES.items():
        assert f"{name}" in proc.stdout, count
    assert f"{sum(FILES.values())} tests" in proc.stdout


def test_the_four_parts_run_at_the_same_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc, log = _run_fake(tmp_path, monkeypatch, modes={"tests/test_a.py": "barrier"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(_part_files(log)) == 4


def test_fewer_files_than_parts_still_runs_each_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc, log = _run_fake(tmp_path, monkeypatch, files={"tests/test_a.py": 2})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _part_files(log) == [["tests/test_a.py"]]


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("fail", "exit 1"),
        ("noreport", "report"),
        ("broken", "report"),
        ("short", "tests/test_b.py"),
        ("extra", "tests/test_b.py"),
        ("empty", "ran no test"),
        ("stray", "tests.test_stray"),
        pytest.param(
            "signal",
            "signal 9",
            marks=pytest.mark.skipif(os.name == "nt", reason="POSIX signals"),
        ),
    ],
)
def test_a_part_that_is_not_complete_is_red(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, message: str
) -> None:
    proc, log = _run_fake(tmp_path, monkeypatch, modes={"tests/test_b.py": mode})
    assert proc.returncode != 0, proc.stdout
    assert message in proc.stdout + proc.stderr
    # The other parts still ran, and the output of the bad one is printed whole.
    assert len(_part_files(log)) == 4
    assert "ran tests/test_b.py" in proc.stdout


def test_a_failed_part_does_not_cut_off_the_others_and_repeats_its_failed_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    modes = {"tests/test_a.py": "fail", "tests/test_b.py": "slow"}
    proc, _log = _run_fake(tmp_path, monkeypatch, modes=modes)
    assert proc.returncode == 1
    assert (tmp_path / "slow-finished").is_file()
    assert proc.stdout.count("MARKER-failure") == 2  # in the part's block and at the end


@pytest.mark.parametrize(
    ("collect_rc", "collect_out"),
    [
        (2, "tests/test_a.py: 5\n"),
        (0, ""),
        (0, "ERROR tests/test_a.py - SyntaxError\n"),
        (0, "tests/test_a.py: 5\ntests/test_b.py: many\n"),
        (0, "tests/test_a.py: 5\ntests/test_a.py: 5\n"),
    ],
)
def test_a_collection_that_cannot_be_trusted_is_red_and_no_part_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, collect_rc: int, collect_out: str
) -> None:
    proc, log = _run_fake(tmp_path, monkeypatch, collect_rc=collect_rc, collect_out=collect_out)
    assert proc.returncode != 0
    assert "collection" in proc.stderr
    assert _part_files(log) == []


def test_a_part_that_cannot_start_is_red_and_the_others_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bin_dir, log = _fake_uv(tmp_path, monkeypatch)
    root = tmp_path / "repo"
    _agent_project(root)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    real_popen = subprocess.Popen

    def popen(argv: list[str], *args: Any, **kwargs: Any) -> Any:
        if "tests/test_a.py" in argv:
            raise OSError("MARKER-cannot-start")
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)
    assert cac.main([str(root)]) != 0
    assert "MARKER-cannot-start" in capsys.readouterr().out
    assert len(_part_files(log)) == 3


def _gone(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return True
    return stat.rsplit(")", 1)[1].split()[0] == "Z"


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs Linux /proc")
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_an_interrupt_leaves_no_child_behind_and_prints_what_the_parts_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sig: signal.Signals
) -> None:
    bin_dir, _log = _fake_uv(tmp_path, monkeypatch, modes={"tests/test_a.py": "hang"})
    root = tmp_path / "repo"
    _agent_project(root)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
    proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        [sys.executable, str(SCRIPT), str(root)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    pids: list[int] = []
    try:
        deadline = time.monotonic() + 60
        while len(pids) < 8 and time.monotonic() < deadline:
            time.sleep(0.05)
            pids = [int(p) for f in tmp_path.glob("pids-*") for p in f.read_text().split()]
        assert len(pids) == 8
        proc.send_signal(sig)
        out, _err = proc.communicate(timeout=60)
        assert proc.returncode != 0
        assert out.count("MARKER-output-before-hang") == 4
        deadline = time.monotonic() + 10
        while not all(map(_gone, pids)) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert all(map(_gone, pids))
    finally:
        proc.kill()
        for pid in pids:
            if not _gone(pid):
                os.kill(pid, signal.SIGKILL)


def _counts(n: int) -> dict[str, int]:
    return {f"tests/test_{i:03}.py": 1 + i % 7 for i in range(n)}


@pytest.mark.parametrize("n", [1, 2, 3, 4, 5, 50, 200])
def test_partition_gives_every_file_to_exactly_one_non_empty_part(n: int) -> None:
    parts = cac.partition(_counts(n))
    assert len(parts) == min(n, cac.PART_COUNT) == min(n, 4)
    assert all(parts)
    assert sorted(f for part in parts for f in part) == sorted(_counts(n))


def test_partition_does_not_depend_on_the_order_of_the_collection() -> None:
    counts = _counts(50)
    assert cac.partition(counts) == cac.partition(dict(reversed(list(counts.items()))))


def test_partition_balances_by_time_and_separates_the_slowest_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slow = {f"tests/test_slow{i}.py": 100 for i in range(4)}
    table = {**slow, "tests/test_mid.py": 40, "tests/test_gone.py": 500}
    monkeypatch.setattr(cac, "FILE_SECONDS", table)
    counts = {**dict.fromkeys(slow, 1), "tests/test_mid.py": 1, **_counts(80)}
    parts = cac.partition(counts)
    assert [len(set(part) & set(slow)) for part in parts] == [1, 1, 1, 1]
    loads = [sum(table.get(f, cac.DEFAULT_SECONDS) for f in part) for part in parts]
    assert max(loads) - min(loads) <= 40
    # A new file needs no change to the script; a stale name in the table is ignored.
    assert (
        sum("tests/test_new.py" in p for p in cac.partition({**counts, "tests/test_new.py": 3}))
        == 1
    )
    assert not any("tests/test_gone.py" in part for part in parts)


def test_the_time_table_names_test_files_of_the_agent() -> None:
    agent = SCRIPT.parents[1] / "agent"
    assert cac.FILE_SECONDS
    assert all(name.startswith("tests/test_") for name in cac.FILE_SECONDS)
    assert all(seconds > 0 for seconds in cac.FILE_SECONDS.values())
    assert any((agent / name).is_file() for name in cac.FILE_SECONDS)
