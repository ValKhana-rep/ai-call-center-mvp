"""Fail when a PR removes or renames a Frappe test, or lowers a module's test count.

The shard floors (``scripts/ci_frappe_shards.py``) are counted from the test files on disk, so a
PR that deletes a test also lowers its own floor. ``ci/frappe_min_tests.txt`` was the committed
floor until PR #129 deleted it, which left that gap open (limitation L-35). This check closes it:
each test module is counted at the base and at HEAD with the SAME function the shard planner uses
(``ci_frappe_shards.count_all``, a text scan, imported rather than duplicated), and the check
fails when a module's count decreases or the module disappears.

Usage (see the ``root-checks`` job in ``.github/workflows/ci.yml``)::

    python3 scripts/check_frappe_test_floors.py --event EVENT --base SHA [--head REV]

Enforced on ``pull_request`` only: for any other event the script prints a skip line and exits 0.
Intended removal or rename: a commit in the range ``base..HEAD`` carries a trailer line::

    Test-removal: <module>: <reason>

``<module>`` is the dotted module name (for example ``ai_call_center.tests.test_foo``) and
``<reason>`` is non-empty. Each trailer waives the decrease or disappearance of that one module
only. The waiver is visible in the PR's commit messages, so reviewers see every removal.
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
from collections.abc import Mapping
from pathlib import Path

import ci_frappe_shards as shards

APP_REL = Path("apps") / shards.APP / shards.APP
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
TRAILER_RE = re.compile(r"^Test-removal:[ \t]*([^:\s]+):[ \t]*(\S.*?)[ \t]*$", re.MULTILINE)


def git(*args: str) -> bytes:
    # Fixed git argv, no shell: the arguments are a revision and fixed paths from this script.
    git_path = shutil.which("git")
    if git_path is None:
        raise SystemExit("error: git is required to check test floors but was not found on PATH")
    result = subprocess.run(  # noqa: S603 - argv list, no shell
        [git_path, *args], check=True, capture_output=True
    )
    return result.stdout


def counts_at(rev: str) -> dict[str, int]:
    """Static test-method count per module at ``rev``, via the shared planner counter.

    The app tree is read from git objects (``git archive``), so the base and HEAD sides go
    through identical code and the working tree is never consulted.
    """
    archive = git("archive", "--format=tar", rev, "--", APP_REL.as_posix())
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(tmp, filter="data")
        return shards.count_all(Path(tmp) / APP_REL)


def removal_waivers(commit_messages: str) -> dict[str, str]:
    """Module -> reason, from every ``Test-removal:`` trailer line in the range's messages."""
    return {match.group(1): match.group(2) for match in TRAILER_RE.finditer(commit_messages)}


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
        messages = git("log", "--format=%B", f"{args.base}..{args.head}").decode(
            "utf-8", errors="replace"
        )
    except (subprocess.CalledProcessError, OSError, tarfile.TarError) as exc:
        print(f"Error: cannot read the test tree or history: {exc}", file=sys.stderr)
        return 1

    problems = floor_violations(base_counts, head_counts, removal_waivers(messages))
    if problems:
        print(
            "Test floor check FAILED: a test was removed or renamed, or a test module was removed."
        )
        for problem in problems:
            print(f"  - {problem}")
        print(
            "Fix: restore the test. If the removal or rename is intended, add this trailer to a"
            " commit in this PR, one line per module, with a reason:"
        )
        print("  Test-removal: <module>: <reason>")
        print("The trailer waives only the named module's count. The reason is required.")
        return 1
    print(f"Test floor check passed: {len(base_counts)} modules at the base, none lowered.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
