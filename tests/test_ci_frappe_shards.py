"""Behaviour tests for the Frappe test sharding (scripts/ci_frappe_shards.py).

The CI ``frappe-tests`` job runs 6 isolated shards, planned from the files on disk, so a PR never
edits a committed list. Nothing may be lost or run twice:

* every test module on disk (Frappe's discovery walk) is in exactly one shard: the partition is
  complete and disjoint;
* the partition is deterministic: the same files always give the same shards;
* each module's floor is its static count of ``test*`` methods defined in class bodies
  (a text scan), and the counts of real modules reproduce;
* timing hints (ci/frappe_timing_hints.json) only balance the shards: a module without a hint gets
  the median, a stale hint is ignored with a warning, and no hint changes a floor.
"""

import importlib.util
import json
import random
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "ci_frappe_shards.py"
HINTS = REPO / "ci" / "frappe_timing_hints.json"
STAMP = "2026-12-06T02:20:{:02d}.0000000Z "


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ci_frappe_shards", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["ci_frappe_shards"] = module
    spec.loader.exec_module(module)
    return module


# The 25-minute budget for one frappe-tests leg (two passes plus setup) is unchanged by the move
# from 4 to 6 shards; the per-shard cap for ONE pass is derived from it, never set separately.
TOTAL_BUDGET_S = 25 * 60
SETUP_BUDGET_S = 6 * 60
PER_SHARD_CAP_S = (TOTAL_BUDGET_S - SETUP_BUDGET_S) / 2  # 570 s per pass

shards = _load()
MODULES = shards.load_modules()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_every_module_on_disk_is_in_exactly_one_shard() -> None:
    discovered = shards.discover_modules()
    assert discovered, "no test modules found; the discovery walk is broken"
    assert sorted(MODULES) == discovered
    flat = [m for part in shards.assign(MODULES, shards.PLAN_SHARDS) for m in part]
    assert len(flat) == len(set(flat)), "a module is in two shards"
    assert sorted(flat) == discovered, "a test module on disk is in no shard"


def test_discovery_matches_frappes_walk_rules(tmp_path: Path) -> None:
    app = tmp_path / "myapp"
    files = [
        "myapp/tests/test_a.py",
        "myapp/tests/test_runner.py",  # skipped by Frappe
        "myapp/tests/helper.py",  # not a test file
        "myapp/tests/test_b.txt",  # not python
        "myapp/pkg/sub/test_c.py",  # nested directories are walked
        "myapp/.hidden/test_d.py",  # dot directories are skipped
        "myapp/public/test_e.py",  # skipped directory
        "myapp/node_modules/x/test_f.py",  # skipped directory
        "myapp/__pycache__/test_g.py",  # skipped directory
        "myapp/doctype/doctype/boilerplate/test_h.py",  # skipped boilerplate
    ]
    for rel in files:
        _write(tmp_path / rel, "")
    assert shards.discover_modules(app) == ["myapp.pkg.sub.test_c", "myapp.tests.test_a"]


@pytest.mark.parametrize("count", range(1, 9))
def test_partition_is_complete_and_disjoint_for_any_shard_count(count: int) -> None:
    parts = shards.assign(MODULES, count)
    assert len(parts) == count
    flat = [m for part in parts for m in part]
    assert len(flat) == len(set(flat)), "a module is in two shards"
    assert sorted(flat) == sorted(MODULES), "the union of the shards is not the full module list"
    assert all(part for part in parts), "a shard is empty"


def test_union_of_the_shard_lists_is_the_full_list_and_floors_add_up() -> None:
    rows = shards.shard_summary(MODULES)
    assert [r.shard for r in rows] == list(range(1, shards.PLAN_SHARDS + 1))
    union: list[str] = []
    for row in rows:
        union += row.modules
    assert sorted(union) == shards.discover_modules()
    assert len(union) == len(set(union)) == len(MODULES)
    assert sum(r.tests for r in rows) == sum(v.tests for v in MODULES.values())


def test_partition_is_deterministic_and_independent_of_input_order() -> None:
    baseline = shards.assign(MODULES, shards.PLAN_SHARDS)
    assert shards.assign(MODULES, shards.PLAN_SHARDS) == baseline
    items = list(MODULES.items())
    for seed in range(5):
        random.Random(seed).shuffle(items)  # noqa: S311 - deterministic test shuffle
        assert shards.assign(dict(items), shards.PLAN_SHARDS) == baseline


def test_shards_are_balanced_within_five_percent() -> None:
    rows = shards.shard_summary(MODULES)
    seconds = [r.seconds for r in rows]
    mean = sum(seconds) / len(seconds)
    assert max(seconds) <= mean * 1.05, seconds
    assert min(seconds) >= mean * 0.95, seconds
    # Predicted test time per pass, both passes, plus 6 minutes of setup stays within the target.
    assert 2 * max(seconds) + SETUP_BUDGET_S <= TOTAL_BUDGET_S
    # The same bound as a per-shard cap, derived from the unchanged 25-minute total budget.
    assert max(seconds) <= PER_SHARD_CAP_S


def test_static_count_reproduces_known_modules() -> None:
    counts = shards.count_all()
    assert counts["ai_call_center.tests.test_nod_mcp_allowlist"] == 66
    assert counts["ai_call_center.tests.test_kb_tkt2_guard"] == 31


def test_static_count_counts_indented_test_defs_only() -> None:
    source = """
import unittest


def test_module_level_function_is_not_counted():
    pass


class Base(unittest.TestCase):
    def test_one(self):
        pass

    def helper(self):  # not a test
        pass

    async def test_two(self):
        pass

    def testing_prefix_counts(self):
        pass

    def check_is_not_counted(self):
        pass
"""
    # test_one, test_two and testing_prefix_counts; the module-level function and helpers are not.
    assert shards.count_test_methods(source) == 3


def test_real_repo_total_is_the_sum_and_not_below_the_old_manifest_total() -> None:
    counts = shards.count_all()
    assert sum(counts.values()) == sum(m.tests for m in MODULES.values())
    # 2015 was the total of the hand-maintained manifest this replaces; a drop this large means
    # test methods vanished or the counter broke, and must be looked at.
    assert sum(counts.values()) >= 2015


def test_a_module_with_no_test_methods_fails_closed() -> None:
    with pytest.raises(shards.ShardError, match=re.escape("app.tests.test_empty has no test")):
        shards.build_modules({"app.tests.test_empty": 0}, {})


def test_module_without_a_hint_gets_the_median_weight() -> None:
    counts = {"app.tests.test_a": 2, "app.tests.test_b": 3, "app.tests.test_c": 4}
    hints = {"app.tests.test_a": 10.0, "app.tests.test_b": 31.0}
    modules = shards.build_modules(counts, hints)
    assert modules["app.tests.test_c"].seconds == 20.5  # the median of 10 and 31
    assert modules["app.tests.test_c"].tests == 4  # the floor is never taken from a hint
    assert modules["app.tests.test_a"].seconds == 10.0


def test_with_no_hints_every_module_gets_the_same_default_weight() -> None:
    modules = shards.build_modules({"app.tests.test_a": 1, "app.tests.test_b": 5}, {})
    assert {m.seconds for m in modules.values()} == {0.0}


def test_a_stale_hint_is_ignored_with_a_warning(capsys: pytest.CaptureFixture[str]) -> None:
    modules = shards.build_modules(
        {"app.tests.test_a": 1}, {"app.tests.test_a": 2.0, "app.tests.test_gone": 9.0}
    )
    assert list(modules) == ["app.tests.test_a"]
    assert modules["app.tests.test_a"].seconds == 2.0
    assert "ignoring timing hint for app.tests.test_gone" in capsys.readouterr().err


def test_a_stale_hint_never_changes_the_partition() -> None:
    counts = {f"app.tests.test_{i:02d}": i + 1 for i in range(12)}
    hints = {f"app.tests.test_{i:02d}": float(i * 7 % 5) for i in range(12)}
    clean = shards.build_modules(counts, hints)
    stale = shards.build_modules(counts, {**hints, "app.tests.test_gone": 99.0})
    assert shards.assign(stale, 3) == shards.assign(clean, 3)


def test_missing_hints_file_means_no_hints(tmp_path: Path) -> None:
    assert shards.load_hints(tmp_path / "absent.json") == {}


def test_committed_timing_hints_load() -> None:
    assert shards.load_hints(HINTS)


def test_hints_file_is_validated_strictly(tmp_path: Path) -> None:
    good = json.loads(HINTS.read_text(encoding="utf-8"))
    bad_docs: list[Any] = [
        {**good, "version": 2},
        {**good, "modules": []},
        {**good, "modules": {"m": {"seconds": -1}}},
        {**good, "modules": {"m": {"seconds": "1"}}},
        {**good, "modules": {"m": {"seconds": True}}},
        {**good, "modules": {"m": 3}},
    ]
    for i, doc in enumerate(bad_docs):
        path = tmp_path / f"hints{i}.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        with pytest.raises(shards.ShardError):
            shards.load_hints(path)


def test_plan_inputs_come_from_the_files_on_disk(tmp_path: Path) -> None:
    app = tmp_path / "myapp"
    _write(
        app / "tests" / "test_a.py",
        "import unittest\n\n\nclass TA(unittest.TestCase):\n    def test_x(self):\n        pass\n",
    )
    _write(
        app / "tests" / "test_b.py",
        "import unittest\n\n\nclass TB(unittest.TestCase):\n"
        "    def test_x(self):\n        pass\n\n    def test_y(self):\n        pass\n",
    )
    # A new test module needs no committed list: it is planned from its file alone.
    modules = shards.load_modules(app, tmp_path / "absent.json")
    assert {name: info.tests for name, info in modules.items()} == {
        "myapp.tests.test_a": 1,
        "myapp.tests.test_b": 2,
    }


def test_no_hand_maintained_floor_or_manifest_remains() -> None:
    assert not (REPO / "ci" / "frappe_min_tests.txt").exists()
    assert not (REPO / "ci" / "frappe_shards.json").exists()


def test_hints_source_note_is_plain_text() -> None:
    # The note is free text that no code reads. A pasted Windows path once left a JSON ``\f``
    # escape (a form feed) in it, so keep it printable and free of backslashes.
    data = json.loads(HINTS.read_text(encoding="utf-8"))
    source = data["source"]
    assert isinstance(source, str)
    bad = [hex(ord(c)) for c in source if not c.isprintable()]
    assert source.isprintable(), f"non-printable code points in source: {bad}"
    assert "\\" not in source


def test_select_rejects_out_of_range_shards() -> None:
    for bad in (0, shards.PLAN_SHARDS + 1, -1):
        with pytest.raises(shards.ShardError):
            shards.select(MODULES, bad)


def test_plan_writes_the_shard_module_list_and_floor(tmp_path: Path) -> None:
    for index in range(1, shards.PLAN_SHARDS + 1):
        out = tmp_path / str(index)
        assert shards.main(["plan", "--shard", str(index), "--out", str(out)]) == 0
        row = shards.select(MODULES, index)
        assert (out / "modules.txt").read_text(encoding="utf-8").split() == row.modules
        assert int((out / "min_tests.txt").read_text(encoding="utf-8")) == row.tests


def _synthetic_modules(counts: dict[str, int]) -> dict[str, Any]:
    return {m: shards.ModuleInfo(n, 1.0) for m, n in counts.items()}


def _fake_command(rc: int, ran: int) -> list[str]:
    code = (
        f"print('-' * 70); print('Ran {ran} tests in 0.1s'); print(); print('OK');"
        f" raise SystemExit({rc})"
    )
    return [sys.executable, "-c", code]


def test_run_shard_runs_every_module_and_logs_all_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    modules = _synthetic_modules({"app.tests.test_a": 2, "app.tests.test_b": 3})
    log = tmp_path / "run.log"
    seen: list[str] = []

    def command(module: str) -> list[str]:
        seen.append(module)
        return _fake_command(0, 2 if module.endswith("_a") else 3)

    assert shards.run_shard(modules, 1, command, tmp_path, log, shards=1) == 0
    assert seen == ["app.tests.test_a", "app.tests.test_b"]
    assert log.read_text(encoding="utf-8").count("Ran ") == 2
    assert "Ran 2 tests" in capsys.readouterr().out


def test_run_shard_keeps_going_after_a_failure_and_reports_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    modules = _synthetic_modules({"app.tests.test_a": 2, "app.tests.test_b": 3})
    seen: list[str] = []

    def command(module: str) -> list[str]:
        seen.append(module)
        return _fake_command(1 if module.endswith("_a") else 0, 3)

    rc = shards.run_shard(modules, 1, command, tmp_path, tmp_path / "r.log", shards=1)
    assert rc == 1
    assert seen == ["app.tests.test_a", "app.tests.test_b"], "later modules must still run"
    assert "app.tests.test_a: bench run-tests exited 1" in capsys.readouterr().err


def test_run_shard_fails_when_a_module_runs_fewer_tests_than_its_floor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    modules = _synthetic_modules({"app.tests.test_a": 5})
    rc = shards.run_shard(
        modules, 1, lambda _m: _fake_command(0, 4), tmp_path, tmp_path / "r.log", shards=1
    )
    assert rc == 1
    assert "app.tests.test_a: ran 4 tests, at least 5 required" in capsys.readouterr().err
    # More tests than the floor is fine (new tests are added before their floor is counted).
    passing = _fake_command(0, 6)
    log = tmp_path / "s.log"
    assert shards.run_shard(modules, 1, lambda _m: passing, tmp_path, log, shards=1) == 0


def test_bench_command_runs_one_module_of_the_app() -> None:
    assert shards.bench_command("site.localhost", "ai_call_center.tests.test_x") == [
        "bench",
        "--site",
        "site.localhost",
        "run-tests",
        "--app",
        "ai_call_center",
        "--module",
        "ai_call_center.tests.test_x",
    ]


def test_count_ran_sums_blocks_and_ignores_ansi() -> None:
    sep = "-" * 70
    text = f"{sep}\nRan 3 tests in 1.0s\n\nOK\n\x1b[1m{sep}\nRan 1 test in 0.5s\n\nOK\n"
    assert shards.count_ran(text) == 4
    assert shards.count_ran("nothing here") == 0


def _stamped(lines: list[str]) -> str:
    return "\n".join(STAMP.format(i) + line for i, line in enumerate(lines))


def test_profile_attributes_wall_clock_gaps_to_the_owning_module() -> None:
    mark = "   \x1b[32m ✔ \x1b[0m "
    log = _stamped(
        [
            "Running 3 unspecified-category tests for ai_call_center",  # t=0
            "ai_call_center.tests.test_a.Cls",  # 1
            mark + "test_one \x1b[31m (2.0s)\x1b[0m",  # 2 -> 2 s to test_a
            mark + "test_two",  # 3 -> 1 s
            "ai_call_center.tests.test_b.Cls",  # 4
            mark + "test_three",  # 5 -> 2 s to test_b
            "Ran 3 tests in 5.0s",
        ]
    )
    assert shards.profile_log(log) == {
        "ai_call_center.tests.test_a": (2, 3.0),
        "ai_call_center.tests.test_b": (1, 2.0),
    }
    # Only modules that exist on disk become hints: test_b is not in the known list here.
    hints = shards.build_hints([log, log], "test", ["ai_call_center.tests.test_a"])
    assert hints["modules"] == {"ai_call_center.tests.test_a": {"seconds": 3.0}}
