"""The contract checkers in docs/receptionist/contracts/tools run as part of the agent suite, so a
change that breaks a checker's rules fails CI (S1-4c F1, review B3). Each checker is a Node script
(Node 20+, no dependencies); the test is skipped only where node is not installed, and CI installs
it."""

from __future__ import annotations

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
        pytest.skip("node is not installed here; CI runs the contract checkers")
    result = subprocess.run(  # noqa: S603 - a fixed node binary and a repo checker
        [node, str(TOOLS / checker)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"{checker} failed:\n{result.stdout}\n{result.stderr}"
