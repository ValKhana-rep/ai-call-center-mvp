"""Fail if a Frappe test class leaves shared state behind for the next test.

Scope: tracked ``apps/**/tests/test_*.py`` modules. Each test class is checked with the cleanup and
budget it inherits from the other scanned modules (a base class such as ``_Audited`` may hold the
budget for its subclasses). Module-level helper functions are not checked.

Two rules:

* Cache residue: the class calls ``frappe.cache.<write>(...)`` (``frappe.cache()`` too) and nothing
  in the class or its scanned bases cleans a cache key up (``delete_value``, ``hdel``, ``lrem``,
  ``srem``, ``zrem``, ``ltrim``, or ``RaceErrorLogs``, the project's Error Log snapshot helper).
* Rate-limit residue (the ACC #55 shape): the class calls a rate-limited entry point,
  ``flow_guard.gate``, ``_within_flow_rate_limit``, or a ``_count_*`` function decorated with
  ``rate_limit`` under ``apps/``. The class or a scanned base must set a budget (a string
  constant containing ``rate_limit``, such as the site-config key
  ``ai_call_center_flow_rate_limit``), mock one of those counters by name, or clean up a cache
  key. Otherwise the counts from one test reach the next one.

Each failure names the fix. Do not add inline exceptions; narrow a rule here with a reason.

Usage: ``python3 scripts/check_frappe_test_isolation.py [ROOT]``.
Exit codes: 0 no findings, 1 at least one finding, 2 usage error.
"""

from __future__ import annotations

import argparse
import ast
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

CACHE_WRITES = frozenset(
    {"set", "set_value", "hset", "incr", "hincrby", "rpush", "lpush", "sadd", "zadd"}
)
CACHE_CLEANUP = frozenset({"delete_value", "hdel", "lrem", "srem", "zrem", "ltrim"})
CACHE_RECEIVERS = frozenset({"frappe.cache", "frappe.cache()"})
RACE_HELPER = "RaceErrorLogs"
WITHIN_HELPER = "_within_flow_rate_limit"
GATE_ATTR = "gate"
GATE_RECEIVER = "flow_guard"
BUDGET_MARKER = "rate_limit"

FIX_CACHE = (
    "in the same test class, register the cleanup, e.g. "
    "self.addCleanup(frappe.cache.lrem, frappe.cache.make_key(KEY), 1, value) for a list, "
    "or self.addCleanup(frappe.cache.delete_value, KEY) / hdel for a key or hash field. "
    "Pattern: apps/ai_call_center/ai_call_center/tests/test_auto02_event_identity.py"
)
FIX_RATE = (
    "in setUp (or in a base class of this module) set the budget and register its stop: "
    'budget = patch.dict(frappe.conf, {"ai_call_center_flow_rate_limit": 100_000}); '
    "budget.start(); self.addCleanup(budget.stop). Or mock the counter with patch.object. "
    "Pattern: _Audited in apps/ai_call_center/ai_call_center/tests/test_flow_guard.py"
)


def callee(call: ast.Call) -> str:
    """Return the bare name of the called function: ``f`` for ``f()`` and for ``x.f()``."""
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return ""


def base_name(node: ast.expr) -> str:
    """Return the last name of a base class expression (``mod.Base`` gives ``Base``)."""
    return ast.unparse(node).split(".")[-1]


@dataclass
class ClassFacts:
    """What one class body writes, calls, budgets and cleans up, plus its base class names."""

    name: str
    rel: str
    bases: list[str] = field(default_factory=list)
    budget: bool = False
    cache_cleanup: bool = False
    cache_writes: list[tuple[int, str]] = field(default_factory=list)
    rate_calls: list[tuple[int, str]] = field(default_factory=list)


def budget_text(text: str, counters: frozenset[str]) -> bool:
    """Return True for a string that sets or mocks the rate-limit budget."""
    return BUDGET_MARKER in text or text in counters or text == WITHIN_HELPER


def class_facts(node: ast.ClassDef, rel: str, counters: frozenset[str]) -> ClassFacts:
    """Collect the cache writes, rate-limit calls, budgets and cleanups in one class body."""
    facts = ClassFacts(name=node.name, rel=rel, bases=[base_name(base) for base in node.bases])
    # A bare string statement (a docstring) sets no budget: a docstring is not configuration.
    bare = {
        id(stmt.value)
        for stmt in ast.walk(node)
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)
    }
    for sub in ast.walk(node):
        if (
            isinstance(sub, ast.Constant)
            and isinstance(sub.value, str)
            and id(sub) not in bare
            and budget_text(sub.value, counters)
        ):
            facts.budget = True
        if isinstance(sub, ast.Attribute) and sub.attr in CACHE_CLEANUP:
            facts.cache_cleanup = True
        if isinstance(sub, ast.Name) and sub.id == RACE_HELPER:
            facts.cache_cleanup = True
        if isinstance(sub, ast.Call):
            name = callee(sub)
            if name in counters or name == WITHIN_HELPER:
                facts.rate_calls.append((sub.lineno, name))
            if isinstance(sub.func, ast.Attribute):
                receiver = ast.unparse(sub.func.value)
                if sub.func.attr in CACHE_WRITES and receiver in CACHE_RECEIVERS:
                    facts.cache_writes.append((sub.lineno, sub.func.attr))
                if sub.func.attr == GATE_ATTR and receiver.split(".")[-1] == GATE_RECEIVER:
                    facts.rate_calls.append((sub.lineno, f"{GATE_RECEIVER}.{GATE_ATTR}"))
    return facts


def inherited(name: str, index: dict[str, list[ClassFacts]], seen: set[str]) -> tuple[bool, bool]:
    """Return (budget, cache_cleanup) for a class name, unioned over its scanned bases."""
    if name in seen:
        return False, False
    seen.add(name)
    budget = cleanup = False
    for facts in index.get(name, []):
        budget = budget or facts.budget
        cleanup = cleanup or facts.cache_cleanup
        for base in facts.bases:
            base_budget, base_cleanup = inherited(base, index, seen)
            budget = budget or base_budget
            cleanup = cleanup or base_cleanup
    return budget, cleanup


def discover_counters(sources: dict[str, str]) -> frozenset[str]:
    """Return the names of functions decorated with ``rate_limit`` in the given non-test modules."""
    names: set[str] = set()
    for rel, source in sources.items():
        for node in ast.walk(ast.parse(source, filename=rel)):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                for decorator in node.decorator_list:
                    if isinstance(decorator, ast.Call) and callee(decorator) == "rate_limit":
                        names.add(node.name)
    return frozenset(names)


def check_files(sources: dict[str, str], counters: frozenset[str]) -> list[str]:
    """Return one message per class and rule that breaks.

    ``sources`` maps a repo path to the text of a Frappe test module.
    """
    index: dict[str, list[ClassFacts]] = {}
    found: list[ClassFacts] = []
    for rel in sorted(sources):
        for node in ast.walk(ast.parse(sources[rel], filename=rel)):
            if isinstance(node, ast.ClassDef):
                facts = class_facts(node, rel, counters)
                index.setdefault(facts.name, []).append(facts)
                found.append(facts)

    messages: list[str] = []
    for facts in found:
        if not (facts.cache_writes or facts.rate_calls):
            continue
        budget, cleanup = inherited(facts.name, index, set())
        if facts.cache_writes and not cleanup:
            line, method = facts.cache_writes[0]
            messages.append(
                f"{facts.rel}:{line}: class {facts.name} writes a frappe cache key "
                f"(cache.{method}) and nothing cleans it up, so it stays for later tests. "
                f"Fix: {FIX_CACHE}."
            )
        if facts.rate_calls and not (budget or cleanup):
            line, entry = facts.rate_calls[0]
            messages.append(
                f"{facts.rel}:{line}: class {facts.name} calls the rate-limited {entry} with "
                "the default budget and no cleanup, so its counts leak into later tests "
                f"(ACC #55). Fix: {FIX_RATE}."
            )
    return messages


def tracked_files(root: Path) -> list[str]:
    """Return the repository's tracked paths (forward slashes), as ``git ls-files`` reports them."""
    argv = ["git", "ls-files", "-z"]
    out = subprocess.run(argv, cwd=root, capture_output=True, check=True).stdout  # noqa: S603
    return [path for path in out.decode("utf-8").split("\0") if path]


def is_test_module(rel: str) -> bool:
    """Return True for Frappe test modules: ``test_*.py`` in a ``tests`` folder under ``apps/``."""
    parts = rel.split("/")
    return (
        rel.startswith("apps/")
        and "tests" in parts[:-1]
        and parts[-1].startswith("test_")
        and rel.endswith(".py")
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Frappe test isolation check.")
    parser.add_argument("root", nargs="?", default=str(Path(__file__).resolve().parents[1]))
    args = parser.parse_args(argv)
    root = Path(args.root)
    if not root.is_dir():
        print(f"usage error: {root} is not a directory", file=sys.stderr)
        return 2

    paths = tracked_files(root)
    app_sources = {
        rel: (root / rel).read_text(encoding="utf-8")
        for rel in paths
        if rel.startswith("apps/") and rel.endswith(".py") and not is_test_module(rel)
    }
    counters = discover_counters(app_sources)
    tests = {rel: (root / rel).read_text(encoding="utf-8") for rel in paths if is_test_module(rel)}
    messages = check_files(tests, counters)
    for message in messages:
        print(message)
    print(f"frappe test isolation: {len(tests)} test modules, {len(messages)} finding(s)")
    return 1 if messages else 0


if __name__ == "__main__":
    sys.exit(main())
