"""Fail if a test asserts in a way that can pass when the behaviour is wrong.

Scans ``tests/``, ``agent/tests/`` and ``apps/**/tests/`` with ``ast`` and prints
``path:line: RULE: message`` per violation; each message names the fix. Run with no arguments
(Main and CI); ``--root DIR`` scans another tree (proof checks).

- DET001: substring check on a generated name in ``json.dumps`` (PR #27 c6ec41c, PR #33 0291763).
- DET002: regex over the text of a source file. Narrow on purpose: date and wall-clock rules
  (PR #74/#75) are deferred because main has legitimate hits.
- DET000 (skip, not a failure): a file the running interpreter cannot parse is noted on stderr.
  Syntax is enforced by ruff/compile on CI's Python 3.14; CI runs this scan under 3.14 too, and
  root pytest runs its unit tests on 3.12, where a 3.14-only file is skipped.
"""

import ast
import re
import sys
from collections.abc import Iterator
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TEST_DIRS = ("tests", "agent/tests")
APPS_DIR = "apps"

DET001_MESSAGE = (
    "compare parsed fields, not a substring of json.dumps: parse the response body and assert on "
    "the field (for example body['message']['result'] == [...]), or count leaks with a helper that "
    "matches whole tokens; a raw generated name also matches inside digits and random ids"
)
DET002_MESSAGE = (
    "assert on behaviour, not on source text: import the module and call it, or assert on the "
    "parsed config value; a regex over a source file still passes when the code under test is wrong"
)

ASSERT_SUBSTRING_CALLS = frozenset({"assertIn", "assertNotIn"})
REGEX_METHODS = frozenset({"search", "match", "fullmatch", "findall", "finditer"})
SOURCE_LITERAL_RE = re.compile(r"""['"][^'"]*\.(?:py|pyi|js|mjs|cjs|ts|tsx|sh)['"]""")

Violation = tuple[Path, int, str, str]
Skip = tuple[Path, int]


def iter_test_files(root: Path) -> Iterator[Path]:
    """Yield the Python files under the test trees of ``root``, sorted and de-duplicated."""
    seen: set[Path] = set()
    for rel in TEST_DIRS:
        base = root / rel
        if base.is_dir():
            seen.update(p for p in base.rglob("*.py"))
    apps = root / APPS_DIR
    if apps.is_dir():
        for path in apps.rglob("*.py"):
            if "tests" in path.relative_to(apps).parts[:-1]:
                seen.add(path)
    yield from sorted(seen)


def _dotted(node: ast.expr) -> str | None:
    """Return ``a.b.c`` for a Name/Attribute chain, else None."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _is_generated_name(node: ast.expr) -> bool:
    """True for ``x["name"]`` and ``x.name``: a generated record name."""
    if isinstance(node, ast.Subscript):
        key = node.slice
        return isinstance(key, ast.Constant) and key.value == "name"
    return isinstance(node, ast.Attribute) and node.attr == "name"


def _is_json_dumps(node: ast.expr) -> bool:
    return isinstance(node, ast.Call) and _dotted(node.func) == "json.dumps"


class _SubstringVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.lines: list[int] = []

    def visit_Compare(self, node: ast.Compare) -> None:
        if (
            len(node.ops) == 1
            and isinstance(node.ops[0], (ast.In, ast.NotIn))
            and _is_generated_name(node.left)
            and _is_json_dumps(node.comparators[0])
        ):
            self.lines.append(node.lineno)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        name = _dotted(node.func)
        if (
            name is not None
            and name.rsplit(".", 1)[-1] in ASSERT_SUBSTRING_CALLS
            and len(node.args) >= 2
            and _is_generated_name(node.args[0])
            and _is_json_dumps(node.args[1])
        ):
            self.lines.append(node.lineno)
        self.generic_visit(node)


def _module_assignments(tree: ast.Module) -> dict[str, ast.expr]:
    """Map a module-level ``NAME = value`` to its value (last assignment wins)."""
    values: dict[str, ast.expr] = {}
    for stmt in tree.body:
        if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1:
            continue
        target = stmt.targets[0]
        if isinstance(target, ast.Name):
            values[target.id] = stmt.value
    return values


def _is_source_path(receiver: ast.expr, text: str, assigned: dict[str, ast.expr]) -> bool:
    """True when a ``.read_text()`` receiver names a source file by a source-extension literal."""
    segments = [ast.get_source_segment(text, receiver) or ""]
    if isinstance(receiver, ast.Name) and receiver.id in assigned:
        value = assigned[receiver.id]
        segments.append(ast.get_source_segment(text, value) or "")
    joined = " ".join(segments)
    return SOURCE_LITERAL_RE.search(joined) is not None


def _source_regex_lines(tree: ast.Module, text: str) -> list[int]:
    assigned = _module_assignments(tree)
    lines: list[int] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr not in REGEX_METHODS:
            continue
        args = [*node.args, *(kw.value for kw in node.keywords)]
        for arg in args:
            for inner in ast.walk(arg):
                if (
                    isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Attribute)
                    and inner.func.attr == "read_text"
                    and _is_source_path(inner.func.value, text, assigned)
                ):
                    lines.append(node.lineno)
    return sorted(set(lines))


def check_file(path: Path, root: Path) -> tuple[list[Violation], Skip | None]:
    """Return the violations in one file, or a skip note if the interpreter cannot parse it."""
    rel = path.relative_to(root)
    text = path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError as exc:
        # Not a failure: a newer-syntax file (for example Python 3.14 ``except A, B:``) is
        # valid on CI but unparseable on the 3.12 that uv picks locally; ruff/compile covers it.
        return [], (rel, exc.lineno or 1)
    found: list[Violation] = []
    substring = _SubstringVisitor()
    substring.visit(tree)
    found.extend((rel, line, "DET001", DET001_MESSAGE) for line in substring.lines)
    found.extend((rel, line, "DET002", DET002_MESSAGE) for line in _source_regex_lines(tree, text))
    return sorted(found, key=lambda item: item[1]), None


def main(root: Path) -> int:
    """Print every violation under ``root`` and return 1 if there is any."""
    violations: list[Violation] = []
    scanned = 0
    for path in iter_test_files(root):
        scanned += 1
        found, skip = check_file(path, root)
        violations.extend(found)
        if skip is not None:
            rel, line = skip
            version = f"{sys.version_info.major}.{sys.version_info.minor}"
            print(
                f"DET000 skipped: {rel.as_posix()}:{line} cannot parse with Python {version}",
                file=sys.stderr,
            )
    for rel, line, rule, message in violations:
        print(f"{rel.as_posix()}:{line}: {rule}: {message}")
    if violations:
        print(f"check_test_determinism: {len(violations)} violation(s) in {scanned} test file(s)")
        return 1
    print(f"check_test_determinism: ok ({scanned} test file(s))")
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    target = REPO_ROOT
    if args[:1] == ["--root"] and len(args) == 2:
        target = Path(args[1]).resolve()
    elif args:
        raise SystemExit("usage: check_test_determinism.py [--root DIR]")
    sys.exit(main(target))
