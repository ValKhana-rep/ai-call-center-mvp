"""The contract checkers in docs/receptionist/contracts/tools run as part of the agent suite, so a
change that breaks a checker's rules fails CI (S1-4c F1, review B3). Each checker is a Node script
(Node 20+, no dependencies). Where node is not installed the test is skipped, except when the CI
environment variable is set (GitHub Actions sets it): then a missing node fails the test, so CI can
never pass without running the checkers (review round 2, P10)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
TOOLS = REPO / "docs" / "receptionist" / "contracts" / "tools"
CHECKERS = ("check-call-state.mjs", "check-chat-context.mjs", "check-expected-records.mjs")


@pytest.mark.parametrize("checker", CHECKERS)
def test_the_contract_checker_passes(checker: str) -> None:
    node = shutil.which("node")
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("node is missing in CI: the contract checkers must run")
        pytest.skip("node is not installed here; CI runs the contract checkers")
    result = subprocess.run(  # noqa: S603 - a fixed node binary and a repo checker
        [node, str(TOOLS / checker)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"{checker} failed:\n{result.stdout}\n{result.stderr}"


def _outcome_without_node(monkeypatch: pytest.MonkeyPatch, ci: bool) -> str:
    if ci:
        monkeypatch.setenv("CI", "true")
    else:
        monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    try:
        test_the_contract_checker_passes("check-call-state.mjs")
    except pytest.fail.Exception:
        return "failed"
    except pytest.skip.Exception:
        return "skipped"
    return "passed"


def test_a_missing_node_fails_when_ci_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _outcome_without_node(monkeypatch, ci=True) == "failed"


def test_a_missing_node_is_skipped_outside_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _outcome_without_node(monkeypatch, ci=False) == "skipped"
