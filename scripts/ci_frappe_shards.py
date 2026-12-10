"""Deterministic sharding of the ``ai_call_center`` Frappe test suite for CI (phase G).

The CI ``frappe-tests`` job is a matrix of ``SHARDS`` legs. Each leg owns its own runner, MariaDB,
Redis, bench and site, and runs ONLY its share of the test modules, twice (fresh site, then the
same site again), followed by the strict zero-residual-rows check. This script decides which
modules a leg runs and drives the runs.

* ``ci/frappe_shards.json`` lists every test module with its test count and measured seconds
  (profiled from CI run 47597190855; regenerate with ``profile``).
* ``assign`` is longest-processing-time-first over those weights: sorted by (weight desc, module
  name), each module goes to the currently lightest shard (lowest index on ties). No randomness,
  no clock, no filesystem order: the same manifest always yields the same partition.
* ``verify`` fails closed unless the manifest names exactly the test modules Frappe's own
  discovery (``frappe.testing.discovery.discover_all_tests``: every ``test_*.py`` below the app
  except ``test_runner.py``) finds on disk, so a new test file can never be silently unrun, and a
  deleted one cannot linger.
* ``run`` executes one ``bench run-tests --app APP --module MODULE`` per module and, for each,
  requires at least the manifest's test count, so no test inside a module can be lost either.

Usage (see ``.github/workflows/ci.yml``)::

    python3 scripts/ci_frappe_shards.py plan --shard N --out DIR
    python3 scripts/ci_frappe_shards.py run --shard N --site SITE --bench-dir DIR --log FILE
    python3 scripts/ci_frappe_shards.py table
    python3 scripts/ci_frappe_shards.py profile LOG [LOG ...]   # prints a refreshed manifest
"""

from __future__ import annotations

import argparse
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
MANIFEST = REPO / "ci" / "frappe_shards.json"
APP = "ai_call_center"
PLAN_SHARDS = 6  # the ci.yml matrix runs exactly these shards; the manifest must agree
APP_PATH = REPO / "apps" / APP / APP
# Every `bench run-tests` invocation boots Frappe and the test environment (about 1 s in CI run
# 47597190855); it is part of a module's cost when each module is its own invocation.
INVOCATION_OVERHEAD_S = 1.0
# Frappe skips these while walking the app for tests (frappe/testing/discovery.py).
SKIPPED_DIRS = ("node_modules", "locals", "public", "__pycache__")
SKIPPED_FILES = ("test_runner.py",)

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
RAN_RE = re.compile(r"^Ran (\d+) tests? in [0-9]+(?:\.[0-9]+)?s$")
MODULE_HEADER_RE = re.compile(rf"^({re.escape(APP)}\.tests\.\S+?)\.\w+$")
STAMP_RE = re.compile(r"^(\d{4}-\d\d-\d\dT[\d:.]+)Z ?")
RUNNING_RE = re.compile(r"^Running \d+ \S+ tests for ")
PASS_MARK_RE = re.compile(r"^\s+✔")


class ShardError(Exception):
    """A fail-closed condition: the message is printed and the process exits 1."""


# --- discovery, manifest, partition ---------------------------------------------------------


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


@dataclass(frozen=True)
class ModuleInfo:
    tests: int
    seconds: float

    @property
    def weight(self) -> float:
        return self.seconds + INVOCATION_OVERHEAD_S


@dataclass(frozen=True)
class Manifest:
    shards: int
    modules: dict[str, ModuleInfo]


@dataclass(frozen=True)
class ShardPlan:
    shard: int
    modules: list[str]
    tests: int
    seconds: float


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def load_manifest(path: Path = MANIFEST) -> Manifest:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ShardError(f"cannot read shard manifest {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ShardError(f"{path}: expected an object with version 1")
    count = data.get("shards")
    if not _is_int(count) or count < 1:
        raise ShardError(f"{path}: 'shards' must be a positive integer")
    raw = data.get("modules")
    if not isinstance(raw, dict) or not raw:
        raise ShardError(f"{path}: 'modules' must be a non-empty object")
    modules: dict[str, ModuleInfo] = {}
    for name, info in raw.items():
        if not (
            isinstance(info, dict)
            and _is_int(info.get("tests"))
            and info["tests"] >= 1
            and _is_number(info.get("seconds"))
            and info["seconds"] >= 0
        ):
            raise ShardError(
                f"{path}: module {name!r} needs integer 'tests' >= 1 and number 'seconds'"
            )
        modules[str(name)] = ModuleInfo(int(info["tests"]), float(info["seconds"]))
    return Manifest(count, modules)


def verify(manifest: Manifest, discovered: Iterable[str]) -> None:
    """Fail unless the manifest's module set equals the discovered set exactly."""
    listed = set(manifest.modules)
    found = set(discovered)
    missing = sorted(found - listed)
    stale = sorted(listed - found)
    if missing or stale:
        lines = ["ci/frappe_shards.json does not match the test modules on disk:"]
        lines += [f"  on disk but not in the manifest (would NOT be sharded): {m}" for m in missing]
        lines += [f"  in the manifest but not on disk: {m}" for m in stale]
        lines.append("Regenerate with `python3 scripts/ci_frappe_shards.py profile LOG ...`.")
        raise ShardError("\n".join(lines))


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


def shard_summary(manifest: Manifest) -> list[ShardPlan]:
    return [
        ShardPlan(
            shard=index,
            modules=mods,
            tests=sum(manifest.modules[m].tests for m in mods),
            seconds=round(sum(manifest.modules[m].weight for m in mods), 1),
        )
        for index, mods in enumerate(assign(manifest.modules, manifest.shards), start=1)
    ]


def select(manifest: Manifest, shard: int) -> ShardPlan:
    rows = shard_summary(manifest)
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
    manifest: Manifest,
    shard: int,
    make_command: Callable[[str], list[str]],
    bench_dir: Path,
    log_path: Path,
) -> int:
    """Run every module of the shard; every module runs even after an earlier failure."""
    modules = select(manifest, shard).modules
    failures: list[str] = []
    ran_total = 0
    started = time.monotonic()
    with log_path.open("a", encoding="utf-8") as log:
        for module in modules:
            expected = manifest.modules[module].tests
            print(f"::group::shard {shard}: {module} (expect >= {expected} tests)", flush=True)
            t0 = time.monotonic()
            rc, output = run_module(make_command(module), bench_dir, log)
            ran = count_ran(output)
            ran_total += ran
            print(f"::endgroup::\n{module}: rc={rc} ran={ran} in {time.monotonic() - t0:.0f}s")
            if rc != 0:
                failures.append(f"{module}: bench run-tests exited {rc}")
            elif ran < expected:
                failures.append(f"{module}: ran {ran} tests, manifest requires at least {expected}")
    print(
        f"shard {shard}: {len(modules)} modules, {ran_total} tests, "
        f"{time.monotonic() - started:.0f}s, {len(failures)} failing"
    )
    for failure in failures:
        print(f"Error: {failure}", file=sys.stderr)
    return 1 if failures else 0


# --- profiling ------------------------------------------------------------------------------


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


def build_manifest(
    logs: Sequence[str], shards: int, source: str, extra_modules: Iterable[str] = ()
) -> dict[str, object]:
    profiles = [profile_log(text) for text in logs]
    names = sorted({m for p in profiles for m in p} | set(extra_modules))
    modules: dict[str, dict[str, float]] = {}
    for name in names:
        counts = [p[name][0] for p in profiles if name in p]
        secs = [p[name][1] for p in profiles if name in p]
        if max(counts, default=0) < 1:
            raise ShardError(
                f"module {name} has no profiled tests (missing or zero profile data); "
                "a module without a test floor cannot be sharded safely"
            )
        modules[name] = {
            "tests": max(counts, default=0),
            "seconds": round(sum(secs) / len(secs), 1) if secs else 0.0,
        }
    return {"version": 1, "shards": shards, "source": source, "modules": modules}


# --- CLI ------------------------------------------------------------------------------------


def _cmd_table(manifest: Manifest) -> int:
    rows = shard_summary(manifest)
    for row in rows:
        print(
            f"shard {row.shard}: {len(row.modules)} modules, {row.tests} tests, "
            f"predicted {row.seconds} s per pass"
        )
        for m in row.modules:
            print(f"    {m}")
    print(f"total: {sum(row.tests for row in rows)} tests")
    return 0


def _cmd_plan(manifest: Manifest, shard: int, out: Path) -> int:
    if manifest.shards != PLAN_SHARDS:
        raise ShardError(
            f"manifest shard count is {manifest.shards}, but the CI matrix runs exactly "
            f"{PLAN_SHARDS} shards"
        )
    verify(manifest, discover_modules())
    chosen = select(manifest, shard)
    if not chosen.modules or chosen.tests < 1:
        raise ShardError(f"shard {shard} would run no tests")
    out.mkdir(parents=True, exist_ok=True)
    (out / "modules.txt").write_text("\n".join(chosen.modules) + "\n", encoding="utf-8")
    (out / "min_tests.txt").write_text(f"{chosen.tests}\n", encoding="utf-8")
    print(
        f"shard {shard}/{manifest.shards}: {len(chosen.modules)} modules, "
        f"floor {chosen.tests} tests, predicted {chosen.seconds} s per pass"
    )
    for module in chosen.modules:
        print(f"  {module}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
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
    prof.add_argument("--shards", type=int, default=PLAN_SHARDS)
    prof.add_argument("--source", default="regenerated from CI logs")
    args = parser.parse_args(argv)
    try:
        if args.command == "profile":
            texts = [p.read_text(encoding="utf-8", errors="replace") for p in args.logs]
            built = build_manifest(texts, args.shards, args.source, discover_modules())
            print(json.dumps(built, indent=2, sort_keys=False))
            return 0
        manifest = load_manifest(args.manifest)
        if args.command == "table":
            return _cmd_table(manifest)
        if args.command == "plan":
            return _cmd_plan(manifest, args.shard, args.out)
        verify(manifest, discover_modules())
        return run_shard(
            manifest,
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
