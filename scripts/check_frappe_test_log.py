"""Fail unless a ``bench run-tests`` log shows enough tests ran, none skipped, and OK.

Usage: ``python3 scripts/check_frappe_test_log.py LOG --min-tests-file PATH`` (used twice by CI).

The log is the file written by ``bench run-tests ... 2>&1 | tee LOG``; it has no Actions
timestamp prefixes (those are added only by the Actions log viewer). Each unittest result
block printed by Frappe v16 (CI runs 46572884180 and 46617655860) looks exactly like::

    ----------------------------------------------------------------------
    Ran 18 tests in 5.628s
    <blank line>
    OK

Per-test progress lines carry ANSI colour codes; ANSI codes, trailing whitespace and carriage
returns are stripped before parsing. The parser is sequential and fails closed:

* every ``Ran N tests in Xs`` line must directly follow the 70-dash unittest separator and be
  followed, after blank lines only, by its own result line before the next ``Ran`` or EOF;
* any line that, once stripped, is ``Ran`` alone or ``Ran`` followed by whitespace but is not
  exactly a well-formed ``Ran`` line (a truncated ``Ran ``, ``Ran\\t``, an indented line) fails;
* that result line must be exactly ``OK``. ``OK (skipped=N)`` fails (a skip breaks the floor),
  as does any other parenthesised qualifier such as ``OK (expected failures=1)``, and
  ``FAILED (...)``;
* a result-shaped line (``OK``, ``OK (...)``, ``FAILED``, ``FAILED (...)``) that is not the
  result of a block is an orphan and fails; in real bench output every such line is a result;
* no block at all, ``Ran 0 tests``, an incomplete block, any skipped-test marker anywhere in
  the log, or a total below the floor in ``--min-tests-file`` fails.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
SEPARATOR = "-" * 70
RAN_RE = re.compile(r"^Ran (\d+) tests? in [0-9]+(?:\.[0-9]+)?s$")
# Any line that, once stripped, is "Ran" alone or "Ran" + whitespace must be a full RAN_RE match.
RAN_SHAPED_RE = re.compile(r"^Ran(?:\s|$)")
RESULT_SHAPED_RE = re.compile(r"^(?:OK|FAILED)\b")
SKIP_RE = re.compile(r"skipped=\d+|\bSKIPPED\b|\bskipped '")


def _lines(log: str) -> list[str]:
    return [ANSI_RE.sub("", line).rstrip() for line in log.splitlines()]


def check(log: str, min_tests: int) -> tuple[int, str | None]:
    """Return (tests ran, failure reason or None)."""
    if min_tests < 1:
        return 0, f"Frappe test floor must be at least 1, got {min_tests}"
    lines = _lines(log)
    total = 0
    blocks = 0
    i = 0
    while i < len(lines):
        if lines[i] == SEPARATOR:
            if i + 1 >= len(lines) or not RAN_RE.fullmatch(lines[i + 1]):
                return (
                    total,
                    f"line {i + 1}: incomplete block "
                    "(separator not followed by a well-formed Ran line)",
                )
            i += 1
        elif RAN_SHAPED_RE.match(lines[i].strip()) and not RAN_RE.fullmatch(lines[i]):
            # Checked on the stripped line so a truncated "Ran " (which right-stripping turns
            # into a bare "Ran"), "Ran\t" or an indented Ran line cannot slip through.
            return total, f"line {i + 1}: malformed Ran line"
        m = RAN_RE.fullmatch(lines[i])
        if m is None:
            if RESULT_SHAPED_RE.match(lines[i]):
                return total, f"line {i + 1}: orphan result line {lines[i]!r} (no Ran block)"
            i += 1
            continue
        blocks += 1
        if i == 0 or lines[i - 1] != SEPARATOR:
            return total, f"line {i + 1}: 'Ran' line not preceded by the unittest separator"
        count = int(m.group(1))
        if count < 1:
            return total, f"line {i + 1}: a block ran 0 tests"
        j = i + 1
        while j < len(lines) and not lines[j]:
            j += 1
        if j == len(lines):
            return total, f"line {i + 1}: incomplete block (no result line before end of log)"
        result = lines[j]
        if result != "OK":
            if result.startswith("OK") and "skipped=" in result:
                return total, f"line {j + 1}: Frappe test suite reported skipped tests: {result!r}"
            return total, f"line {j + 1}: Frappe test block did not end with a bare OK: {result!r}"
        total += count
        i = j + 1
    if blocks == 0:
        return 0, "no 'Ran N tests' total found in the Frappe test log"
    if SKIP_RE.search("\n".join(lines)):
        return total, "Frappe test suite reported skipped tests"
    if total < min_tests:
        return total, f"expected at least {min_tests} Frappe tests to run, found {total}"
    return total, None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check a bench run-tests log")
    parser.add_argument("log", type=Path)
    parser.add_argument("--min-tests-file", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        floor_text = args.min_tests_file.read_text(encoding="utf-8").strip()
        if not re.fullmatch(r"[0-9]+", floor_text):
            raise ValueError("expected a positive integer")
        min_tests = int(floor_text)
        if min_tests < 1:
            raise ValueError("expected a positive integer")
    except (OSError, UnicodeError, ValueError) as exc:
        print(
            f"Error: invalid Frappe test floor file {args.min_tests_file}: {exc}", file=sys.stderr
        )
        return 1
    total, error = check(args.log.read_text(encoding="utf-8", errors="replace"), min_tests)
    if error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    print(f"Verified Frappe tests ran: {total} (0 skipped, OK)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
