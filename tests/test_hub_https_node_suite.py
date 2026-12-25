"""Runs the Hub HTTPS Node suite (deploy/hub-https/test) from the root pytest run.

The suite runs the runbook's own blocks and check.sh against fakes: no network, no browser, no real
Tailscale. It needs node and bash and no npm install (playwright-core is loaded only for a real
browser check). If node or bash is missing this test FAILS with a clear message; it never skips.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_harness_node_suite import _failures, _tail

HUB_HTTPS = Path(__file__).resolve().parents[1] / "deploy" / "hub-https"
SUITES = ("test/hub-https.test.mjs", "test/root-block.test.mjs")
TIMEOUT_S = 900


def _summary(output: str, name: str) -> int:
    """The count ``name`` of the TAP summary (``# pass 12``), or -1 when it is missing."""
    found = re.findall(rf"^# {name} (\d+)$", output, re.M)
    return int(found[-1]) if found else -1


def test_hub_https_node_suite_passes() -> None:
    for suite in SUITES:
        assert (HUB_HTTPS / suite).is_file(), f"{suite} missing under {HUB_HTTPS}"
    node = shutil.which("node")
    if node is None or shutil.which("bash") is None:
        pytest.fail(
            "node (22 or later) and bash must be on PATH to run the Hub HTTPS Node suite "
            f"({HUB_HTTPS}); install them, then re-run pytest"
        )
    try:
        result = subprocess.run(  # noqa: S603 - fixed argv with a resolved executable, no shell
            [node, "--test", "--test-reporter=tap", *SUITES],
            cwd=HUB_HTTPS,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"the Hub HTTPS Node suite timed out after {TIMEOUT_S}s")
    output = result.stdout + result.stderr
    assert result.returncode == 0, (
        f"the Hub HTTPS Node suite failed (exit {result.returncode}); failing tests:\n"
        + _failures(output)
        + "\noutput tail:\n"
        + _tail(output)
    )
    # The floor counts the passing tests of both files: hub-https.test.mjs (125 tests) and
    # root-block.test.mjs, the owner's root block (47 tests). 125 + 47 = 172 now; the floor is
    # two below that, so one test that is removed without a replacement is noticed.
    assert _summary(output, "pass") > 170, _tail(output)
    assert _summary(output, "skipped") == 0, _tail(output)


@pytest.mark.parametrize("missing", ["node", "bash"])
def test_a_missing_program_fails_and_never_skips(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None if name == missing else f"/bin/{name}")
    with pytest.raises(pytest.fail.Exception, match="must be on PATH"):
        test_hub_https_node_suite_passes()
