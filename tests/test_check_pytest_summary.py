"""Tests for scripts/check_pytest_summary.py (loaded by path; it is a standalone script)."""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_pytest_summary.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_pytest_summary", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cps = _load()


@pytest.mark.parametrize(
    "log",
    [
        "....\n207 passed, 1 warning in 7.39s\n",
        "....\n========== 12 passed in 0.50s ==========\n",
        "12 passed, 2 warnings in 61.00s (0:01:01)\n",
        "\x1b[32m===== \x1b[1m5 passed\x1b[0m\x1b[32m in 0.10s\x1b[0m\x1b[32m =====\x1b[0m\n",
    ],
)
def test_passing_summaries(log: str) -> None:
    counts, error = cps.check(log)
    assert error is None
    assert counts["passed"] >= 1


@pytest.mark.parametrize(
    ("log", "reason"),
    [
        ("", "no pytest summary"),
        ("collected 0 items\n", "no pytest summary"),
        ("206 passed, 1 skipped in 7.0s\n", "0 skipped"),
        ("1 skipped, 206 passed, 1 warning in 7.0s\n", "0 skipped"),
        ("===== 3 skipped in 0.1s =====\n", "no passed tests"),
        ("no tests ran in 0.01s\n", "malformed"),
        ("1 failed, 5 passed in 1.0s\n", "0 skipped"),
        ("5 passed, 1 xfailed in 1.0s\n", "0 skipped"),
        ("5 passed, 1 xpassed in 1.0s\n", "0 skipped"),
        ("5 passed, 2 deselected in 1.0s\n", "0 skipped"),
        ("5 passed, 1 rerun in 1.0s\n", "0 skipped"),
        ("5 passed, 1 error in 1.0s\n", "0 skipped"),
        # Reversed order is parsed the same way.
        ("1 skipped, 5 passed in 1.0s\n", "0 skipped"),
        ("1 deselected, 5 passed in 1.0s\n", "0 skipped"),
        # Duplicate categories must not overwrite each other.
        ("5 passed, 1 skipped, 0 skipped in 1.0s\n", "duplicate category 'skipped'"),
        ("5 passed, 3 passed in 1.0s\n", "duplicate category 'passed'"),
        # Exactly one summary: an earlier summary can never mask a later one, either way.
        ("1 passed in 0.1s\n2 passed, 1 skipped in 0.2s\n", "exactly one"),
        ("2 passed, 1 skipped in 0.2s\n1 passed in 0.1s\n", "exactly one"),
        ("5 passed in 0.1s\n5 passed in 0.1s\n", "exactly one"),
        # A clean summary followed by a malformed/truncated one.
        ("5 passed in 0.1s\n5 passed, 1 skip in 0.\n", "exactly one"),
        # A truncated or malformed sole summary.
        ("5 passed, 1 skipped in \n", "no pytest summary"),
        ("5 passed,1 skipped in 1.0s\n", "malformed"),
        ("5 passed, 1 skipped in 1.0s extra\n", "malformed"),
        ("===== 5 passed; 1 skipped in 1.0s =====\n", "malformed"),
        # Malformed durations (reviewer reproduction: "1..2s").
        ("1 passed in 1..2s\n", "malformed"),
        ("1 passed in 1.2.3s\n", "malformed"),
        ("1 passed in 1.s\n", "malformed"),
        ("1 passed in 1.0s (0:01:x)\n", "malformed"),
        ("1 passed in 61.00s (::)\n", "malformed"),
        ("1 passed in 61.00s (0:01:01:01)\n", "malformed"),
    ],
)
def test_bad_logs_fail(log: str, reason: str) -> None:
    _, error = cps.check(log)
    assert error is not None
    assert reason in error


def test_reversed_order_with_warning_passes() -> None:
    assert cps.check("1 warning, 207 passed in 7.39s\n") == ({"warning": 1, "passed": 207}, None)


def test_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = tmp_path / "pytest.log"
    log.write_text("207 passed, 1 warning in 7.39s\n", encoding="utf-8")
    assert cps.main([str(log)]) == 0
    assert "Verified root pytest: 207 passed, 0 skipped" in capsys.readouterr().out
    log.write_text("206 passed, 1 skipped in 7.39s\n", encoding="utf-8")
    assert cps.main([str(log)]) == 1
