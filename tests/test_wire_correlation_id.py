"""AUTO-02 review blocker: the outbound ``correlation_id`` is a keyed pseudonym (docs/12 §4.1).

``events.py`` imports Frappe and the app targets Python 3.14, so the root (Frappe-free, 3.12)
suite cannot import it. This test extracts the pure pseudonym function and its purpose constants
from the source with ``ast`` and runs them against a stub pepper; the committing Frappe tests
(``test_auto02_*``) prove the real payload, ``get_event`` and webhook body.
"""

import ast
import hashlib
import hmac
from pathlib import Path
from types import SimpleNamespace
from typing import Any

APP = Path(__file__).resolve().parents[1] / "apps" / "ai_call_center" / "ai_call_center"
EVENTS = APP / "events.py"
PEPPER = b"synthetic-test-pepper-not-a-secret"
MARKER = "Jane.Doe.Synthetic-0042"  # name-shaped: passes the boundary's correlation-ID shape check
CONSTANTS = {"CORRELATION_ID_PURPOSE", "ENTITY_ID_PURPOSE"}


def _target(node: ast.stmt) -> str | None:
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        target: ast.expr = node.targets[0]
    elif isinstance(node, ast.AnnAssign):
        target = node.target
    else:
        return None
    return target.id if isinstance(target, ast.Name) else None


def load(pepper: bytes = PEPPER) -> dict[str, Any]:
    tree = ast.parse(EVENTS.read_text(encoding="utf-8"))
    wanted: list[ast.stmt] = [
        node
        for node in tree.body
        if _target(node) in CONSTANTS
        or (isinstance(node, ast.FunctionDef) and node.name == "wire_correlation_id")
    ]
    assert len(wanted) == 3, [ast.dump(n)[:40] for n in wanted]
    namespace: dict[str, Any] = {
        "hashlib": hashlib,
        "hmac": hmac,
        "sessions": SimpleNamespace(_pepper=lambda: pepper),
    }
    module = ast.fix_missing_locations(ast.Module(body=wanted, type_ignores=[]))
    exec(compile(module, str(EVENTS), "exec"), namespace)  # noqa: S102
    return namespace


def _expected(message: str) -> str:
    return hmac.new(PEPPER, message.encode(), hashlib.sha256).hexdigest()


def test_wire_correlation_id_is_the_documented_keyed_pseudonym() -> None:
    wire = load()["wire_correlation_id"](MARKER)
    assert wire == _expected(f"event.correlation_id.v1:{MARKER}")
    assert len(wire) == 64
    assert set(wire) <= set("0123456789abcdef")
    assert "Jane" not in wire
    assert MARKER not in wire


def test_wire_correlation_id_is_deterministic_distinct_and_pepper_keyed() -> None:
    ns = load()
    first = ns["wire_correlation_id"](MARKER)
    assert first == ns["wire_correlation_id"](MARKER)
    assert first != ns["wire_correlation_id"]("John.Roe.Synthetic-0043")
    assert first != load(b"another-synthetic-pepper")["wire_correlation_id"](MARKER)


def test_wire_correlation_id_keeps_absence_and_has_its_own_purpose() -> None:
    ns = load()
    assert ns["wire_correlation_id"](None) is None
    assert ns["wire_correlation_id"]("") == ""
    # Not the entity pseudonym of the same text: a different purpose string.
    entity = _expected(f"{ns['ENTITY_ID_PURPOSE']['Contact']}:{MARKER}")
    assert ns["wire_correlation_id"](MARKER) != entity
    assert ns["CORRELATION_ID_PURPOSE"] not in set(ns["ENTITY_ID_PURPOSE"].values())
