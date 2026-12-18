"""KB-TKT deterministic routing baseline on the pinned site (docs/05 "Decision model evaluation", docs/12 §5).

The 100 labelled synthetic cases live in ``tests/data/kb_tkt2_routing_cases.json`` (labels fixed before
evaluation; 20 tuning + 80 scored cases). The same data and function are also checked by the repository
test ``tests/test_kb_tkt2_routing_baseline.py``. Gate: zero critical false negatives; the baseline metrics
are pinned, so any rule change that moves them is a visible, reviewed change.
"""

import json
from pathlib import Path

from frappe.tests.utils import FrappeTestCase

from ai_call_center import ticket_rules

CASES = Path(__file__).resolve().parent / "data" / "kb_tkt2_routing_cases.json"
# Pinned deterministic baseline (scored split): exact = team, priority and critical all equal the label.
BASELINE = {
	"scored": 80,
	"exact": 77,
	"team": 77,
	"priority": 79,
	"critical": 10,
	"critical_false_negatives": 0,
}


class TestRoutingBaseline(FrappeTestCase):
	def test_hundred_case_baseline(self) -> None:
		cases = json.loads(CASES.read_text(encoding="utf-8"))["cases"]
		self.assertEqual(len(cases), 100)
		for category in ticket_rules.CATEGORIES:
			self.assertEqual(sum(c["category"] == category for c in cases), 20, category)
		metrics = dict.fromkeys(BASELINE, 0)
		for case in cases:
			decision = ticket_rules.route(case["category"], case["text"])
			expected = case["expected"]
			# S1-9 (Council C1): every decision routes to Front Desk; the labels score the native team (baseline).
			self.assertEqual(decision.team, ticket_rules.FRONT_DESK, case["id"])
			self.assertEqual(decision.category, case["category"])
			got = (decision.native_team, decision.priority, decision.critical)
			want = (expected["team"], expected["priority"], expected["critical"])
			self.assertIn(decision.team, ticket_rules.TEAMS)
			self.assertIn(decision.priority, ticket_rules.PRIORITIES)
			if case["split"] == "tuning":
				self.assertEqual(got, want, case["id"])
				continue
			metrics["scored"] += 1
			metrics["exact"] += got == want
			metrics["team"] += got[0] == want[0]
			metrics["priority"] += got[1] == want[1]
			metrics["critical"] += want[2]
			metrics["critical_false_negatives"] += want[2] and not got[2]
		self.assertEqual(metrics, BASELINE)

	def test_rules_are_deterministic_and_reject_unknown_categories(self) -> None:
		text = "I was charged twice and it is still not resolved"
		self.assertEqual(
			ticket_rules.route("billing_complaint", text), ticket_rules.route("billing_complaint", text)
		)
		with self.assertRaises(ValueError):
			ticket_rules.route("not-a-category", text)
		self.assertEqual(ticket_rules.route("faq", "my tissue sample").team, "Front Desk")  # whole-word terms
