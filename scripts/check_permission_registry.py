"""Fail if an ACC DocType has no explicit permissions or grants a role outside the registry.

Scope: every ``apps/ai_call_center/**/doctype/*/*.json`` file. The allowed roles live in
``scripts/permission_registry.json`` (``allowed_roles``), the one place that decides who may hold
a DocType grant. Rules:

1. A DocType needs at least one ``permissions`` row. A child table (``"istable": 1``) is exempt:
   its permissions come from the parent DocType by design.
2. Every row needs a ``role``, and that role must be in ``allowed_roles``.

Do not add inline exceptions. Fix the DocType, or change the registry in an owner-approved PR
(authorization policy is a Full Stop area).

Usage: ``python3 scripts/check_permission_registry.py [ROOT]``. Exit codes: 0 pass, 1 violations,
2 registry unreadable.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
REGISTRY_REL = "scripts/permission_registry.json"
DOCTYPE_GLOB = "apps/ai_call_center/**/doctype/*/*.json"


def load_allowed_roles(registry: Path) -> frozenset[str]:
    """Return the ``allowed_roles`` list from the registry file as a set."""
    data = json.loads(registry.read_text(encoding="utf-8"))
    roles = data.get("allowed_roles")
    if not isinstance(roles, list) or not all(isinstance(role, str) for role in roles):
        raise ValueError(f"{REGISTRY_REL}: allowed_roles must be a list of role names")
    return frozenset(roles)


def check_doctype(rel: str, doc: dict[str, Any], allowed: frozenset[str]) -> list[str]:
    """Return the violations for one parsed DocType JSON (empty list if it passes)."""
    rows = doc.get("permissions") or []
    if not rows:
        if doc.get("istable") == 1:
            return []
        return [
            f"{rel}: no explicit permissions rows. Fix: add a permissions row for an "
            f"allowlisted role ({REGISTRY_REL}); child tables (istable 1) are exempt."
        ]
    violations: list[str] = []
    for index, row in enumerate(rows):
        role = row.get("role") if isinstance(row, dict) else None
        if not isinstance(role, str) or not role:
            violations.append(
                f"{rel}: permissions row {index} has no role. Fix: set role to an "
                f"allowlisted role ({REGISTRY_REL})."
            )
        elif role not in allowed:
            violations.append(
                f"{rel}: permissions row {index} grants role {role!r}, not in {REGISTRY_REL}. "
                "Fix: grant an allowlisted role instead; adding a role to the registry changes "
                "authorization policy and needs owner approval (Full Stop)."
            )
    return violations


def check_tree(root: Path, allowed: frozenset[str]) -> list[str]:
    """Return every violation under ``root`` for the ACC DocType JSON files."""
    violations: list[str] = []
    for path in sorted(root.glob(DOCTYPE_GLOB)):
        rel = path.relative_to(root).as_posix()
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            violations.append(f"{rel}: unreadable DocType JSON ({exc}). Fix: make it valid JSON.")
            continue
        if not isinstance(doc, dict):
            violations.append(f"{rel}: DocType JSON is not an object. Fix: make it a DocType.")
            continue
        violations.extend(check_doctype(rel, doc, allowed))
    return violations


def main(argv: list[str]) -> int:
    """Run the check on ``ROOT`` (default: this repository) and print violations to stderr."""
    root = Path(argv[1]).resolve() if len(argv) > 1 else REPO
    try:
        allowed = load_allowed_roles(root / REGISTRY_REL)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"check_permission_registry: cannot read registry: {exc}", file=sys.stderr)
        return 2
    violations = check_tree(root, allowed)
    for line in violations:
        print(line, file=sys.stderr)
    if violations:
        print(f"check_permission_registry: {len(violations)} violation(s)", file=sys.stderr)
        return 1
    print("check_permission_registry: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
