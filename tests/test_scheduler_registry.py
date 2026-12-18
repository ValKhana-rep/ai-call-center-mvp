"""The ai_call_center scheduler_events hooks must equal the registry in scripts/acceptance.

acc_scheduler_registry.SCHEDULED_JOBS is the single list of scheduled jobs (S3-13). This is a
static check: hooks.py is read as text and parsed with ast, and each handler path is resolved by
text search in its app module. App modules use 3.14 syntax, so they are never parsed here.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from acc_scheduler_registry import SCHEDULED_JOBS, ScheduledJob, scheduled_job_paths

HOOKS = Path(__file__).resolve().parents[1] / "apps/ai_call_center/ai_call_center/hooks.py"
PACKAGE = HOOKS.parent
NAMED_INTERVALS: dict[str, int] = {
    "hourly": 3600,
    "hourly_long": 3600,
    "daily": 86400,
    "daily_long": 86400,
    "weekly": 604800,
    "weekly_long": 604800,
}
CRON_EVERY_N_MINUTES = re.compile(r"^\*/([1-9][0-9]?) \* \* \* \*$")


def _scheduler_events() -> ast.Dict:
    found: list[ast.expr] = []
    for statement in ast.parse(HOOKS.read_text(encoding="utf-8")).body:
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name) and target.id == "scheduler_events":
                    found.append(statement.value)
        elif isinstance(statement, ast.AnnAssign):
            ann_target = statement.target
            is_events = isinstance(ann_target, ast.Name) and ann_target.id == "scheduler_events"
            if is_events and statement.value is not None:
                found.append(statement.value)
    if len(found) != 1:
        raise AssertionError("scheduler_events must be assigned exactly once")
    value = found[0]
    if not isinstance(value, ast.Dict):
        raise AssertionError("scheduler_events must be a dict literal")
    return value


def _paths(node: ast.expr, where: str) -> list[str]:
    if not isinstance(node, ast.List):
        raise AssertionError(f"{where}: expected a list of dotted path strings")
    paths: list[str] = []
    for item in node.elts:
        if not (isinstance(item, ast.Constant) and isinstance(item.value, str)):
            raise AssertionError(f"{where}: expected a list of dotted path strings")
        paths.append(item.value)
    return paths


def hook_entries(events: ast.Dict) -> list[tuple[str, str]]:
    """Return (frequency, dotted path) for every handler, in source order."""
    entries: list[tuple[str, str]] = []
    for key_node, value in zip(events.keys, events.values, strict=True):
        if not (isinstance(key_node, ast.Constant) and isinstance(key_node.value, str)):
            raise AssertionError("scheduler_events keys must be string constants")
        key = key_node.value
        if key == "cron":
            if not isinstance(value, ast.Dict):
                raise AssertionError("scheduler_events 'cron' must map cron strings to lists")
            for cron_node, cron_value in zip(value.keys, value.values, strict=True):
                if not (isinstance(cron_node, ast.Constant) and isinstance(cron_node.value, str)):
                    raise AssertionError("cron keys must be string constants")
                expr = cron_node.value
                for path in _paths(cron_value, f"cron {expr!r}"):
                    entries.append((expr, path))
        else:
            for path in _paths(value, key):
                entries.append((key, path))
    return entries


def _hook_entries() -> list[tuple[str, str]]:
    return hook_entries(_scheduler_events())


def interval_for(frequency: str) -> int:
    """Nominal interval in seconds for a hooks.py frequency; unknown shapes fail closed."""
    if frequency in NAMED_INTERVALS:
        return NAMED_INTERVALS[frequency]
    if frequency == "* * * * *":
        return 60
    match = CRON_EVERY_N_MINUTES.match(frequency)
    if match is not None:
        return int(match.group(1)) * 60
    raise AssertionError(
        f"no interval rule for scheduler frequency {frequency!r}; "
        "extend interval_for and the registry"
    )


def _dict_of(source: str) -> ast.Dict:
    statement = ast.parse(source).body[0]
    if not isinstance(statement, ast.Assign):
        raise AssertionError("synthetic source must be an assignment")
    if not isinstance(statement.value, ast.Dict):
        raise AssertionError("synthetic source must assign a dict literal")
    return statement.value


def test_every_scheduler_hook_is_in_the_registry() -> None:
    hooked = {path for _, path in _hook_entries()}
    missing = sorted(hooked - set(scheduled_job_paths()))
    assert not missing, f"scheduler_events hooks missing from SCHEDULED_JOBS: {missing}"


def test_every_registry_entry_is_a_scheduler_hook() -> None:
    hooked = {path for _, path in _hook_entries()}
    stale = sorted(set(scheduled_job_paths()) - hooked)
    assert not stale, f"SCHEDULED_JOBS entries not in scheduler_events: {stale}"


def test_registry_frequency_and_interval_match_hooks() -> None:
    entries = _hook_entries()
    assert len(entries) == len(set(entries)), "a handler is listed twice in scheduler_events"
    frequency_of: dict[str, str] = {}
    for frequency, path in entries:
        assert path not in frequency_of, f"{path} is hooked under two frequencies"
        frequency_of[path] = frequency
    for job in SCHEDULED_JOBS:
        assert job.path in frequency_of, f"registry entry is not a hook: {job.path}"
        assert job.frequency == frequency_of[job.path], job.path
        assert job.interval_seconds == interval_for(job.frequency), job.path


def test_registry_has_no_duplicate_paths() -> None:
    paths = scheduled_job_paths()
    assert len(paths) == len(set(paths)), "acc_scheduler_registry lists a path twice"


def test_registry_entries_are_well_formed() -> None:
    for job in SCHEDULED_JOBS:
        assert isinstance(job, ScheduledJob), job
        assert job.path.startswith("ai_call_center."), job.path
        assert job.interval_seconds > 0, job.path
        assert job.purpose.strip(), job.path


def test_scheduler_hook_paths_resolve_to_module_level_functions() -> None:
    for _, path in _hook_entries():
        module, _, function = path.removeprefix("ai_call_center.").rpartition(".")
        source_file = PACKAGE / (module.replace(".", "/") + ".py")
        assert source_file.is_file(), path
        source = source_file.read_text(encoding="utf-8")
        pattern = rf"^(def {re.escape(function)}\(|{re.escape(function)} = )"
        assert re.search(pattern, source, re.MULTILINE), path


def test_hook_entries_reads_both_shapes_and_fails_closed() -> None:
    parsed = hook_entries(
        _dict_of('x = {"daily": ["a.b.c"], "cron": {"*/5 * * * *": ["a.d.e"]}}')
    )
    assert parsed == [("daily", "a.b.c"), ("*/5 * * * *", "a.d.e")]
    with pytest.raises(AssertionError):
        hook_entries(_dict_of('x = {"daily": "a.b.c"}'))
    with pytest.raises(AssertionError):
        hook_entries(_dict_of('x = {"daily": [f()]}'))
    with pytest.raises(AssertionError):
        hook_entries(_dict_of("x = {**y}"))
    assert interval_for("*/5 * * * *") == 300
    assert interval_for("* * * * *") == 60
    assert interval_for("daily") == 86400
    with pytest.raises(AssertionError):
        interval_for("0 3 * * *")
    with pytest.raises(AssertionError):
        interval_for("all")
