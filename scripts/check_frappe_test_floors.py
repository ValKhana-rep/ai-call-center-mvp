"""Fail when a PR removes, renames or moves a test, or lowers a module's test count.

Covers the Frappe app's test modules and the agent's test modules (``agent/tests`` and
``agent/lane``, files named ``test_*.py``, subfolders included). Agent modules are named by their
dotted path (``agent.tests.test_foo``). The agent's tests are mostly module-level
``async def test_...``, which the planner's indented-only regex does not see, so agent modules use
their own definition regex (``AGENT_TEST_DEF_RE``, column 0 or indented). The planner's regex and
``ci_frappe_shards`` are unchanged. Agent discovery is a text scan like the planner's, not ``ast``:
the root-checks step runs the system ``python3`` (3.12, no ``setup-python``), and the agent's
sources use Python 3.14 syntax (PEP 758, ``except A, B:``) that 3.12 cannot parse. Known limit of
the text scan: a ``def test...`` line inside a triple-quoted string counts as a test, at the base
and at HEAD alike, so removing such a line needs the trailer.

The shard floors (``scripts/ci_frappe_shards.py``) are counted from the test files on disk, so a
PR that deletes a test also lowers its own floor. ``ci/frappe_min_tests.txt`` was the committed
floor until PR #129 deleted it, which left that gap open (limitation L-35). This check closes it:
each test module is counted at the base and at HEAD with the SAME function the shard planner uses
(``ci_frappe_shards.count_all``, a text scan, imported rather than duplicated), and the check
fails when a module's count decreases or the module disappears.

Counts alone cannot see a swap (remove ``test_a``, add ``test_b`` in the same module), a rename,
or a move between modules. So the check also compares test IDENTITIES: each test method definition
is keyed by (module, class, method) and found with the same regex the planner counts with
(``ci_frappe_shards.TEST_METHOD_RE``), so identities and counts always agree. An identity present
at the base and absent at HEAD fails. A move is a removal from the old module, so it needs the
old module's waiver.

Usage (see the ``root-checks`` job in ``.github/workflows/ci.yml``)::

    python3 scripts/check_frappe_test_floors.py --event EVENT --base SHA [--head REV]

Enforced on ``pull_request`` only: for any other event the script prints a skip line and exits 0.
Intended removal or rename: a commit in the range ``base..HEAD`` carries a trailer line::

    Test-removal: <module>: <reason>

``<module>`` is the dotted module name (for example ``ai_call_center.tests.test_foo``) and
``<reason>`` is non-empty. Each trailer waives the decrease, disappearance, or identity removal of
that one module only. The waiver is visible in the PR's commit messages, so reviewers see every
removal.
"""

from __future__ import annotations

import argparse
import io
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path

import ci_frappe_shards as shards

APP_REL = Path("apps") / shards.APP / shards.APP
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
TRAILER_RE = re.compile(r"^Test-removal:[ \t]*([^:\s]+):[ \t]*(\S.*?)[ \t]*$", re.MULTILINE)
CLASS_HEADER_RE = re.compile(r"^[ \t]*class[ \t]+(\w+)")
DEF_NAME_RE = re.compile(r"def[ \t]+(test\w*)")
MODULE_DEF_RE = re.compile(r"(?:async[ \t]+)?def[ \t]")
AGENT_TEST_DIRS = ("agent/tests", "agent/lane")
AGENT_PREFIX = "agent."
# A test definition at any column: agent module-level ``async def test_...`` and methods alike.
AGENT_TEST_DEF_RE = re.compile(r"^[ \t]*(?:async[ \t]+)?def[ \t]+test\w*[ \t]*\(", re.MULTILINE)

# (dotted module, class name or "" at module level, test method name). A static definition, not a
# runtime ID: parametrised cases and subTest bodies do not change it.
Identity = tuple[str, str, str]


def git(*args: str) -> bytes:
    # Fixed git argv, no shell: the arguments are a revision and fixed paths from this script.
    git_path = shutil.which("git")
    if git_path is None:
        raise SystemExit("error: git is required to check test floors but was not found on PATH")
    result = subprocess.run(  # noqa: S603 - argv list, no shell
        [git_path, *args], check=True, capture_output=True
    )
    return result.stdout


def _extract_app(rev: str, tmp: str) -> Path:
    """Extract the app tree at ``rev`` from git objects into ``tmp``; return its app directory.

    The working tree is never consulted, so the base and HEAD sides go through identical code.
    """
    archive = git("archive", "--format=tar", rev, "--", APP_REL.as_posix())
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(tmp, filter="data")
    return Path(tmp) / APP_REL


def _agent_module(rel: str) -> str:
    """Dotted module name of a repo-relative agent test file: ``agent/tests/test_x.py``."""
    return rel.removesuffix(".py").replace("/", ".")


def _is_agent(module: str) -> bool:
    return module.startswith(AGENT_PREFIX)


def _agent_test_sources(rev: str) -> dict[str, str]:
    """Agent test-module sources at ``rev``, keyed by dotted module name.

    Only ``test_*.py`` files below each agent test directory (subfolders included) are test
    modules; helpers such as ``conftest.py`` and support modules are not counted, as in the planner.
    A directory missing at ``rev`` (a base from before the agent tests) contributes nothing: each is
    probed with ``git ls-tree`` first, because ``git archive`` fails on a pathspec that matches no
    file. The working tree is never read.
    """
    present = [
        directory
        for directory in AGENT_TEST_DIRS
        if git("ls-tree", "-r", "--name-only", rev, "--", directory).strip()
    ]
    if not present:
        return {}
    archive = git("archive", "--format=tar", rev, "--", *present)
    sources: dict[str, str] = {}
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(tmp, filter="data")
        for directory in present:
            for path in sorted((Path(tmp) / directory).rglob("test_*.py")):
                if path.is_file():
                    rel = path.relative_to(tmp).as_posix()
                    sources[_agent_module(rel)] = path.read_text(encoding="utf-8")
    return sources


def counts_at(rev: str) -> dict[str, int]:
    """Static test-method count per module at ``rev``.

    Frappe modules use the shared planner counter. Agent modules count the same way, with
    ``AGENT_TEST_DEF_RE``, so a count and its identities always agree.
    """
    with tempfile.TemporaryDirectory() as tmp:
        counts = shards.count_all(_extract_app(rev, tmp))
    for module, source in _agent_test_sources(rev).items():
        counts[module] = len(AGENT_TEST_DEF_RE.findall(source))
    return counts


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _enclosing_class(lines: Sequence[str], index: int, indent: int) -> str:
    """Name of the class whose body holds the def at ``lines[index]``, or "" at module level.

    Walks up from the def to the nearest header with a smaller indent, repeatedly, so a def nested
    in a helper inside a class is attributed to that class. Blank and comment lines are skipped.
    Only a real module-level def ends the walk at column 0; any other column-0 line (for example a
    dedented line inside a triple-quoted string in a class body) is passed over, not taken as module
    level. A def at column 0 (an agent module-level test) has no enclosing class: "" at once.
    """
    if indent == 0:
        return ""
    threshold = indent
    for j in range(index - 1, -1, -1):
        line = lines[j]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        level = _indent(line)
        if level >= threshold:
            continue
        header = CLASS_HEADER_RE.match(line)
        if header:
            return header.group(1)
        if level == 0:
            if MODULE_DEF_RE.match(line):
                return ""
            continue
        threshold = level
    return ""


def method_identities(
    source: str, pattern: re.Pattern[str] = shards.TEST_METHOD_RE
) -> Counter[tuple[str, str]]:
    """(class, method) for every test method definition in one module, as a multiset.

    Discovery is the planner's own regex by default (``shards.TEST_METHOD_RE``), so the Frappe total
    always equals ``shards.count_test_methods(source)``. Agent modules pass ``AGENT_TEST_DEF_RE``.
    Inheritance is not resolved: a subclass has an identity only for the defs it writes itself, so
    an inherited method is counted once, at its definition. Two identical (class, method)
    definitions are two identities, so a removal of one still fails.
    """
    lines = source.split("\n")  # same line numbering as the count("\n") below
    found: Counter[tuple[str, str]] = Counter()
    for match in pattern.finditer(source):
        definition = DEF_NAME_RE.search(match.group(0))
        if definition is None:  # cannot happen: both patterns only match "def test"
            continue
        index = source.count("\n", 0, match.start())
        cls = _enclosing_class(lines, index, _indent(lines[index]))
        found[(cls, definition.group(1))] += 1
    return found


def identities_at(rev: str) -> Counter[Identity]:
    """Every test method at ``rev`` as a (module, class, method) multiset, Frappe and agent."""
    found: Counter[Identity] = Counter()
    with tempfile.TemporaryDirectory() as tmp:
        app = _extract_app(rev, tmp)
        for module in shards.discover_modules(app):
            source = shards.module_path(module, app).read_text(encoding="utf-8")
            for (cls, method), total in method_identities(source).items():
                found[(module, cls, method)] += total
    for module, source in _agent_test_sources(rev).items():
        for (cls, method), total in method_identities(source, AGENT_TEST_DEF_RE).items():
            found[(module, cls, method)] += total
    return found


def removal_waivers(commit_messages: str) -> dict[str, str]:
    """Module -> reason, from every ``Test-removal:`` trailer line in the range's messages."""
    return {match.group(1): match.group(2) for match in TRAILER_RE.finditer(commit_messages)}


def identity_violations(
    base: Mapping[Identity, int], head: Mapping[Identity, int], waivers: Mapping[str, str]
) -> list[str]:
    """One message per test identity defined at the base and missing at HEAD, unless waived.

    A module's waiver covers the identities defined in that module. A test moved to another module
    shows up here as a removal from its old module, so the old module needs the waiver.
    """
    problems: list[str] = []
    for identity in sorted(base):
        module, cls, method = identity
        if module in waivers:
            continue
        missing = base[identity] - head.get(identity, 0)
        if missing <= 0:
            continue
        label = f"{module}::{cls}.{method}" if cls else f"{module}::{method}"
        elsewhere = sorted(
            {m for (m, c, meth) in head if c == cls and meth == method and m != module}
        )
        note = ""
        if elsewhere:
            note = f" (now in {', '.join(elsewhere)}: a move is a removal from {module})"
        times = f" x{missing}" if missing > 1 else ""
        problems.append(f"{label}: defined at the base, missing at HEAD{times}{note}")
    return problems


def floor_violations(
    base: Mapping[str, int], head: Mapping[str, int], waivers: Mapping[str, str]
) -> list[str]:
    """One message per module whose count dropped or vanished, unless it has a waiver."""
    problems: list[str] = []
    for module in sorted(base):
        if module in waivers:
            continue
        before = base[module]
        if module not in head:
            problems.append(f"{module}: module is gone (it had {before} tests at the base)")
        elif head[module] < before:
            problems.append(f"{module}: {before} tests at the base, {head[module]} at HEAD")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    parser.add_argument("--event", required=True, help="GitHub event name (GITHUB_EVENT_NAME)")
    parser.add_argument("--base", default="", help="40-hex commit the PR is compared against")
    parser.add_argument("--head", default="HEAD", help="revision to check (default HEAD)")
    args = parser.parse_args(argv)
    if args.event != "pull_request":
        # Deletions enter only through a PR's own commits, and the PR's ci must be green before
        # queueing. merge_group heads are synthetic and squash commits on main may not carry the
        # trailer, so the check is not re-run there (a red queue or main run would be spurious).
        print(f"Test floors: enforced on pull_request only (event={args.event}), skipped")
        return 0
    if not SHA_RE.match(args.base):
        print(f"Error: --base must be a 40-hex commit SHA, got {args.base!r}", file=sys.stderr)
        return 1
    try:
        base_counts = counts_at(args.base)
        head_counts = counts_at(args.head)
        base_ids = identities_at(args.base)
        head_ids = identities_at(args.head)
        messages = git("log", "--format=%B", f"{args.base}..{args.head}").decode(
            "utf-8", errors="replace"
        )
    except (subprocess.CalledProcessError, OSError, tarfile.TarError) as exc:
        print(f"Error: cannot read the test tree or history: {exc}", file=sys.stderr)
        return 1

    waivers = removal_waivers(messages)
    problems = floor_violations(base_counts, head_counts, waivers)
    problems += identity_violations(base_ids, head_ids, waivers)
    if problems:
        print(
            "Test floor check FAILED: a test was removed, renamed or moved, or a test module was"
            " removed."
        )
        for problem in problems:
            print(f"  - {problem}")
        print(
            "Fix: restore the test. If the removal, rename or move is intended, add this trailer to"
            " a commit in this PR, one line per module, with a reason:"
        )
        print("  Test-removal: <module>: <reason>")
        print(
            "The trailer waives only the named module's counts and test identities. A move needs"
            " the trailer for the OLD module. The reason is required."
        )
        return 1
    agent_modules = sum(1 for module in base_counts if _is_agent(module))
    agent_ids = sum(total for (module, _, _), total in base_ids.items() if _is_agent(module))
    print(
        f"Test floor check passed: {len(base_counts) - agent_modules} Frappe modules and "
        f"{agent_modules} agent modules at the base, none lowered; "
        f"{sum(base_ids.values()) - agent_ids} Frappe and {agent_ids} agent test identities kept."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
