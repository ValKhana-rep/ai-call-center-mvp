"""Behaviour tests for the base-vs-HEAD test floor check (scripts/check_frappe_test_floors.py).

A PR may not lower any test module's count, and may not drop a module, unless a commit in the PR
carries a ``Test-removal: <module>: <reason>`` trailer for that module. The counter is the shard
planner's own (``ci_frappe_shards.count_all``), so these tests use the same counting rules as CI.
"""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SCRIPT = SCRIPTS / "check_frappe_test_floors.py"


def _load() -> ModuleType:
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("check_frappe_test_floors", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_frappe_test_floors"] = module
    spec.loader.exec_module(module)
    return module


check = _load()
shards = sys.modules["ci_frappe_shards"]
MOD = "ai_call_center.tests.test_example"
OTHER = "ai_call_center.tests.test_other"


def test_uses_the_planner_counter_not_a_copy() -> None:
    assert check.shards is shards
    assert check.shards.count_test_methods is shards.count_test_methods


def test_counter_is_the_planner_rule_for_a_fixture() -> None:
    source = (
        "class TestA(FrappeTestCase):\n"
        "    def test_one(self):\n"
        "        pass\n"
        "    async def test_two(self):\n"
        "        pass\n"
        "    def helper(self):\n"
        "        pass\n"
    )
    assert shards.count_test_methods(source) == 2


def test_decrease_fails() -> None:
    problems = check.floor_violations({MOD: 3}, {MOD: 2}, {})
    assert problems == [f"{MOD}: 3 tests at the base, 2 at HEAD"]


def test_removed_module_fails() -> None:
    problems = check.floor_violations({MOD: 3, OTHER: 1}, {OTHER: 1}, {})
    assert problems == [f"{MOD}: module is gone (it had 3 tests at the base)"]


@pytest.mark.parametrize(
    ("base", "head"),
    [({MOD: 3}, {MOD: 4}), ({MOD: 3}, {MOD: 3}), ({MOD: 3}, {MOD: 3, OTHER: 2})],
    ids=["increase", "equal", "new-module"],
)
def test_increase_equal_and_new_module_pass(base: dict[str, int], head: dict[str, int]) -> None:
    assert check.floor_violations(base, head, {}) == []


def test_empty_base_passes() -> None:
    assert check.floor_violations({}, {MOD: 1}, {}) == []


def test_trailer_waives_the_named_decrease() -> None:
    waivers = check.removal_waivers(f"Drop a stale test\n\nTest-removal: {MOD}: superseded by X\n")
    assert waivers == {MOD: "superseded by X"}
    assert check.floor_violations({MOD: 3}, {MOD: 2}, waivers) == []


def test_trailer_waives_the_named_removal() -> None:
    waivers = check.removal_waivers(f"Test-removal: {MOD}: module renamed\n")
    assert check.floor_violations({MOD: 3, OTHER: 1}, {OTHER: 1}, waivers) == []


def test_trailer_waives_only_its_own_module() -> None:
    waivers = check.removal_waivers(f"Test-removal: {MOD}: reason here\n")
    problems = check.floor_violations({MOD: 3, OTHER: 2}, {MOD: 2, OTHER: 1}, waivers)
    assert problems == [f"{OTHER}: 2 tests at the base, 1 at HEAD"]


@pytest.mark.parametrize(
    "message",
    [
        f"Test-removal: {MOD}:\n",
        f"Test-removal: {MOD}:   \n",
        f"Test-removal: {MOD}\n",
        f"  Test-removal: {MOD}: indented is not a trailer\n",
        f"Note: Test-removal: {MOD}: reason\n",
    ],
    ids=["no-reason", "blank-reason", "no-colon", "indented", "mid-line"],
)
def test_malformed_trailer_does_not_waive(message: str) -> None:
    waivers = check.removal_waivers(message)
    assert waivers == {}
    assert check.floor_violations({MOD: 3}, {MOD: 2}, waivers) == [
        f"{MOD}: 3 tests at the base, 2 at HEAD"
    ]


def test_trailer_must_be_its_own_line_and_is_read_from_all_messages() -> None:
    messages = "first commit\n\nno trailer here\n\nsecond\n\nTest-removal: " + OTHER + ": why\n"
    assert check.removal_waivers(messages) == {OTHER: "why"}


@pytest.mark.parametrize("event", ["merge_group", "push", "workflow_dispatch"])
def test_other_events_skip_with_a_clear_line(
    event: str, capsys: pytest.CaptureFixture[str]
) -> None:
    # No git access is needed on a skipped event, so an empty base must not be read at all.
    assert check.main(["--event", event, "--base", ""]) == 0
    assert capsys.readouterr().out == (
        f"Test floors: enforced on pull_request only (event={event}), skipped\n"
    )


def test_pull_request_requires_a_valid_base(capsys: pytest.CaptureFixture[str]) -> None:
    assert check.main(["--event", "pull_request", "--base", ""]) == 1
    assert "--base must be a 40-hex commit SHA" in capsys.readouterr().err
