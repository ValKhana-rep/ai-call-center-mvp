"""Coverage proof and behaviour tests for the Frappe test sharding (scripts/ci_frappe_shards.py).

The CI ``frappe-tests`` job runs 6 isolated shards. Nothing may be lost or run twice:

* the manifest (ci/frappe_shards.json) names exactly the test modules Frappe's discovery finds on
  disk, so a new or deleted test file is caught here and by the ``plan`` step in CI;
* the partition is deterministic, complete and disjoint, so the union of the shard module lists
  equals the full unsharded list, each module exactly once;
* the per-shard floors (sum of manifest test counts) add up to the global floor in
  ci/frappe_min_tests.txt, so the shards together can never run fewer tests than the old
  single job did.
"""

import importlib.util
import json
import random
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "ci_frappe_shards.py"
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
MANIFEST = shards.load_manifest()
MODULES = MANIFEST.modules


def test_manifest_names_exactly_the_test_modules_on_disk() -> None:
    discovered = shards.discover_modules()
    assert discovered, "no test modules found; the discovery walk is broken"
    assert sorted(MODULES) == discovered
    shards.verify(MANIFEST, discovered)


def test_verify_fails_closed_on_a_new_or_deleted_test_module() -> None:
    discovered = shards.discover_modules()
    with pytest.raises(
        shards.ShardError, match=r"would NOT be sharded\): ai_call_center\.tests\.test_new"
    ):
        shards.verify(MANIFEST, [*discovered, "ai_call_center.tests.test_new"])
    with pytest.raises(shards.ShardError, match="in the manifest but not on disk"):
        shards.verify(MANIFEST, discovered[1:])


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
        path = tmp_path / "myapp" / Path(rel).relative_to("myapp")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    assert shards.discover_modules(app) == ["myapp.pkg.sub.test_c", "myapp.tests.test_a"]


@pytest.mark.parametrize("count", range(1, 9))
def test_partition_is_complete_and_disjoint_for_any_shard_count(count: int) -> None:
    parts = shards.assign(MODULES, count)
    assert len(parts) == count
    flat = [m for part in parts for m in part]
    assert len(flat) == len(set(flat)), "a module is in two shards"
    assert sorted(flat) == sorted(MODULES), "the union of the shards is not the full module list"
    assert all(part for part in parts), "a shard is empty"


def test_union_of_the_six_shard_lists_equals_the_full_unsharded_list() -> None:
    rows = shards.shard_summary(MANIFEST)
    assert [r.shard for r in rows] == [1, 2, 3, 4, 5, 6]
    union: list[str] = []
    for row in rows:
        union += row.modules
    assert sorted(union) == shards.discover_modules()
    assert len(union) == len(set(union)) == len(MODULES)
    assert sum(r.tests for r in rows) == sum(v.tests for v in MODULES.values())


def test_partition_is_deterministic_and_independent_of_input_order() -> None:
    baseline = shards.assign(MODULES, 6)
    assert shards.assign(MODULES, 6) == baseline
    items = list(MODULES.items())
    for seed in range(5):
        random.Random(seed).shuffle(items)  # noqa: S311 - deterministic test shuffle
        assert shards.assign(dict(items), 6) == baseline


def test_shard_floors_sum_to_the_global_floor() -> None:
    floor = int((REPO / "ci" / "frappe_min_tests.txt").read_text(encoding="utf-8"))
    rows = shards.shard_summary(MANIFEST)
    total = sum(r.tests for r in rows)
    # The shard floors must sum to exactly the single job's floor: drift in either direction
    # (fewer tests, or a stale global floor) is a mismatch to fix on purpose.
    assert total == floor, f"manifest counts {total} tests, the global floor is {floor}"
    assert all(r.tests >= 1 for r in rows)


def test_shards_are_balanced_within_five_percent() -> None:
    rows = shards.shard_summary(MANIFEST)
    seconds = [r.seconds for r in rows]
    mean = sum(seconds) / len(seconds)
    assert max(seconds) <= mean * 1.05, seconds
    assert min(seconds) >= mean * 0.95, seconds
    # Predicted test time per pass, both passes, plus 6 minutes of setup stays within the target.
    assert 2 * max(seconds) + SETUP_BUDGET_S <= TOTAL_BUDGET_S
    # The same bound as a per-shard cap, derived from the unchanged 25-minute total budget.
    assert max(seconds) <= PER_SHARD_CAP_S


def test_manifest_is_validated_strictly(tmp_path: Path) -> None:
    good = json.loads((REPO / "ci" / "frappe_shards.json").read_text(encoding="utf-8"))
    bad_docs = [
        {**good, "version": 2},
        {**good, "shards": 0},
        {**good, "shards": True},
        {**good, "modules": {}},
        {**good, "modules": {"m": {"tests": -1, "seconds": 1}}},
        {**good, "modules": {"m": {"tests": 1, "seconds": "1"}}},
        {**good, "modules": {"m": {"tests": True, "seconds": 1}}},
        {**good, "modules": {"m": 3}},
    ]
    for i, doc in enumerate(bad_docs):
        path = tmp_path / f"m{i}.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        with pytest.raises(shards.ShardError):
            shards.load_manifest(path)
    with pytest.raises(shards.ShardError):
        shards.load_manifest(tmp_path / "missing.json")


def test_manifest_source_note_is_plain_text() -> None:
    # The note is free text that no code reads. A pasted Windows path once left a JSON ``\f``
    # escape (a form feed) in it, so keep it printable and free of backslashes.
    data = json.loads((REPO / "ci" / "frappe_shards.json").read_text(encoding="utf-8"))
    source = data["source"]
    assert isinstance(source, str)
    bad = [hex(ord(c)) for c in source if not c.isprintable()]
    assert source.isprintable(), f"non-printable code points in source: {bad}"
    assert "\\" not in source


def test_select_rejects_out_of_range_shards() -> None:
    for bad in (0, 7, -1):
        with pytest.raises(shards.ShardError):
            shards.select(MANIFEST, bad)


def test_plan_writes_the_shard_module_list_and_floor(tmp_path: Path) -> None:
    for index in range(1, 7):
        out = tmp_path / str(index)
        assert shards.main(["plan", "--shard", str(index), "--out", str(out)]) == 0
        row = shards.select(MANIFEST, index)
        assert (out / "modules.txt").read_text(encoding="utf-8").split() == row.modules
        assert int((out / "min_tests.txt").read_text(encoding="utf-8")) == row.tests


def test_plan_fails_closed_when_the_manifest_is_stale(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stale = json.loads((REPO / "ci" / "frappe_shards.json").read_text(encoding="utf-8"))
    stale["modules"].pop("ai_call_center.tests.test_api")
    path = tmp_path / "stale.json"
    path.write_text(json.dumps(stale), encoding="utf-8")
    args = ["--manifest", str(path), "plan", "--shard", "1", "--out", str(tmp_path / "o")]
    assert shards.main(args) == 1
    assert "would NOT be sharded): ai_call_center.tests.test_api" in capsys.readouterr().err
    assert not (tmp_path / "o").exists()


@pytest.mark.parametrize("tests", [0, -1, "3", 1.5, None])
def test_manifest_rejects_a_module_floor_below_one(tmp_path: Path, tests: object) -> None:
    data = json.loads((REPO / "ci" / "frappe_shards.json").read_text(encoding="utf-8"))
    data["modules"]["ai_call_center.tests.test_api"]["tests"] = tests
    path = tmp_path / "floor.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(shards.ShardError, match="test_api"):
        shards.load_manifest(path)


@pytest.mark.parametrize("count", [1, 4, 5, 8])
def test_plan_fails_closed_unless_the_manifest_shard_count_is_six(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], count: int
) -> None:
    data = json.loads((REPO / "ci" / "frappe_shards.json").read_text(encoding="utf-8"))
    data["shards"] = count
    path = tmp_path / "count.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    args = ["--manifest", str(path), "plan", "--shard", "1", "--out", str(tmp_path / "o")]
    assert shards.main(args) == 1
    assert f"manifest shard count is {count}" in capsys.readouterr().err
    assert not (tmp_path / "o").exists()


def _synthetic_manifest(counts: dict[str, int]) -> object:
    return shards.Manifest(1, {m: shards.ModuleInfo(n, 1.0) for m, n in counts.items()})


def _fake_command(rc: int, ran: int) -> list[str]:
    code = (
        f"print('-' * 70); print('Ran {ran} tests in 0.1s'); print(); print('OK');"
        f" raise SystemExit({rc})"
    )
    return [sys.executable, "-c", code]


def test_run_shard_runs_every_module_and_logs_all_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = _synthetic_manifest({"app.tests.test_a": 2, "app.tests.test_b": 3})
    log = tmp_path / "run.log"
    seen: list[str] = []

    def command(module: str) -> list[str]:
        seen.append(module)
        return _fake_command(0, 2 if module.endswith("_a") else 3)

    assert shards.run_shard(manifest, 1, command, tmp_path, log) == 0
    assert seen == ["app.tests.test_a", "app.tests.test_b"]
    assert log.read_text(encoding="utf-8").count("Ran ") == 2
    assert "Ran 2 tests" in capsys.readouterr().out


def test_run_shard_keeps_going_after_a_failure_and_reports_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = _synthetic_manifest({"app.tests.test_a": 2, "app.tests.test_b": 3})
    seen: list[str] = []

    def command(module: str) -> list[str]:
        seen.append(module)
        return _fake_command(1 if module.endswith("_a") else 0, 3)

    assert shards.run_shard(manifest, 1, command, tmp_path, tmp_path / "r.log") == 1
    assert seen == ["app.tests.test_a", "app.tests.test_b"], "later modules must still run"
    assert "app.tests.test_a: bench run-tests exited 1" in capsys.readouterr().err


def test_run_shard_fails_when_a_module_runs_fewer_tests_than_the_manifest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = _synthetic_manifest({"app.tests.test_a": 5})
    rc = shards.run_shard(manifest, 1, lambda _m: _fake_command(0, 4), tmp_path, tmp_path / "r.log")
    assert rc == 1
    assert "ran 4 tests, manifest requires at least 5" in capsys.readouterr().err
    # More tests than the manifest is fine (new tests are added before the manifest is refreshed).
    assert (
        shards.run_shard(manifest, 1, lambda _m: _fake_command(0, 6), tmp_path, tmp_path / "s.log")
        == 0
    )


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
    built = shards.build_manifest([log, log], 4, "test")
    modules = built["modules"]
    assert modules["ai_call_center.tests.test_a"] == {"tests": 2, "seconds": 3.0}
    # A module with no profile data (or zero tests) fails closed instead of getting floor 0.
    with pytest.raises(shards.ShardError, match="test_empty"):
        shards.build_manifest([log, log], 4, "test", ["ai_call_center.tests.test_empty"])
