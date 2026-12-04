"""Fail unless a root ``pytest`` log ends with a passing summary and 0 skipped tests.

Usage: ``python scripts/check_pytest_summary.py LOG`` (WF-03 CI skip floor for the root suite).

Fails closed. Every summary-shaped line (after ANSI codes are stripped: a count or
``no tests ran`` followed later by `` in <digit>``) is a candidate. The check fails when:

* there is no candidate, or more than one (pytest prints exactly one final summary);
* the candidate is malformed (not exactly ``N kind[, N kind]* in Xs[ (H:MM:SS)]``, with or
  without the ``=`` banner), e.g. a truncated summary;
* a category appears twice (``1 skipped, 0 skipped`` must not hide a skip);
* it has no ``passed`` count, or any category other than ``passed`` / ``warning(s)``
  (skipped, failed, error(s), xfailed, xpassed, deselected, rerun or anything unknown).
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

# e.g. "207 passed, 1 warning in 7.39s" or "=== 3 failed, 2 passed, 1 skipped in 1.2s ===".
# The duration is pytest's "<seconds>[.<fraction>]s", optionally followed by " (H:MM:SS)".
SUMMARY_RE = re.compile(
    r"^(?:=+ )?(?P<counts>\d+ [a-z]+(?:, \d+ [a-z]+)*)"
    r" in [0-9]+(?:\.[0-9]+)?s(?: \([0-9]+:[0-9]{2}:[0-9]{2}\))?(?: =+)?$"
)
CANDIDATE_RE = re.compile(r"^=*\s*(?:\d+ [a-z]|no tests ran\b).*\bin \d")
COUNT_RE = re.compile(r"(\d+) ([a-z]+)")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
ALLOWED = frozenset({"passed", "warning", "warnings"})


def check(log: str) -> tuple[dict[str, int], str | None]:
    """Return (counts from the summary line, failure reason or None)."""
    lines = [ANSI_RE.sub("", line).strip() for line in log.splitlines()]
    candidates = [line for line in lines if CANDIDATE_RE.match(line)]
    if not candidates:
        return {}, "no pytest summary line found in the root test log"
    if len(candidates) > 1:
        return {}, f"expected exactly one pytest summary line, found {len(candidates)}"
    m = SUMMARY_RE.match(candidates[0])
    if m is None:
        return {}, f"malformed pytest summary line: {candidates[0]!r}"
    counts: dict[str, int] = {}
    for n, kind in COUNT_RE.findall(m.group("counts")):
        if kind in counts:
            return counts, f"duplicate category {kind!r} in the pytest summary line"
        counts[kind] = int(n)
    if counts.get("passed", 0) < 1:
        return counts, "root pytest summary reports no passed tests"
    bad = {kind: n for kind, n in counts.items() if kind not in ALLOWED}
    if bad:
        return counts, f"root pytest must pass with 0 skipped tests, got {bad}"
    return counts, None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check a root pytest log for 0 skipped")
    parser.add_argument("log", type=Path)
    args = parser.parse_args(argv)
    counts, error = check(args.log.read_text(encoding="utf-8", errors="replace"))
    if error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    print(f"Verified root pytest: {counts['passed']} passed, 0 skipped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
