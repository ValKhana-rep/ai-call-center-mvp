"""Deterministic sharding of the ``ai_call_center`` Frappe test suite for CI (phase G).

The CI ``frappe-tests`` job is a matrix of ``PLAN_SHARDS`` legs. Each leg owns its own runner,
MariaDB, Redis, bench and site, and runs ONLY its share of the test modules, twice (fresh site,
then the same site again), followed by the strict zero-residual-rows check. This script decides
which modules a leg runs and drives the runs.

Nothing about the test modules is committed. Everything is read from the files on disk when the
job runs, so a PR that adds, removes or changes a test never edits a shared list:

* Modules: every ``test_*.py`` below the app, found with Frappe's own walk rules
  (``discover_modules``).
* Floors: each module must run at least its static test-method count (``count_test_methods``:
  Python ``ast``, unittest's collection rules). ``plan`` writes the shard's floor, the sum over
  its modules; ``run`` checks each module against its own count.
* Balance: ``ci/frappe_timing_hints.json`` holds OPTIONAL measured seconds per module. They only
  steer the partition. A module without a hint gets the median hinted time; a hint for a module
  that no longer exists is ignored with a warning. Hints never change which tests run or a floor.
* ``assign`` is longest-processing-time-first over those weights: sorted by (weight desc, module
  name), each module goes to the currently lightest shard (lowest index on ties), then a
  deterministic local improvement. No randomness, no clock, no filesystem order: the same files
  always yield the same partition.
* ``run`` executes one ``bench run-tests --app APP --module MODULE`` per module and requires each
  to run at least its floor, so no test inside a module can be lost either.

Usage (see ``.github/workflows/ci.yml``)::

    python3 scripts/ci_frappe_shards.py plan --shard N --out DIR
    python3 scripts/ci_frappe_shards.py run --shard N --site SITE --bench-dir DIR --log FILE
    python3 scripts/ci_frappe_shards.py table
    python3 scripts/ci_frappe_shards.py profile LOG [LOG ...]   # prints refreshed timing hints
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TextIO

REPO = Path(__file__).resolve().parents[1]
HINTS = REPO / "ci" / "frappe_timing_hints.json"
APP = "ai_call_center"
PLAN_SHARDS = 6  # the ci.yml matrix runs exactly these shards
APP_PATH = REPO / "apps" / APP / APP
# Every `bench run-tests` invocation boots Frappe and the test environment (about 1 s in CI run
# 47597190855); it is part of a module's cost when each module is its own invocation.
INVOCATION_OVERHEAD_S = 1.0
# Frappe skips these while walking the app for tests (frappe/testing/discovery.py).
SKIPPED_DIRS = ("node_modules", "locals", "public", "__pycache__")
SKIPPED_FILES = ("test_runner.py",)
# unittest runs every callable whose name starts with this prefix (its default testMethodPrefix).
TEST_PREFIX = "test"
TESTCASE_SUFFIX = "TestCase"

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
RAN_RE = re.compile(r"^Ran (\d+) tests? in [0-9]+(?:\.[0-9]+)?s$")
MODULE_HEADER_RE = re.compile(rf"^({re.escape(APP)}\.tests\.\S+?)\.\w+$")
STAMP_RE = re.compile(r"^(\d{4}-\d\d-\d\dT[\d:.]+)Z ?")
RUNNING_RE = re.compile(r"^Running \d+ \S+ tests for ")
PASS_MARK_RE = re.compile(r"^\s+✔")


class ShardError(Exception):
    """A fail-closed condition: the message is printed and the process exits 1."""


def _warn(message: str) -> None:
    print(f"warning: {message}", file=sys.stderr)


# --- discovery and static counting ----------------------------------------------------------


def discover_modules(app_path: Path = APP_PATH) -> list[str]:
    """Dotted names of every test module Frappe would run for the app (sorted)."""
    modules: list[str] = []
    for path, folders, files in os.walk(app_path):
        folders[:] = [f for f in folders if not f.startswith(".") and f not in SKIPPED_DIRS]
        if os.sep.join(["doctype", "doctype", "boilerplate"]) in path:
            continue
        for name in files:
            if name.startswith("test_") and name.endswith(".py") and name not in SKIPPED_FILES:
                rel = (Path(path) / name).relative_to(app_path.parent)
                modules.append(".".join((*rel.parent.parts, rel.stem)))
    return sorted(modules)


def module_path(module: str, app_path: Path = APP_PATH) -> Path:
    return app_path.parent.joinpath(*module.split(".")).with_suffix(".py")


def _base_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def count_test_methods(source: str) -> int:
    """The number of test methods unittest collects from one module's source, read statically.

    unittest runs every callable whose name starts with ``test`` in each TestCase subclass of a
    module. A top-level class counts as a TestCase when one of its bases is named ``*TestCase`` or
    is an earlier counting class of the same module. A name defined twice in one class counts once,
    as Python keeps only the later definition. Anything this cannot see is left out, so the count
    can be lower than what runs but never demands a test that does not run.
    """
    case_classes: set[str] = set()
    total = 0
    for node in ast.parse(source).body:
        if not isinstance(node, ast.ClassDef):
            continue
        is_case = any(
            _base_name(base).endswith(TESTCASE_SUFFIX) or _base_name(base) in case_classes
            for base in node.bases
        )
        if not is_case:
            continue
        case_classes.add(node.name)
        total += len(
            {
                item.name
                for item in node.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                and item.name.startswith(TEST_PREFIX)
            }
        )
    return total


def count_all(app_path: Path = APP_PATH) -> dict[str, int]:
    """Static test-method count for every discovered test module."""
    return {
        module: count_test_methods(module_path(module, app_path).read_text(encoding="utf-8"))
        for module in discover_modules(app_path)
    }


# --- timing hints, weights and partition ----------------------------------------------------


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def load_hints(path: Path = HINTS) -> dict[str, float]:
    """Measured seconds per module from the optional hints file. No file means no hints."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ShardError(f"cannot read timing hints {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ShardError(f"{path}: expected an object with version 1")
    raw = data.get("modules")
    if not isinstance(raw, dict):
        raise ShardError(f"{path}: 'modules' must be an object")
    hints: dict[str, float] = {}
    for name, info in raw.items():
        seconds = info.get("seconds") if isinstance(info, dict) else None
        if not _is_number(seconds) or seconds < 0:
            raise ShardError(f"{path}: module {name!r} needs a number 'seconds' >= 0")
        hints[str(name)] = float(seconds)
    return hints


@dataclass(frozen=True)
class ModuleInfo:
    tests: int  # the floor: the static test-method count
    seconds: float  # the measured hint, or the default for a module without one

    @property
    def weight(self) -> float:
        return self.seconds + INVOCATION_OVERHEAD_S


@dataclass(frozen=True)
class ShardPlan:
    shard: int
    modules: list[str]
    tests: int
    seconds: float


def median(values: Sequence[float]) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


def build_modules(counts: Mapping[str, int], hints: Mapping[str, float]) -> dict[str, ModuleInfo]:
    """Every module on disk with its floor and its balancing time.

    A hint for a module that is not on disk is ignored with a warning. A module without a hint
    gets the median of the hints that do match a module on disk (0 when there are none).
    """
    for module in sorted(set(hints) - set(counts)):
        _warn(f"ignoring timing hint for {module}: no such test module on disk")
    for module in sorted(counts):
        if counts[module] < 1:
            raise ShardError(
                f"{module} has no test methods; a module without a floor cannot be checked"
            )
    default = median([hints[m] for m in counts if m in hints])
    return {
        module: ModuleInfo(counts[module], hints.get(module, default))
        for module in sorted(counts)
    }


def load_modules(app_path: Path = APP_PATH, hints_path: Path = HINTS) -> dict[str, ModuleInfo]:
    return build_modules(count_all(app_path), load_hints(hints_path))


def assign(modules: Mapping[str, ModuleInfo], shards: int) -> list[list[str]]:
    """Longest-processing-time-first partition, then a deterministic local improvement.

    The improvement moves or swaps modules out of the heaviest shard while that lowers the peak. The
    result is complete and disjoint; no randomness, clock or filesystem order."""
    if shards < 1:
        raise ShardError("shard count must be at least 1")
    order = sorted(modules, key=lambda m: (-modules[m].weight, m))
    loads = [0.0] * shards
    parts: list[list[str]] = [[] for _ in range(shards)]
    for name in order:
        target = min(range(shards), key=lambda i: (loads[i], i))
        parts[target].append(name)
        loads[target] += modules[name].weight
    _improve(parts, loads, modules)
    return [sorted(p) for p in parts]


def _improve(parts: list[list[str]], loads: list[float], modules: Mapping[str, ModuleInfo]) -> None:
    """In place: repeat the best move or swap out of the heaviest shard (lowest index on ties).

    Only a step that strictly lowers the peak load is taken, so the loop ends. A candidate is ranked
    by (new peak, sum of squared loads, other shard, module names)."""
    epsilon = 1e-9
    while True:
        heavy = max(range(len(parts)), key=lambda i: (loads[i], -i))
        peak_now = loads[heavy]
        best: tuple[float, float, int, str, str] | None = None
        best_move: tuple[int, str, str | None] | None = None
        for other in range(len(parts)):
            if other == heavy:
                continue
            for a in sorted(parts[heavy]):
                for b in (None, *sorted(parts[other])):
                    delta = modules[a].weight - (modules[b].weight if b else 0.0)
                    if delta <= epsilon:
                        continue  # the heavy shard must lose weight
                    trial = list(loads)
                    trial[heavy] -= delta
                    trial[other] += delta
                    peak = max(trial)
                    if peak >= peak_now - epsilon:
                        continue
                    key = (peak, sum(x * x for x in trial), other, a, b or "")
                    if best is None or key < best:
                        best, best_move = key, (other, a, b)
        if best_move is None:
            return
        other, a, b = best_move
        delta = modules[a].weight - (modules[b].weight if b else 0.0)
        parts[heavy].remove(a)
        parts[other].append(a)
        if b:
            parts[other].remove(b)
            parts[heavy].append(b)
        loads[heavy] -= delta
        loads[other] += delta


def shard_summary(modules: Mapping[str, ModuleInfo], shards: int = PLAN_SHARDS) -> list[ShardPlan]:
    return [
        ShardPlan(
            shard=index,
            modules=mods,
            tests=sum(modules[m].tests for m in mods),
            seconds=round(sum(modules[m].weight for m in mods), 1),
        )
        for index, mods in enumerate(assign(modules, shards), start=1)
    ]


def select(modules: Mapping[str, ModuleInfo], shard: int, shards: int = PLAN_SHARDS) -> ShardPlan:
    rows = shard_summary(modules, shards)
    if not 1 <= shard <= len(rows):
        raise ShardError(f"shard must be between 1 and {len(rows)}, got {shard}")
    return rows[shard - 1]


# --- running a shard ------------------------------------------------------------------------


def bench_command(site: str, module: str) -> list[str]:
    return ["bench", "--site", site, "run-tests", "--app", APP, "--module", module]


def count_ran(output: str) -> int:
    """Sum of every ``Ran N tests`` line in a ``bench run-tests`` output."""
    total = 0
    for line in output.splitlines():
        m = RAN_RE.fullmatch(ANSI_RE.sub("", line).rstrip())
        if m:
            total += int(m.group(1))
    return total


def run_module(command: Sequence[str], cwd: Path, log: TextIO) -> tuple[int, str]:
    """Run one command, streaming merged output to stdout and the log; return (rc, output)."""
    chunks: list[str] = []
    with subprocess.Popen(  # noqa: S603
        list(command),
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    ) as proc:
        for line in proc.stdout or ():
            sys.stdout.write(line)
            sys.stdout.flush()
            log.write(line)
            chunks.append(line)
        rc = proc.wait()
    sys.stdout.flush()
    return rc, "".join(chunks)


def run_shard(
    modules: Mapping[str, ModuleInfo],
    shard: int,
    make_command: Callable[[str], list[str]],
    bench_dir: Path,
    log_path: Path,
    shards: int = PLAN_SHARDS,
) -> int:
    """Run every module of the shard; every module runs even after an earlier failure."""
    names = select(modules, shard, shards).modules
    failures: list[str] = []
    ran_total = 0
    started = time.monotonic()
    with log_path.open("a", encoding="utf-8") as log:
        for module in names:
            expected = modules[module].tests
            print(f"::group::shard {shard}: {module} (expect >= {expected} tests)", flush=True)
            t0 = time.monotonic()
            rc, output = run_module(make_command(module), bench_dir, log)
            ran = count_ran(output)
            ran_total += ran
            print(f"::endgroup::\n{module}: rc={rc} ran={ran} in {time.monotonic() - t0:.0f}s")
            if rc != 0:
                failures.append(f"{module}: bench run-tests exited {rc}")
            elif ran < expected:
                failures.append(f"{module}: ran {ran} tests, at least {expected} required")
    print(
        f"shard {shard}: {len(names)} modules, {ran_total} tests, "
        f"{time.monotonic() - started:.0f}s, {len(failures)} failing"
    )
    for failure in failures:
        print(f"Error: {failure}", file=sys.stderr)
    return 1 if failures else 0


# --- profiling (refreshes the timing hints only) --------------------------------------------


def profile_log(text: str) -> dict[str, tuple[int, float]]:
    """Per module (tests, seconds) from one timestamped ``bench run-tests`` Actions log.

    Seconds are the wall-clock gaps between consecutive passing-test lines, attributed to the
    module the line belongs to, so setup and teardown time is charged to the module that owns it.
    """
    result: dict[str, tuple[int, float]] = {}
    current: str | None = None
    previous: datetime | None = None
    for raw in text.splitlines():
        stamp = STAMP_RE.match(raw)
        if not stamp:
            continue
        when = datetime.fromisoformat(stamp.group(1)[:26])
        line = ANSI_RE.sub("", raw[stamp.end() :]).rstrip()
        if RUNNING_RE.match(line):
            previous = when
        elif header := MODULE_HEADER_RE.match(line):
            current = header.group(1)
        elif PASS_MARK_RE.match(line) and current is not None and previous is not None:
            tests, seconds = result.get(current, (0, 0.0))
            result[current] = (tests + 1, seconds + (when - previous).total_seconds())
            previous = when
        elif RAN_RE.match(line):
            current = None
    return result


def build_hints(logs: Sequence[str], source: str, known: Iterable[str]) -> dict[str, object]:
    """Timing hints (mean seconds over the logs) for the modules in ``known`` that were profiled."""
    profiles = [profile_log(text) for text in logs]
    profiled = {module for p in profiles for module in p}
    modules: dict[str, dict[str, float]] = {}
    for name in sorted(profiled & set(known)):
        secs = [p[name][1] for p in profiles if name in p]
        modules[name] = {"seconds": round(sum(secs) / len(secs), 1)}
    return {"version": 1, "source": source, "modules": modules}


# --- CLI ------------------------------------------------------------------------------------


def _cmd_table(modules: Mapping[str, ModuleInfo]) -> int:
    rows = shard_summary(modules)
    for row in rows:
        print(
            f"shard {row.shard}: {len(row.modules)} modules, {row.tests} tests, "
            f"predicted {row.seconds} s per pass"
        )
        for m in row.modules:
            print(f"    {m}")
    print(f"total: {sum(row.tests for row in rows)} tests")
    return 0


def _cmd_plan(modules: Mapping[str, ModuleInfo], shard: int, out: Path) -> int:
    chosen = select(modules, shard)
    if not chosen.modules or chosen.tests < 1:
        raise ShardError(f"shard {shard} would run no tests")
    out.mkdir(parents=True, exist_ok=True)
    (out / "modules.txt").write_text("\n".join(chosen.modules) + "\n", encoding="utf-8")
    (out / "min_tests.txt").write_text(f"{chosen.tests}\n", encoding="utf-8")
    print(
        f"shard {shard}/{PLAN_SHARDS}: {len(chosen.modules)} modules, "
        f"floor {chosen.tests} tests, predicted {chosen.seconds} s per pass"
    )
    for module in chosen.modules:
        print(f"  {module}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    parser.add_argument("--hints", type=Path, default=HINTS, help="optional timing hints file")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("table")
    plan = sub.add_parser("plan")
    plan.add_argument("--shard", type=int, required=True)
    plan.add_argument("--out", type=Path, required=True)
    run = sub.add_parser("run")
    run.add_argument("--shard", type=int, required=True)
    run.add_argument("--site", required=True)
    run.add_argument("--bench-dir", type=Path, required=True)
    run.add_argument("--log", type=Path, required=True)
    prof = sub.add_parser("profile")
    prof.add_argument("logs", nargs="+", type=Path)
    prof.add_argument("--source", default="regenerated from CI logs")
    args = parser.parse_args(argv)
    try:
        if args.command == "profile":
            texts = [p.read_text(encoding="utf-8", errors="replace") for p in args.logs]
            hints = build_hints(texts, args.source, discover_modules())
            print(json.dumps(hints, indent=2))
            return 0
        modules = load_modules(APP_PATH, args.hints)
        if args.command == "table":
            return _cmd_table(modules)
        if args.command == "plan":
            return _cmd_plan(modules, args.shard, args.out)
        return run_shard(
            modules,
            args.shard,
            lambda module: bench_command(args.site, module),
            args.bench_dir,
            args.log,
        )
    except ShardError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
