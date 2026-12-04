"""Strict dotenv subset shared by deploy/create-site.sh and Docker Compose (`--env-file`).

Both tools are given the SAME file. To guarantee they see identical values, only the subset on
which Compose's dotenv parser and this parser agree is accepted; anything else is rejected with
the offending line number (the value itself is never printed):

* blank lines and full-line comments whose first non-space character is ``#``
* ``KEY=VALUE`` with ``KEY`` matching ``[A-Za-z_][A-Za-z0-9_]*``, no spaces around ``=``,
  no ``export`` prefix, each key at most once
* ``VALUE`` is one of
  - unquoted: no whitespace, quotes, ``#``, ``$``, backslash or backtick
  - ``'single quoted'``: no ``'`` inside
  - ``"double quoted"``: no ``"``, ``$``, backslash or backtick inside
  (so: no inline comments, no interpolation, no escapes, no multi-line values)
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
UNQUOTED_RE = re.compile(r"[^\s'\"#$\\`]*")
SINGLE_RE = re.compile(r"'([^'\r\n]*)'")
DOUBLE_RE = re.compile(r"\"([^\"$\\`\r\n]*)\"")
PLACEHOLDER_PREFIX = "CHANGE_ME"
REQUIRED_SECRETS = ("DB_PASSWORD", "ADMIN_PASSWORD", "N8N_ENCRYPTION_KEY")


class EnvFileError(Exception):
    """The env file uses syntax outside the supported subset or fails preflight."""


def parse(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for lineno, raw in enumerate(text.split("\n"), start=1):
        line = raw[:-1] if raw.endswith("\r") else raw
        stripped = line.strip()
        if stripped == "" or stripped.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or not KEY_RE.fullmatch(key):
            raise EnvFileError(f"line {lineno}: expected KEY=VALUE with KEY [A-Za-z_][A-Za-z0-9_]*")
        if key in values:
            raise EnvFileError(f"line {lineno}: duplicate key {key}")
        if (m := SINGLE_RE.fullmatch(value)) or (m := DOUBLE_RE.fullmatch(value)):
            values[key] = m.group(1)
        elif UNQUOTED_RE.fullmatch(value):
            values[key] = value
        else:
            raise EnvFileError(
                f"line {lineno}: value of {key} is outside the supported subset "
                "(no inline comments, interpolation, escapes, spaces or unmatched quotes)"
            )
    return values


def preflight(values: dict[str, str]) -> None:
    for key in REQUIRED_SECRETS:
        value = values.get(key, "")
        if value == "" or value.startswith(PLACEHOLDER_PREFIX):
            raise EnvFileError(f"{key} is unset or still a {PLACEHOLDER_PREFIX}* placeholder")


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3) or argv[0] not in ("check", "get"):
        print("usage: envfile.py check FILE | envfile.py get FILE KEY", file=sys.stderr)
        return 2
    try:
        values = parse(Path(argv[1]).read_text(encoding="utf-8"))
        preflight(values)
        if argv[0] == "get":
            if len(argv) != 3 or argv[2] not in values:
                raise EnvFileError("requested key is not set")
            sys.stdout.write(values[argv[2]])
    except (EnvFileError, OSError) as exc:
        print(f"Error: {argv[1]}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
