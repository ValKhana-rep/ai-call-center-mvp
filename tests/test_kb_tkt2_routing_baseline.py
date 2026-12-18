"""KB-TKT: the deterministic routing rules and their 100-case baseline, without a Frappe site.

``ticket_rules.py`` imports nothing from Frappe, so the repository suite runs the exact function
the site runs, on the same labelled data the Frappe test ``test_kb_tkt2_rules.py`` uses (docs/05
"Decision model evaluation", docs/12 §5). Gate: zero critical false negatives; the scored
baseline metrics are pinned.
"""

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "apps" / "ai_call_center" / "ai_call_center"
CASES = APP / "tests" / "data" / "kb_tkt2_routing_cases.json"
BASELINE = {
    "scored": 80,
    "exact": 77,
    "team": 77,
    "priority": 79,
    "critical": 10,
    "critical_false_negatives": 0,
}


def load_rules() -> ModuleType:
    name = "kb_tkt2_ticket_rules"
    spec = importlib.util.spec_from_file_location(name, APP / "ticket_rules.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve the module by name
    spec.loader.exec_module(module)
    return module


RULES = load_rules()


def cases() -> list[dict[str, Any]]:
    data: list[dict[str, Any]] = json.loads(CASES.read_text(encoding="utf-8"))["cases"]
    return data


def test_rules_module_has_no_frappe_dependency() -> None:
    source = (APP / "ticket_rules.py").read_text(encoding="utf-8")
    assert "import frappe" not in source
    assert "from frappe" not in source


def test_case_set_shape() -> None:
    data = cases()
    assert len(data) == 100
    assert len({c["id"] for c in data}) == 100
    for category in RULES.CATEGORIES:
        in_category = [c for c in data if c["category"] == category]
        assert len(in_category) == 20, category
        assert sum(c["split"] == "tuning" for c in in_category) == 4, category
    for case in data:
        assert case["expected"]["team"] in RULES.TEAMS
        assert case["expected"]["priority"] in RULES.PRIORITIES


def test_hundred_case_baseline() -> None:
    metrics = dict.fromkeys(BASELINE, 0)
    for case in cases():
        decision = RULES.route(case["category"], case["text"])
        # Council C1: every AI ticket routes there
        assert decision.team == RULES.FRONT_DESK, case["id"]
        expected = case["expected"]
        got = (decision.native_team, decision.priority, decision.critical)
        want = (expected["team"], expected["priority"], expected["critical"])
        if case["split"] == "tuning":
            assert got == want, case["id"]
            continue
        metrics["scored"] += 1
        metrics["exact"] += got == want
        metrics["team"] += got[0] == want[0]
        metrics["priority"] += got[1] == want[1]
        metrics["critical"] += want[2]
        metrics["critical_false_negatives"] += want[2] and not got[2]
    assert metrics == BASELINE


def test_overrides_and_determinism() -> None:
    critical = RULES.route("faq", "What are your hours? I have chest pain.")
    assert critical.team == RULES.FRONT_DESK
    assert (critical.native_team, critical.priority, critical.critical) == (
        "Clinical Escalations",
        "Urgent",
        True,
    )
    sensitive = RULES.route("booking", "Tell me another patient's appointment time")
    assert sensitive.team == RULES.FRONT_DESK
    assert (sensitive.native_team, sensitive.priority) == ("Privacy Review", "High")
    repeat = RULES.route("billing_complaint", "Charged twice, third time calling")
    assert repeat.team == RULES.FRONT_DESK
    assert (repeat.native_team, repeat.priority) == ("Billing", "High")
    escalation = RULES.route(RULES.ESCALATION, "Please have someone call me back")
    assert (escalation.team, escalation.priority) == (RULES.FRONT_DESK, "High")
    assert RULES.route("faq", "my tissue sample").team == "Front Desk"  # whole-word terms only
    assert RULES.route("faq", "x") == RULES.route("faq", "x")
    try:
        RULES.route("unknown", "x")
    except ValueError:
        pass
    else:
        raise AssertionError("unknown category accepted")
