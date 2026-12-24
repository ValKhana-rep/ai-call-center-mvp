"""Run checks for the standalone ``agent/`` uv project when present.

Usage: ``python3 scripts/ci_agent_checks.py [REPO_ROOT]`` (used by the CI ``agent`` job;
``REPO_ROOT`` defaults to the current working directory).

Fails closed:
* if ``agent/`` does not exist (or is an empty directory), prints
  ``agent: no agent project on this ref`` and exits 0;
* if ``agent`` is a symlink or non-directory, or ``agent/`` has files without
  ``agent/pyproject.toml`` or without ``agent/uv.lock``, exits 1;
* if ``agent/pyproject.toml`` and ``agent/uv.lock`` exist, runs ``uv sync --locked --directory
  agent`` (stopping there if it fails), then ``ruff check .``, ``ruff format --check .``,
  ``mypy`` and ``pytest`` inside ``agent/`` (with ``UV_FROZEN=1``). A failing static check
  makes the run red but does not keep the tests from running.

pytest runs as ``PART_COUNT`` processes at the same time, because the suite mostly waits on real
clocks. The files of the normal collection are divided among them as whole files; each part
writes a junit report, and the run is red unless every part passed and the reports hold exactly
the collected number of tests of every file.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType

AGENT_DIR_NAME = "agent"
PYTEST: tuple[str, ...] = ("uv", "run", "--directory", AGENT_DIR_NAME, "pytest")
AGENT_CHECKS: tuple[tuple[str, ...], ...] = (
    ("uv", "run", "--directory", AGENT_DIR_NAME, "ruff", "check", "."),
    ("uv", "run", "--directory", AGENT_DIR_NAME, "ruff", "format", "--check", "."),
    ("uv", "run", "--directory", AGENT_DIR_NAME, "mypy"),
)

PART_COUNT = 4
# Rough seconds of the slow test files; used only to balance the parts. A file that is not
# listed counts DEFAULT_SECONDS, and a listed name that no longer exists is ignored, so neither
# a new nor a removed test file needs a change here.
DEFAULT_SECONDS = 0.5
FILE_SECONDS: dict[str, float] = {
    "tests/test_grant_withdraw.py": 147,
    "tests/test_harness_node_suite.py": 86,
    "tests/test_lane_verdict.py": 75,
    "tests/test_sdk_surface.py": 59,
    "tests/test_grant_worker_reconnect.py": 57,
    "tests/test_worker_stop.py": 52,
    "tests/test_presence_floor.py": 42,
    "tests/test_presence_reconnect.py": 34,
    "tests/test_s14c_f1_round5.py": 29,
    "tests/test_grant_owed_release.py": 26,
    "tests/test_livekit_limits.py": 23,
    "tests/test_grant_remove_first.py": 22,
    "tests/test_s14c_f1_first_start.py": 20,
    "tests/test_real_job_shutdown.py": 19,
    "tests/test_callback_table.py": 19,
    "tests/test_first_start_limit.py": 19,
    "tests/test_room_away_cancel.py": 17,
    "tests/test_connecting_line.py": 15,
    "tests/test_grant_silence.py": 14,
    "tests/test_grant_in_flight.py": 13,
    "tests/test_handoff_router.py": 13,
    "tests/test_call_action_claim.py": 12,
    "tests/test_room_lost.py": 12,
    "tests/test_grant_completion.py": 12,
    "tests/test_grant_other_staff.py": 11,
    "tests/test_presence_unsubscribed.py": 11,
    "tests/test_old_removal.py": 9,
    "tests/test_review_round4.py": 8,
    "tests/test_recovery_pause.py": 8,
    "tests/test_handoff.py": 7,
    "tests/test_call_log.py": 7,
    "tests/test_review_round8.py": 6,
    "tests/test_s14c_f1_round4.py": 5,
    "tests/test_grant_late_release.py": 5,
    "tests/test_call_action_route.py": 5,
    "tests/test_call_clock.py": 4,
    "tests/test_grant_late_commit.py": 4,
    "tests/test_guest_ledger.py": 4,
    "tests/test_s14c_f2_unguarded_first.py": 4,
    "tests/test_s14c_f1_stop_lane_fake.py": 4,
    "tests/test_review_round3.py": 4,
    "tests/test_review_round2.py": 3,
    "tests/test_s14c_f1_trigger.py": 3,
    "tests/test_review_round7.py": 3,
    "tests/test_callback_call.py": 3,
    "tests/test_transcript.py": 3,
    "tests/test_call_action_combined.py": 3,
    "tests/test_presence_round3.py": 3,
    "tests/test_guest_token.py": 3,
    "tests/test_remove_until_answered.py": 3,
    "tests/test_call_action_move.py": 2,
    "tests/test_metadata_newest.py": 2,
    "tests/test_usage_settle_window.py": 2,
    "tests/test_guest_context.py": 2,
    "tests/test_grant_second_removal.py": 2,
    "tests/test_s14c_f1_round6.py": 2,
    "tests/test_livekit_limits_paths.py": 2,
    "tests/test_s14c_f1_close_window.py": 2,
    "tests/test_presence_round2.py": 2,
    "tests/test_contract_checkers.py": 2,
    "tests/test_callback_details.py": 2,
}

# A line of `pytest --collect-only -q` (quiet twice, with the project's addopts).
_COLLECTED = re.compile(r"(\S+\.py): (\d+)")


def partition(counts: dict[str, int]) -> list[list[str]]:
    """Divide the files into at most ``PART_COUNT`` parts of similar time, none of them empty.

    Longest first, each into the part with the least time so far; ties go by name.
    """
    parts: list[list[str]] = [[] for _ in range(min(PART_COUNT, len(counts)))]
    loads = [0.0] * len(parts)
    for name in sorted(counts, key=lambda f: (-FILE_SECONDS.get(f, DEFAULT_SECONDS), f)):
        i = loads.index(min(loads))
        parts[i].append(name)
        loads[i] += FILE_SECONDS.get(name, DEFAULT_SECONDS)
    # By name inside a part, so tests keep the order they have in an unsplit run.
    return [sorted(part) for part in parts]


def parse_collection(output: str) -> dict[str, int] | None:
    """``{file: tests}`` from the lines before the first empty one; None if any is unclear."""
    counts: dict[str, int] = {}
    for line in output.splitlines():
        if not line.strip():
            break
        found = _COLLECTED.fullmatch(line.strip())
        if found is None or found[1] in counts or int(found[2]) == 0:
            return None
        counts[found[1]] = int(found[2])
    return counts or None


def _argv(cmd: tuple[str, ...], uv_bin: str) -> list[str]:
    print(f"+ {' '.join(cmd)}", flush=True)
    return [uv_bin, *cmd[1:]]


def _run(cmd: tuple[str, ...], *, root: Path, env: dict[str, str], uv_bin: str) -> int:
    argv = _argv(cmd, uv_bin)
    proc = subprocess.run(argv, cwd=root, env=env, check=False)  # noqa: S603 - fixed argv, no shell
    return proc.returncode


@dataclass
class Part:
    number: int
    files: list[str]
    log: Path
    report: Path
    proc: subprocess.Popen[bytes] | None = None
    started: float = 0.0
    printed: bool = False
    ran: int = 0
    problems: list[str] = field(default_factory=list)


def check_report(part: Part, counts: dict[str, int]) -> None:
    """Compare what the part's junit report says ran with what was collected for its files."""
    try:
        # The report is written by the pytest run started here, in our own temporary folder.
        tree = ET.parse(part.report)  # noqa: S314
        cases = [case.get("classname", "") for case in tree.iter("testcase")]
    except (OSError, ET.ParseError) as exc:
        part.problems.append(f"no readable junit report: {exc}")
        return
    part.ran = len(cases)
    if not cases:
        part.problems.append("the part ran no test")
    # classname is the dotted module path, followed by the test class if there is one.
    modules = {name: name.removesuffix(".py").replace("/", ".") for name in part.files}
    ran: Counter[str] = Counter()
    for classname in cases:
        for name, module in modules.items():
            if classname == module or classname.startswith(f"{module}."):
                ran[name] += 1
                break
        else:
            part.problems.append(f"a test of no file of this part ran: {classname}")
    for name in part.files:
        if ran[name] != counts[name]:
            part.problems.append(f"{name}: {ran[name]} tests ran, {counts[name]} collected")


def _start(part: Part, *, root: Path, env: dict[str, str], uv_bin: str, tmp: Path) -> None:
    # No shared state between the parts: no .pytest_cache, an own temporary directory each.
    options = (
        "-p",
        "no:cacheprovider",
        f"--basetemp={tmp / f'base{part.number}'}",
        f"--junitxml={part.report}",
    )
    print(f"part {part.number}: {len(part.files)} files: {' '.join(part.files)}")
    argv = _argv((*PYTEST, *options), uv_bin) + part.files
    part.started = time.monotonic()
    try:
        with part.log.open("wb") as log:
            # Its own process group, so that an interrupt can end everything it started.
            part.proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
                argv,
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
    except OSError as exc:
        part.problems.append(f"the part could not start: {exc}")


def _print_output(part: Part) -> str:
    part.printed = True
    text = part.log.read_text(encoding="utf-8", errors="replace") if part.log.exists() else ""
    print(f"\n===== part {part.number} output =====\n{text}", flush=True)
    return text


def _finish(part: Part, counts: dict[str, int]) -> list[str]:
    """Print a part that has ended; return its FAILED and ERROR lines."""
    seconds = time.monotonic() - part.started
    text = _print_output(part)
    if part.proc is not None:
        rc = part.proc.returncode
        if rc < 0:
            part.problems.append(f"killed by signal {-rc}")
        elif rc > 0:
            part.problems.append(f"pytest ended with exit {rc}")
        check_report(part, counts)
    for problem in part.problems:
        print(f"Error: part {part.number}: {problem}")
    print(
        f"part {part.number}: {'FAIL' if part.problems else 'ok'}, {len(part.files)} files, "
        f"{part.ran} tests, {seconds:.0f} s",
        flush=True,
    )
    return [line for line in text.splitlines() if line.startswith(("FAILED ", "ERROR "))]


def _kill(proc: subprocess.Popen[bytes]) -> None:
    if hasattr(os, "killpg"):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    else:
        proc.kill()
    proc.wait()


def _interrupt(signum: int, _frame: FrameType | None) -> None:
    raise KeyboardInterrupt(f"signal {signum}")


def run_tests(*, root: Path, env: dict[str, str], uv_bin: str) -> int:
    """Collect, run the parts side by side, check that every collected test ran."""
    argv = _argv((*PYTEST, "--collect-only", "-q", "-p", "no:cacheprovider"), uv_bin)
    collected = subprocess.run(  # noqa: S603 - fixed argv, no shell
        argv, cwd=root, env=env, check=False, stdout=subprocess.PIPE, encoding="utf-8"
    )
    counts = parse_collection(collected.stdout) if collected.returncode == 0 else None
    if counts is None:
        print(collected.stdout)
        print(
            f"Error: the test collection failed (exit {collected.returncode}) "
            "or its output is not understood",
            file=sys.stderr,
        )
        return collected.returncode if collected.returncode > 0 else 1

    total = sum(counts.values())
    started = time.monotonic()
    failed_lines: list[str] = []
    with tempfile.TemporaryDirectory(prefix="ci-agent-") as tmp_name:
        tmp = Path(tmp_name)
        parts = [
            Part(n, files, tmp / f"part{n}.log", tmp / f"part{n}.xml")
            for n, files in enumerate(partition(counts), 1)
        ]
        # A cancelled CI job sends SIGTERM; the parts are in other groups and would outlive us.
        previous = signal.signal(signal.SIGTERM, _interrupt)
        try:
            for part in parts:
                _start(part, root=root, env=env, uv_bin=uv_bin, tmp=tmp)
            while not all(part.printed for part in parts):
                for part in parts:
                    if not part.printed and (part.proc is None or part.proc.poll() is not None):
                        failed_lines += _finish(part, counts)
                time.sleep(0.2)
        finally:
            for part in parts:
                if part.proc is not None and part.proc.returncode is None:
                    _kill(part.proc)
            # Interrupted: what an unfinished part wrote is the only trace of where it was.
            for part in parts:
                if not part.printed:
                    _print_output(part)
            signal.signal(signal.SIGTERM, previous)

    ran = sum(part.ran for part in parts)
    seconds = time.monotonic() - started
    print(f"\ntotal: {len(counts)} files, {ran} of {total} tests ran, {seconds:.0f} s")
    for line in failed_lines:
        print(line)
    bad = [str(part.number) for part in parts if part.problems]
    if bad or ran != total:
        print(f"Error: the agent tests are red (parts with problems: {', '.join(bad) or 'none'})")
        return 1
    return 0


def run_agent_checks(root: Path) -> int:
    """Validate and check ``root / 'agent'``; return 0 on pass or non-zero on failure."""
    agent_dir = root / AGENT_DIR_NAME
    if agent_dir.is_symlink():
        print("Error: agent must not be a symlink", file=sys.stderr)
        return 1
    if not agent_dir.exists():
        print("agent: no agent project on this ref")
        return 0
    if not agent_dir.is_dir():
        print("Error: agent exists but is not a directory", file=sys.stderr)
        return 1
    if not any(agent_dir.iterdir()):
        print("agent: no agent project on this ref")
        return 0
    if not (agent_dir / "pyproject.toml").is_file():
        print("Error: agent/ exists without agent/pyproject.toml", file=sys.stderr)
        return 1
    if not (agent_dir / "uv.lock").is_file():
        print("Error: agent/pyproject.toml exists without agent/uv.lock", file=sys.stderr)
        return 1

    uv_bin = shutil.which("uv")
    if uv_bin is None:
        print("Error: 'uv' is required to check agent/ but was not found on PATH", file=sys.stderr)
        return 1

    base_env = dict(os.environ)
    base_env.pop("UV_FROZEN", None)
    base_env.pop("VIRTUAL_ENV", None)
    sync_cmd = ("uv", "sync", "--locked", "--directory", AGENT_DIR_NAME)
    rc = _run(sync_cmd, root=root, env=base_env, uv_bin=uv_bin)
    if rc != 0:
        return rc

    frozen_env = {**base_env, "UV_FROZEN": "1"}
    static_rc = 0
    for cmd in AGENT_CHECKS:
        rc = _run(cmd, root=root, env=frozen_env, uv_bin=uv_bin)
        if rc != 0:
            print(f"Error: {' '.join(cmd[4:])} failed (exit {rc})", flush=True)
            static_rc = static_rc or rc
    test_rc = run_tests(root=root, env=frozen_env, uv_bin=uv_bin)
    return static_rc or test_rc


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) > 1:
        print("usage: ci_agent_checks.py [REPO_ROOT]", file=sys.stderr)
        return 2
    root = Path(args[0]) if args else Path(".")
    return run_agent_checks(root)


if __name__ == "__main__":
    sys.exit(main())
