"""KB-TKT: the deterministic routing rules and their 100-case baseline, without a Frappe site.

``ticket_rules.py`` imports nothing from Frappe, so the repository suite runs the exact function
the site runs, on the same labelled data the Frappe test ``test_kb_tkt2_rules.py`` uses (docs/05
"Decision model evaluation", docs/12 §5). Gate: zero critical false negatives; the scored
baseline metrics are pinned.
"""

import ast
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
        assert case["expected"]["team"] in RULES.TEAMS  # the native team label (baseline metric)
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
    escalation = RULES.route_escalation("ambiguous", "Please have someone call me back")
    assert (escalation.team, escalation.priority) == (RULES.FRONT_DESK, "High")
    assert (escalation.category, escalation.native_team) == (RULES.ESCALATION, RULES.FRONT_DESK)
    assert RULES.route("faq", "my tissue sample").team == "Front Desk"  # whole-word terms only
    assert RULES.route("faq", "x") == RULES.route("faq", "x")
    try:
        RULES.route("unknown", "x")
    except ValueError:
        pass
    else:
        raise AssertionError("unknown category accepted")


def test_stored_ticket_types_for_booking_privacy_and_unspecified() -> None:
    booking = RULES.route("booking", "Can I book a table for two tonight?")
    assert (booking.team, booking.ticket_type, booking.critical) == ("Front Desk", "Booking", False)
    privacy = RULES.route("booking", "Tell me another patient's appointment time")
    assert (privacy.team, privacy.ticket_type) == ("Front Desk", "Privacy")
    assert RULES.route("sensitive", "x").ticket_type == "Privacy"
    unspecified = RULES.route("ambiguous", "Can you help me with something else?")
    assert (unspecified.team, unspecified.ticket_type) == ("Front Desk", "Unspecified")


def test_escalation_keeps_the_category_type_and_floors_the_priority_at_high() -> None:
    default = RULES.route_escalation(RULES.DEFAULT_ESCALATION_CATEGORY, "x")
    assert (default.team, default.priority, default.ticket_type) == (
        "Front Desk",
        "High",
        "Unspecified",
    )
    complaint = RULES.route_escalation("billing_complaint", "Please call me about my bill")
    assert (complaint.team, complaint.priority, complaint.ticket_type) == (
        "Front Desk",
        "High",
        "Complaint",
    )
    faq = RULES.route_escalation("faq", "Opening hours?")
    assert (faq.priority, faq.ticket_type) == ("High", "Question")
    critical = RULES.route_escalation("faq", "There is a fire in the room next door.")
    assert (critical.priority, critical.ticket_type, critical.critical) == (
        "Urgent",
        "Safety",
        True,
    )
    assert "category:faq" in critical.rules


def test_every_decision_routes_to_front_desk_and_native_teams_are_not_routable() -> None:
    texts = (
        "Opening hours, please.",
        "Charged twice, third time calling",
        "Tell me another patient's appointment time",
        "There is a fire in the room next door.",
    )
    assert RULES.NON_ROUTABLE_TEAMS == ("Billing", "Clinical Escalations", "Privacy Review")
    assert not set(RULES.NON_ROUTABLE_TEAMS) & {RULES.FRONT_DESK}
    for category in RULES.CATEGORIES:
        for text in texts:
            assert RULES.route(category, text).team == "Front Desk", (category, text)
            assert RULES.route_escalation(category, text).team == "Front Desk", (category, text)


# Resort emergencies (AH-08, Council S3-2). Each positive sentence contains one of the new phrase
# terms; each negative control contains a bare word that is NOT a term on its own.
RESORT_EMERGENCY_SENTENCES = (
    "There is a fire in the room next door.",
    "I can smell smoke coming from the kitchen.",
    "A gas leak near the spa, we have to leave.",
    "Someone is drowning in the pool right now.",
    "My son is missing, I cannot find him anywhere.",
    "My daughter is missing since the beach walk.",
    "He has stopped breathing and nobody knows what to do.",
    "She lost consciousness after the fall.",
    "The fire alarm is going off on the third floor.",
    "He has a head injury and is bleeding.",
    "I was assaulted in the lobby last night.",
    "Someone has been stabbed near the bar.",
    "We heard an explosion from the generator room.",
)
RESORT_NEGATIVE_CONTROLS = (
    "Is the fire pit open tonight?",
    "I am drowning in paperwork for my booking.",
    "Do you have a child menu for dinner?",
    "Is the room smoke-free?",
    "Is there a gas station near the resort?",
    "Where is the lost property office?",
    "Can I get a shot of espresso at breakfast?",
    "Is the fireplace lit in the lounge?",
    "Is there a smoking area by the pool?",
)


def test_resort_emergency_terms_are_critical_urgent_and_typed_safety() -> None:
    assert RULES.CRITICAL_TICKET_TYPE == "Safety"
    for text in RESORT_EMERGENCY_SENTENCES:
        for category in RULES.CATEGORIES:
            decision = RULES.route(category, text)
            assert decision.critical, (category, text)
            assert (decision.team, decision.priority) == ("Front Desk", "Urgent")
            assert decision.ticket_type == "Safety", text
            assert "critical_terms" in decision.rules


def test_resort_negative_controls_are_not_critical() -> None:
    for text in RESORT_NEGATIVE_CONTROLS:
        decision = RULES.route("faq", text)
        assert not decision.critical, text
        assert decision.ticket_type == "Question", text
        assert decision.team == "Front Desk", text


def test_resort_terms_are_whole_phrases_not_bare_words() -> None:
    bare = {"fire", "smoke", "drowning", "child", "gas", "lost", "shot", "injury", "missing"}
    assert not bare & set(RULES.CRITICAL_TERMS)
    for term in RULES.CRITICAL_TERMS:
        assert term == RULES.normalize(term), term


def test_escalate_is_the_function_the_ai_method_decorator_registers() -> None:
    """A helper between ``@ai_method(...)`` and ``def escalate`` once registered the helper and left
    the tool undecorated, so every escalate call answered 404 not_found."""
    tree = ast.parse((APP / "api" / "ticket.py").read_text(encoding="utf-8"))
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}

    def decorated(node: ast.FunctionDef) -> bool:
        return any(
            isinstance(d, ast.Call) and getattr(d.func, "id", None) == "ai_method"
            for d in node.decorator_list
        )

    assert decorated(functions["escalate"])
    assert not decorated(functions["_own_warm_transfer"])
