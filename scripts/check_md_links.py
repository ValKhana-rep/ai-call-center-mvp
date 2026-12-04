"""Fail if any Markdown file links to a relative path that does not exist.

Uses ``markdown-it-py`` (CommonMark parser). External (scheme and protocol-relative
``//host``) links and pure in-page anchors are ignored; failures report the link's own
source line. Checks inline links/images (including resolved reference-style links),
skips fenced/indented code blocks, strips fragments and queries, percent-decodes targets,
reports invalid decoded paths as per-link failures, and rejects targets that resolve
outside the repository root.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from urllib.parse import unquote

from markdown_it import MarkdownIt

SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
SKIP_DIRS = {".git", ".venv", "node_modules"}


def iter_targets(text: str) -> list[tuple[int, str]]:
    """Return (line number, raw target) for every inline link or image."""
    parser = MarkdownIt("commonmark")
    found: list[tuple[int, str]] = []
    for token in parser.parse(text):
        if token.type != "inline" or not token.children:
            continue
        # Start at the block's first line and advance on every soft/hard line break, so each
        # link reports the source line it actually starts on.
        lineno = (token.map[0] + 1) if token.map else 1
        for child in token.children:
            if child.type in ("softbreak", "hardbreak"):
                lineno += 1
            elif child.type == "link_open":
                href = child.attrs.get("href")
                if isinstance(href, str):
                    found.append((lineno, href))
            elif child.type == "image":
                src = child.attrs.get("src")
                if isinstance(src, str):
                    found.append((lineno, src))
    return found


def check_target(md: Path, root: Path, target: str) -> str | None:
    """Return a failure reason for ``target`` linked from ``md``, or None if it is fine."""
    # Scheme links, protocol-relative ``//host/path`` links and in-page anchors are external.
    if SCHEME.match(target) or target.startswith(("#", "//")):
        return None
    path = unquote(target.split("#", 1)[0].split("?", 1)[0])
    if not path:
        return None
    if "\x00" in path:
        return "invalid link target"
    try:
        root_resolved = root.resolve()
        # GitHub-style single leading '/' resolves relative to the repository root.
        if path.startswith("/"):
            resolved = (root / path[1:]).resolve()
        else:
            resolved = (md.parent / path).resolve()
        if not resolved.is_relative_to(root_resolved):
            return "outside repository root"
        if not resolved.exists():
            return "broken link"
    except (OSError, ValueError):
        return "invalid link target"
    return None


def check_file(md: Path, root: Path) -> list[str]:
    """Return formatted failure strings for all broken/invalid links in ``md``."""
    failures: list[str] = []
    for lineno, target in iter_targets(md.read_text(encoding="utf-8")):
        reason = check_target(md, root, target)
        if reason:
            failures.append(f"{md.relative_to(root)}:{lineno}: {reason} -> {target}")
    return failures


def main(root: Path) -> int:
    """Check all Markdown files under ``root`` and return 1 if any link fails."""
    failures: list[str] = []
    for md in sorted(root.rglob("*.md")):
        if any(part in SKIP_DIRS for part in md.relative_to(root).parts):
            continue
        failures.extend(check_file(md, root))
    for f in failures:
        print(f)
    print(f"check_md_links: {len(failures)} broken link(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")))
