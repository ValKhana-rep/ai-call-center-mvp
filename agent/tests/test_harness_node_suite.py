"""Runs the voice harness Node suite from the agent pytest run (S3-13).

The suite is `npm test` in tests/voice/harness. The CI `agent` job runs `pytest` in agent/ through
scripts/ci_agent_checks.py on a GitHub-hosted Ubuntu runner, which has node and npm. If node or
npm is missing this test FAILS with a clear message; it never skips silently.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HARNESS = Path(__file__).resolve().parent / "voice" / "harness"
INSTALL_TIMEOUT_S = 300
TEST_TIMEOUT_S = 300
TAIL_LINES = 80


def _tail(text: str) -> str:
    return "\n".join(text.splitlines()[-TAIL_LINES:])


_NOT_OK = re.compile(r"^(\s*)not ok \d+ - ")
BLOCK_LINES = 40
FAILURE_LINES = 400


def _failures(text: str) -> str:
    """Each TAP `not ok` line with its YAML block (error, stack): a cut tail still names it."""
    lines = text.splitlines()
    out: list[str] = []
    for n, line in enumerate(lines):
        found = _NOT_OK.match(line)
        if found is None:
            continue
        end = f"{found.group(1)}  ..."
        block = [line]
        for nxt in lines[n + 1 : n + 1 + BLOCK_LINES]:
            block.append(nxt)
            if nxt.rstrip() == end:
                break
        out.extend(block)
    if not out:
        return "(no `not ok` line found)"
    return "\n".join(out[:FAILURE_LINES])


def _tap_env() -> dict[str, str]:
    """The environment for `npm test` with the tap reporter (Node 23+ defaults to spec on a pipe).

    The reporter goes through NODE_OPTIONS, not after `npm test`: Node reads every argument after
    the first positional as a test file glob. Any reporter already set is replaced, not doubled.
    """
    env = dict(os.environ)
    kept = [t for t in env.get("NODE_OPTIONS", "").split() if not t.startswith("--test-reporter")]
    env["NODE_OPTIONS"] = " ".join([*kept, "--test-reporter=tap"])
    return env


def _run(
    argv: list[str], timeout: int, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv with a resolved executable, no shell
        argv,
        cwd=HARNESS,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=env,
    )


def test_harness_node_suite_passes() -> None:
    assert (HARNESS / "package.json").is_file(), f"harness package.json missing under {HARNESS}"
    npm = shutil.which("npm")
    node = shutil.which("node")
    if npm is None or node is None:
        pytest.fail(
            "node and npm must be on PATH to run the voice harness Node suite from the agent tests "
            f"({HARNESS}); install Node.js (22 or later) and npm, then re-run pytest"
        )

    if not (HARNESS / "node_modules").is_dir():
        try:
            install = _run([npm, "ci", "--ignore-scripts"], INSTALL_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            pytest.fail(f"npm ci in {HARNESS} timed out after {INSTALL_TIMEOUT_S}s")
        assert install.returncode == 0, (
            f"npm ci in {HARNESS} failed (exit {install.returncode}); output tail:\n"
            + _tail(install.stdout + install.stderr)
        )

    try:
        result = _run([npm, "test"], TEST_TIMEOUT_S, _tap_env())
    except subprocess.TimeoutExpired:
        pytest.fail(f"npm test in {HARNESS} timed out after {TEST_TIMEOUT_S}s")
    assert result.returncode == 0, (
        f"npm test in {HARNESS} failed (exit {result.returncode}); failing tests:\n"
        + _failures(result.stdout + result.stderr)
        + "\noutput tail:\n"
        + _tail(result.stdout + result.stderr)
    )


_TAP_SAMPLE = """TAP version 13
# Subtest: refusal
not ok 3 - checks the refusal
  ---
  error: 'expected 1 got 2'
  ...
ok 4 - another case
"""


def test_failures_quotes_each_tap_not_ok_line_with_its_yaml_block() -> None:
    out = _failures(_TAP_SAMPLE)
    assert "not ok 3 - checks the refusal" in out
    assert "  error: 'expected 1 got 2'" in out
    assert "  ..." in out
    assert "ok 4 - another case" not in out


def test_failures_reports_when_no_tap_not_ok_line_is_present() -> None:
    assert _failures("ok 1 - a passing case\n# pass 1\n") == "(no `not ok` line found)"


def test_npm_test_requests_the_tap_reporter_through_node_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], dict[str, str] | None]] = []

    def fake_run(
        argv: list[str], timeout: int, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        calls.append((argv, env))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setenv("NODE_OPTIONS", "--no-warnings --test-reporter=spec")
    monkeypatch.setattr(shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setitem(globals(), "_run", fake_run)
    test_harness_node_suite_passes()

    npm_test = [env for argv, env in calls if argv == ["/bin/npm", "test"]]
    assert len(npm_test) == 1
    assert npm_test[0] is not None
    tokens = npm_test[0]["NODE_OPTIONS"].split()
    assert "--no-warnings" in tokens
    assert "--test-reporter=tap" in tokens
    assert "--test-reporter=spec" not in tokens
