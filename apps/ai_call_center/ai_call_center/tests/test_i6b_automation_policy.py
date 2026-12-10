"""I6b: core Automation engine policy for ACC (council D5), without a Frappe site.

Pure: :mod:`ai_call_center.automation_policy`. The Frappe-side application (the rows read, the disable and the audit
row) is covered by the Frappe-site test ``test_i6b_site_hardening``, which needs a bench.

Run without bench: ``python -I -m unittest ai_call_center.tests.test_i6b_automation_policy`` with
``apps/ai_call_center`` on ``sys.path``.
"""

from __future__ import annotations

import unittest

from ai_call_center.automation_policy import (
	ORIGIN_AUTO_REPEAT,
	ORIGIN_FLOW,
	REASON_ACC_DOCTYPE,
	REASON_AI_PRINCIPAL,
	auto_repeats_to_flag,
	flows_to_flag,
	refusal_reason,
)

GUARDED = frozenset({"AI Action Log", "AI Management Proposal", "HD Ticket"})
AI_USERS = frozenset({"ai-automation@valkhana.test"})


def _flow(name: str, **overrides: object) -> dict[str, object]:
	base: dict[str, object] = {
		"name": name,
		"document_type": "ToDo",
		"enabled": 1,
		"run_as": "Triggering User",
		"automation_user": None,
	}
	base.update(overrides)
	return base


class FlowsToDisableTests(unittest.TestCase):
	def test_enabled_flow_on_an_acc_protected_doctype_is_disabled(self) -> None:
		flows = [_flow("F-1", document_type="AI Action Log")]
		self.assertEqual(flows_to_flag(flows, GUARDED, AI_USERS), [("F-1", REASON_ACC_DOCTYPE)])

	def test_enabled_flow_on_an_acc_audited_doctype_is_disabled(self) -> None:
		flows = [_flow("F-2", document_type="HD Ticket")]
		self.assertEqual(flows_to_flag(flows, GUARDED, AI_USERS), [("F-2", REASON_ACC_DOCTYPE)])

	def test_enabled_flow_running_as_an_ai_user_is_disabled(self) -> None:
		flows = [
			_flow(
				"F-3",
				run_as="Automation User",
				automation_user="ai-automation@valkhana.test",
			)
		]
		self.assertEqual(flows_to_flag(flows, GUARDED, AI_USERS), [("F-3", REASON_AI_PRINCIPAL)])

	def test_disabled_flows_are_never_listed(self) -> None:
		flows = [
			_flow("F-4", enabled=0, document_type="AI Action Log"),
			_flow("F-5", enabled=0, run_as="Automation User", automation_user="ai-automation@valkhana.test"),
		]
		self.assertEqual(flows_to_flag(flows, GUARDED, AI_USERS), [])

	def test_enabled_flow_on_an_unrelated_doctype_as_a_human_is_left_alone(self) -> None:
		flows = [
			_flow("F-6", document_type="Note", run_as="Document Owner", automation_user="owner@example.test")
		]
		self.assertEqual(flows_to_flag(flows, GUARDED, AI_USERS), [])

	def test_automation_user_that_is_not_an_ai_principal_is_left_alone(self) -> None:
		flows = [_flow("F-7", run_as="Automation User", automation_user="ops@example.test")]
		self.assertEqual(flows_to_flag(flows, GUARDED, AI_USERS), [])

	def test_acc_doctype_rule_wins_over_the_run_as_rule(self) -> None:
		flows = [
			_flow(
				"F-8",
				document_type="HD Ticket",
				run_as="Automation User",
				automation_user="ai-automation@valkhana.test",
			)
		]
		self.assertEqual(flows_to_flag(flows, GUARDED, AI_USERS), [("F-8", REASON_ACC_DOCTYPE)])

	def test_a_flow_without_a_name_is_skipped(self) -> None:
		flows = [_flow("", document_type="AI Action Log")]
		self.assertEqual(flows_to_flag(flows, GUARDED, AI_USERS), [])

	def test_result_lists_each_refused_flow_once_in_input_order(self) -> None:
		flows = [
			_flow("F-10", document_type="AI Action Log"),
			_flow("F-9", document_type="Note"),
			_flow("F-11", document_type="HD Ticket"),
		]
		self.assertEqual(
			flows_to_flag(flows, GUARDED, AI_USERS),
			[("F-10", REASON_ACC_DOCTYPE), ("F-11", REASON_ACC_DOCTYPE)],
		)


def _repeat(name: str, **overrides: object) -> dict[str, object]:
	base: dict[str, object] = {
		"name": name,
		"reference_doctype": "ToDo",
		"disabled": 0,
		"owner": "owner@example.test",
	}
	base.update(overrides)
	return base


class AutoRepeatsToDisableTests(unittest.TestCase):
	def test_enabled_auto_repeat_copying_an_acc_doctype_is_disabled(self) -> None:
		repeats = [_repeat("R-1", reference_doctype="AI Action Log")]
		self.assertEqual(auto_repeats_to_flag(repeats, GUARDED, AI_USERS), [("R-1", REASON_ACC_DOCTYPE)])

	def test_enabled_auto_repeat_owned_by_an_ai_principal_is_disabled(self) -> None:
		repeats = [_repeat("R-2", owner="ai-automation@valkhana.test")]
		self.assertEqual(auto_repeats_to_flag(repeats, GUARDED, AI_USERS), [("R-2", REASON_AI_PRINCIPAL)])

	def test_disabled_auto_repeats_are_never_listed(self) -> None:
		repeats = [
			_repeat("R-3", disabled=1, reference_doctype="HD Ticket"),
			_repeat("R-4", disabled=1, owner="ai-automation@valkhana.test"),
		]
		self.assertEqual(auto_repeats_to_flag(repeats, GUARDED, AI_USERS), [])

	def test_auto_repeat_on_an_ordinary_doctype_by_a_human_is_left_alone(self) -> None:
		self.assertEqual(auto_repeats_to_flag([_repeat("R-5")], GUARDED, AI_USERS), [])

	def test_auto_repeat_without_a_name_is_skipped(self) -> None:
		rows = [_repeat("", reference_doctype="HD Ticket")]
		self.assertEqual(auto_repeats_to_flag(rows, GUARDED, AI_USERS), [])


class RefusalReasonTests(unittest.TestCase):
	def test_no_origin_is_never_refused(self) -> None:
		self.assertIsNone(refusal_reason(None, "HD Ticket", GUARDED, actor_is_ai=True))

	def test_flow_write_to_an_acc_doctype_is_refused(self) -> None:
		self.assertEqual(
			refusal_reason(ORIGIN_FLOW, "HD Ticket", GUARDED, actor_is_ai=False), REASON_ACC_DOCTYPE
		)

	def test_auto_repeat_write_to_an_acc_doctype_is_refused(self) -> None:
		self.assertEqual(
			refusal_reason(ORIGIN_AUTO_REPEAT, "AI Action Log", GUARDED, actor_is_ai=False),
			REASON_ACC_DOCTYPE,
		)

	def test_ai_actor_is_refused_on_any_doctype(self) -> None:
		for origin in (ORIGIN_FLOW, ORIGIN_AUTO_REPEAT):
			self.assertEqual(refusal_reason(origin, "ToDo", GUARDED, actor_is_ai=True), REASON_AI_PRINCIPAL)

	def test_acc_doctype_rule_wins_over_the_ai_rule(self) -> None:
		self.assertEqual(
			refusal_reason(ORIGIN_FLOW, "HD Ticket", GUARDED, actor_is_ai=True), REASON_ACC_DOCTYPE
		)

	def test_human_automation_write_on_an_ordinary_doctype_is_allowed(self) -> None:
		for origin in (ORIGIN_FLOW, ORIGIN_AUTO_REPEAT):
			self.assertIsNone(refusal_reason(origin, "ToDo", GUARDED, actor_is_ai=False))


if __name__ == "__main__":
	unittest.main()
