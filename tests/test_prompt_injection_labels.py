"""Injection test modules are labelled as deterministic/mocked, never as model acceptance.

DETERMINISTIC/MOCK — not a substitute for real-model acceptance.

The checks added under ``test_prompt_injection_*`` (root, Frappe app and agent) run no
model. Their module docstrings must say so, so that a green run here cannot be read as
evidence of model behaviour. Owner rule (2026-12-10, OWNER-DECISIONS item 5):
deterministic and mocked tests do NOT substitute for real-model acceptance.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
LABEL = "DETERMINISTIC/MOCK — not a substitute for real-model acceptance"
SEARCH_ROOTS = (
    REPO / "tests",
    REPO / "apps" / "ai_call_center" / "ai_call_center" / "tests",
    REPO / "agent" / "tests",
)


def injection_modules() -> list[Path]:
    found: list[Path] = []
    for root in SEARCH_ROOTS:
        found.extend(sorted(root.glob("test_prompt_injection*.py")))
    return found


def test_each_test_root_contributes_an_injection_module() -> None:
    for root in SEARCH_ROOTS:
        assert list(root.glob("test_prompt_injection*.py")), f"no injection module in {root}"


def test_every_injection_module_docstring_carries_the_deterministic_mock_label() -> None:
    for path in injection_modules():
        docstring = ast.get_docstring(ast.parse(path.read_text(encoding="utf-8"))) or ""
        assert LABEL in docstring, f"{path.relative_to(REPO)} lacks the deterministic/mock label"


def test_no_injection_module_claims_that_model_acceptance_passed() -> None:
    for path in injection_modules():
        claim = "acceptance " + "passed"  # built here so this file does not match itself
        assert claim not in path.read_text(encoding="utf-8").lower(), path.name
