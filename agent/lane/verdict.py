"""The lane verdict: one document for the AH-04 lane and the four scenario tests.

Pure: it takes what the tests recorded and how pytest ended each test, and returns the document.
It reads no file and imports no test module when it loads (scenarios() imports them late, because
the test modules import this module's constants). It holds no timestamp or record name, so the same
outcome gives the same bytes. conftest.py feeds it and writes the file.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

SCHEMA = "acc-lane-verdict/1"
SCENARIO = "AH-04-lane"
# Reserved exit map for the future full ah-check (PR 2): 0 is PASS, the rest FAIL.
EXIT_MAP = {"0": "PASS", "1": "FAIL", "4": "FAIL", "5": "FAIL", "6": "FAIL"}
ENV_VERDICT_PATH = "ACC_LANE_VERDICT_PATH"
AH04_TEST = "test_ah04_lane_books_over_the_real_frappe_site"


@dataclass(frozen=True)
class Scenario:
    """A scenario: its verdict name, its test function, and the checks that test must pass."""

    name: str
    test: str
    expected: tuple[str, ...]


def scenarios() -> tuple[Scenario, ...]:
    """The four scenarios in their fixed order. Each expected list is the test module's own,
    imported here and never copied."""
    from . import test_handoff_lane, test_s14c_f1_stop_lane, test_s14c_unanswered_lane

    return (
        Scenario(
            "handoff",
            "test_handoff_lane_ask_live_claim_complete_over_the_real_frappe_site",
            test_handoff_lane.REQUIRED_CHECKS,
        ),
        Scenario(
            "unanswered",
            "test_recovery_after_an_unanswered_escalation_over_the_real_frappe_site",
            test_s14c_unanswered_lane.REQUIRED_CHECKS,
        ),
        Scenario(
            "staff_left",
            "test_recovery_after_a_staff_left_reset_over_the_real_frappe_site",
            test_s14c_unanswered_lane.CLEARED_CHECKS,
        ),
        Scenario(
            "stop",
            "test_a_guard_stop_with_a_pending_escalation_ends_in_row_order",
            test_s14c_f1_stop_lane.STOP_CHECKS,
        ),
    )


def _named(scenario: Scenario, check: str) -> str:
    """The full name of a check: its own id, unless it already starts with the scenario's name."""
    return check if check.startswith(f"{scenario.name}.") else f"{scenario.name}.{check}"


def _scenario(
    scenario: Scenario, results: Mapping[str, bool] | None, passed: bool
) -> tuple[dict[str, Any], str | None]:
    """The line for one scenario, and its failure name (None when the scenario passed). Nothing
    recorded is not run: it never starts from a pass."""
    got = results or {}
    count = sum(got.get(check) is True for check in scenario.expected)
    total = len(scenario.expected)
    line = {
        "id": f"{scenario.name}.passed_{count}_of_{total}",
        "ok": count == total and passed,
        "expected": str(total),
        "observed": str(count),
    }
    if not got:
        return line, f"{scenario.name}.not_run"
    for check in scenario.expected:
        if got.get(check) is False:
            return line, _named(scenario, check)
    for check in scenario.expected:
        if check not in got:
            return line, _named(scenario, check)
    return line, None if passed else f"{scenario.name}.test_failed"


def _ah04(doc: Mapping[str, Any] | None, passed: bool) -> tuple[list[dict[str, Any]], str | None]:
    """The AH-04 checks as its ledger recorded them, and its own first failure."""
    if not doc or not doc["checks"]:
        return [], "ah04.not_run"
    failure = doc["first_failure"]
    if failure is None and not passed:
        failure = "ah04.test_failed"
    return list(doc["checks"]), failure


def build_document(
    table: Sequence[Scenario],
    recorded: Mapping[str, Any],
    passed: Mapping[str, bool],
    session_passed: bool,
) -> dict[str, Any]:
    """The verdict. ``recorded`` maps a test function to what it recorded: for the AH-04 test its
    ledger's document, for a scenario its dict of check id to ok. ``passed`` maps a test to whether
    every one of its phases passed. The first failure follows a fixed order, never the run order:
    AH-04, then the scenarios in ``table`` order, then the session."""
    checks, failure = _ah04(recorded.get(AH04_TEST), passed.get(AH04_TEST, False))
    for scenario in table:
        line, missed = _scenario(
            scenario, recorded.get(scenario.test), passed.get(scenario.test, False)
        )
        checks.append(line)
        if failure is None:
            failure = missed
    if failure is None and not session_passed:
        failure = "lane.session_failed"
    return {
        "schema": SCHEMA,
        "scenario": SCENARIO,
        "verdict": "PASS" if failure is None else "FAIL",
        "first_failure": failure,
        "checks": sorted(checks, key=lambda check: str(check["id"])),
        "exit_map": EXIT_MAP,
    }


def render(document: Mapping[str, Any]) -> str:
    """The file's text: sorted keys, two-space indent, one trailing newline."""
    return json.dumps(document, indent=2, sort_keys=True) + "\n"
