"""I4b proofs on the pinned site: the call result and TP Call Log status, the handoff milestones on the AI
Session, and the versioned price table (the version in force when the call started, and the idempotent seed).

Committing tests over Frappe's real WSGI application (see tests/support.py). Expected values are literals
below. Everything committed is removed in cleanup (rate rows; sessions and call logs are left as the other
session tests leave them). Not run on this machine: hosted CI runs this module in the frappe-tests shards.
"""

from __future__ import annotations

from datetime import date, datetime

import frappe

from ai_call_center import operating_metrics, sessions
from ai_call_center.tests.support import http
from ai_call_center.tests.test_call01_log_call import CALL_ID_PREFIX, CallTestCase
from ai_call_center.tests.test_i4_operating_metrics import RATE_MODEL, RATE_ROW, UsageTestCase
from ai_call_center.tests.test_sec02b_session import END_PATH


def _rate(effective: date, llm_input: float) -> dict:
	return {**RATE_ROW, "effective_from": effective, "llm_input_usd_per_million_tokens": llm_input}


class TestCallResult(CallTestCase):
	def result(self, session_id: str) -> dict:
		frappe.db.rollback()
		return frappe.db.get_value(
			"AI Session",
			session_id,
			["call_result", "handoff_joined_at", "handoff_completed_at"],
			as_dict=True,
		)

	def end_with(self, session: dict, outcome: str, usage: dict | None = None) -> None:
		body: dict = {"outcome": outcome}
		if usage is not None:
			body["usage"] = usage
		response = http("POST", END_PATH, headers={**self.runtime.auth, **session}, json_body=body)
		self.assertEqual(response.status, 200, response.body)

	def test_a_resolved_call_is_logged_completed_and_answered(self) -> None:
		session_id, session = self.session()
		self.logged(session, outcome="resolved_by_ai")
		self.assertEqual(self.call_row(f"{CALL_ID_PREFIX}{session_id}")["status"], "Completed")
		self.assertEqual(self.result(session_id)["call_result"], "answered_by_ai")

	def test_an_abandoned_call_without_a_reply_is_logged_canceled(self) -> None:
		session_id, session = self.session()
		self.logged(session, outcome="abandoned")
		self.assertEqual(self.call_row(f"{CALL_ID_PREFIX}{session_id}")["status"], "Canceled")
		self.assertEqual(self.result(session_id)["call_result"], "abandoned_before_answer")

	def test_the_end_refines_the_result_from_measured_errors(self) -> None:
		session_id, session = self.session()
		self.logged(session, outcome="abandoned")  # provisional: abandoned before answer
		self.end_with(session, "abandoned", usage={"turns": 0, "error_count": 2})
		self.assertEqual(self.result(session_id)["call_result"], "failed")
		self.assertEqual(self.call_row(f"{CALL_ID_PREFIX}{session_id}")["status"], "Failed")

	def test_an_escalated_call_nobody_joined_is_no_answer(self) -> None:
		session_id, session = self.session()
		self.logged(session, outcome="escalated")
		self.assertEqual(self.call_row(f"{CALL_ID_PREFIX}{session_id}")["status"], "No Answer")
		self.assertEqual(self.result(session_id)["call_result"], "escalated_not_joined")

	def test_a_joined_human_makes_the_escalated_call_answered_and_completed(self) -> None:
		session_id, session = self.session()
		sessions.stamp_once(session_id, "handoff_joined_at", datetime(2026, 12, 10, 9, 0, 0))
		frappe.db.commit()
		self.logged(session, outcome="escalated")
		self.assertEqual(self.call_row(f"{CALL_ID_PREFIX}{session_id}")["status"], "Completed")
		self.end_with(session, "escalated")
		row = self.result(session_id)
		self.assertEqual(row["call_result"], "answered_by_ai")
		self.assertIsNotNone(row["handoff_completed_at"])

	def test_the_first_handoff_milestone_time_is_kept(self) -> None:
		session_id, _session = self.session()
		first = datetime(2026, 12, 10, 9, 0, 0)
		sessions.stamp_once(session_id, "handoff_attempted_at", first)
		sessions.stamp_once(session_id, "handoff_attempted_at", datetime(2026, 12, 10, 10, 0, 0))
		frappe.db.commit()
		self.assertEqual(frappe.db.get_value("AI Session", session_id, "handoff_attempted_at"), first)


class TestPriceVersionAndSeed(UsageTestCase):
	def test_the_version_in_force_when_the_call_started_prices_the_call(self) -> None:
		self.set_rates(
			[
				_rate(date(2026, 1, 1), 2.0),
				_rate(date(2026, 6, 1), 4.0),
				_rate(date(2099, 1, 1), 100.0),  # a future version never applies to a call made now
			]
		)
		usage = {"provider": "livekit-inference", "model": RATE_MODEL, "turns": 1, "llm_input_tokens": 1_000_000}
		session_id, _token, response = self.end_with(usage)
		self.assertEqual(response.status, 200, response.body)
		frappe.db.rollback()
		row = frappe.get_doc("AI Session", session_id)
		self.assertEqual(row.usage_price_version, f"{RATE_MODEL}@2026-06-01")
		self.assertAlmostEqual(float(row.usage_estimated_cost), 4.0, places=6)

	def test_the_seed_adds_the_fixture_once_and_then_adds_nothing(self) -> None:
		self.set_rates([])
		expected = len(operating_metrics.load_price_fixture())
		self.assertEqual(operating_metrics.seed_price_table(), expected)
		frappe.db.commit()
		self.assertEqual(operating_metrics.seed_price_table(), 0)
		frappe.db.commit()
		self.assertEqual(len(frappe.get_single("AI Usage Rates").get("rates")), expected)
