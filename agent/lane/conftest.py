"""Pytest hooks for the lane verdict (ACC_LANE_VERDICT_PATH, written by verdict.py).

The file says FAIL as soon as the session starts, so a stale file or a killed run never reads as a
PASS. At session finish it is written again from what the tests recorded through the lane_record
fixture (under their own test names) and how pytest ended each test. The state sits in the config's
stash, so nothing carries over to another run in the same process.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

import pytest

from .verdict import ENV_VERDICT_PATH, build_document, render, scenarios

_STATE = pytest.StashKey["_Run"]()


class _Run:
    """What this session has recorded so far."""

    def __init__(self) -> None:
        self.recorded: dict[str, Any] = {}
        self.outcomes: dict[str, list[str]] = {}


def _write(document: dict[str, Any]) -> None:
    path = os.environ.get(ENV_VERDICT_PATH, "").strip()
    if path:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(render(document), encoding="utf-8")


def pytest_sessionstart(session: pytest.Session) -> None:
    session.config.stash[_STATE] = _Run()
    _write(build_document((), {}, {}, session_passed=False))  # nothing has run yet


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    item.config.stash[_STATE].outcomes.setdefault(item.name, []).append(report.outcome)
    return report


@pytest.fixture
def lane_record(request: pytest.FixtureRequest) -> Callable[[Any], None]:
    """Hands this test's live results to the verdict: a dict of check id to ok, or, for the AH-04
    test, its ledger's document method (called once, at session finish)."""
    recorded = request.config.stash[_STATE].recorded
    name = request.node.name

    def record(source: Any) -> None:
        recorded[name] = source

    return record


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    run = session.config.stash[_STATE]
    recorded = {
        name: source() if callable(source) else source for name, source in run.recorded.items()
    }
    passed = {name: outcomes == ["passed"] * 3 for name, outcomes in run.outcomes.items()}
    _write(build_document(scenarios(), recorded, passed, session_passed=exitstatus == 0))
