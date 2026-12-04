"""OC-13: the Frappe tests' literal published method table equals the docs/12 §2.1 table.

The Frappe suite (which runs on a bench without ``docs/``) asserts the registry and the committed
event rows against ``PUBLISHED_METHODS`` in ``apps/ai_call_center/ai_call_center/tests/support.py``;
this test binds that literal to the documented table, so code, tests and docs cannot diverge.
"""

import ast
import re
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "12_IMPLEMENTATION_CONTRACT_DETAILS.md"
SUPPORT = ROOT / "apps" / "ai_call_center" / "ai_call_center" / "tests" / "support.py"
TABLE_HEADER = "| Method | Keyed | §4 event rows per committed operation | Status |"
COUNTS = {"exactly one": 1}


def _event_list(text: str) -> tuple[str, ...]:
    events: list[str] = []
    for count_text, event in re.findall(r"(exactly one) `([a-z_.]+)`", text):
        events.extend([event] * COUNTS[count_text])
    assert events, f"unparsed event cell: {text}"
    return tuple(events)


def parse_events(cell: str) -> Any:
    """Events cell -> literal: ``—`` -> ``()``; ``exactly one `e` `` -> ``("e",)``; and the
    per-action form (NOD-02c ``execute_action``)
    ``by action: `a` → exactly one `e1`; `b` → exactly one `e2` ``
    -> ``{"a": ("e1",), "b": ("e2",)}``."""
    if cell == "—":
        return ()
    if cell.startswith("by action:"):
        per_action = {}
        for part in cell.removeprefix("by action:").split(";"):
            action = re.match(r"\s*`([a-z_]+)` →", part)
            assert action, f"unparsed per-action event cell: {cell}"
            per_action[action.group(1)] = _event_list(part)
        return per_action
    return _event_list(cell)


def documented_methods() -> dict[str, dict[str, Any]]:
    lines = DOC.read_text(encoding="utf-8").splitlines()
    start = lines.index(TABLE_HEADER) + 2  # skip the separator row
    methods: dict[str, dict[str, Any]] = {}
    for line in lines[start:]:
        if not line.startswith("|"):
            break
        method_cell, keyed_cell, events_cell = (c.strip() for c in line.strip("|").split("|")[:3])
        method = re.match(r"`([a-z_.]+)`", method_cell)
        assert method, line
        kind = re.search(r"kind `([^`]+)`", keyed_cell)
        methods[method.group(1)] = {
            "keyed": keyed_cell.startswith("yes"),
            "kind": kind.group(1) if kind else None,
            "events": parse_events(events_cell),
        }
    return methods


def frappe_test_literal() -> Any:
    tree = ast.parse(SUPPORT.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "PUBLISHED_METHODS" for t in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError("PUBLISHED_METHODS not found in tests/support.py")


def test_published_method_table_matches_frappe_test_literal() -> None:
    documented = documented_methods()
    assert documented, "docs/12 §2.1 published method table is empty"
    assert frappe_test_literal() == documented


def test_event_cell_forms() -> None:
    assert parse_events("—") == ()
    assert parse_events("exactly one `followup.requested`") == ("followup.requested",)
    cell = "by action: `a_b` → exactly one `x.y`; `c` → exactly one `z.w`"
    assert parse_events(cell) == {"a_b": ("x.y",), "c": ("z.w",)}
    for bad in ("by action: a → exactly one `x.y`", "by action: `a` → `x.y`", "one `x.y`"):
        try:
            parse_events(bad)
        except AssertionError:
            continue
        raise AssertionError(f"accepted malformed cell: {bad}")
