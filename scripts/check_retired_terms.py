"""Fail if a tracked document uses a retired term or a local drive path.

Scope: every tracked ``*.md`` file, plus tracked text files under ``templates/`` and ``.github/``
(PR and issue templates, workflows). Files come from ``git ls-files``, so untracked files are
ignored; binary files (NUL byte or not UTF-8) are skipped. Matching is case-insensitive. Each
failure names the canonical replacement, so the fix is clear from the CI log alone.

``HISTORY_ALLOWLIST`` lists append-only history that keeps the wording in force at the time.
Do not add inline exceptions: fix the document, or narrow a rule here with a reason.

Usage: ``python3 scripts/check_retired_terms.py [ROOT] [--only PATH ...]``. ``--only`` limits
the scan to the named tracked paths (used by the PR proof); an untracked path is a usage error.
Exit codes: 0 no hits, 1 at least one hit, 2 usage error.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from fnmatch import fnmatchcase
from pathlib import Path

REVIEW_FIX = "one independent Opus exact-head review (AGENTS.md)"
DRIVE_FIX = "use a repo-relative path; never a local drive path"

# (pattern, canonical replacement). Patterns are matched case-insensitively.
RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(p, re.IGNORECASE), fix)
    for p, fix in (
        (r"dual[- ]review", REVIEW_FIX),
        (r"dual[- ]provider", REVIEW_FIX),
        (r"two[- ]reviewer", REVIEW_FIX),
        (r"two independent reviews", REVIEW_FIX),
        (r"both independent reviews", REVIEW_FIX),
        (r"reviewer [ab]\b", REVIEW_FIX),
        (r"fallback reviewer", REVIEW_FIX),
        # Windows drive path such as E:\acc-work or C:/Users; URL schemes (https://) do not match
        # because the letter is preceded by a word character.
        (r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]", DRIVE_FIX),
    )
]

# Path glob -> reason it is history. Keep this list short; each entry needs a current reason.
HISTORY_ALLOWLIST: dict[str, str] = {
    "CHANGELOG.md": "release notes record the wording in force when each change shipped",
    "evidence/*": "evidence records are point-in-time captures of what was reviewed",
    "docs/14_*": "architecture correction v1.3 is a dated record of the decisions it made",
}


def tracked_files(root: Path) -> list[str]:
    """Return the repository's tracked paths (forward slashes), as ``git ls-files`` reports them."""
    git_path = shutil.which("git")
    if git_path is None:
        raise SystemExit("error: git is required to list tracked files but was not found on PATH")
    out = subprocess.run(  # noqa: S603 - argv list, no shell
        [git_path, "ls-files", "-z"], cwd=root, capture_output=True, check=True
    ).stdout
    return [path for path in out.decode("utf-8").split("\0") if path]


def in_scope(rel: str) -> bool:
    """Return True for Markdown anywhere and text under ``templates/`` and ``.github/``."""
    return rel.endswith(".md") or rel.startswith(("templates/", ".github/"))


def is_history(rel: str) -> bool:
    """Return True if ``rel`` matches a history allowlist glob."""
    return any(fnmatchcase(rel, pattern) for pattern in HISTORY_ALLOWLIST)


def read_text(path: Path) -> str | None:
    """Return the file as UTF-8 text, or None for binary or undecodable files."""
    data = path.read_bytes()
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def check_text(rel: str, text: str) -> list[str]:
    """Return formatted failure strings for every retired term or drive path in ``text``."""
    failures: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for pattern, fix in RULES:
            for match in pattern.finditer(line):
                failures.append(f'{rel}:{lineno}: "{match.group(0)}" -> {fix}')
    return failures


def main(root: Path, only: list[str] | None = None) -> int:
    """Scan in-scope tracked files under ``root``; return 1 if a retired term or drive path hits."""
    tracked = tracked_files(root)
    if only is not None:
        unknown = [path for path in only if path not in tracked]
        if unknown:
            print(f"check_retired_terms: not tracked: {', '.join(unknown)}")
            return 2
        wanted = set(only)
        tracked = [path for path in tracked if path in wanted]

    failures: list[str] = []
    for rel in tracked:
        if not in_scope(rel) or is_history(rel):
            continue
        text = read_text(root / rel)
        if text is not None:
            failures.extend(check_text(rel, text))
    for failure in failures:
        print(failure)
    print(f"check_retired_terms: {len(failures)} retired term(s) or drive path(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("root", nargs="?", default=".", type=Path)
    parser.add_argument("--only", action="append", default=None, metavar="PATH")
    args = parser.parse_args()
    sys.exit(main(args.root, args.only))
