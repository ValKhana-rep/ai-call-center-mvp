"""I4 proofs on the pinned site: measured AI operating metrics on ``session.end_session`` (operating_metrics).

Committing tests over Frappe's real WSGI application (see tests/support.py). The agent reports one optional
``usage`` object when a session ends; the server validates it, stores it on the AI Session in the same write
and snapshots a cost estimate from the AI Usage Rates table. Expected values are literals below, never
production rates. Everything committed is removed in cleanup (sessions, rate rows, audit rows).
"""

from __future__ import annotations

from datetime import date

import frappe
from frappe.utils import flt

from ai_call_center.tests.support import http
from ai_call_center.tests.test_sec02b_session import END_PATH, SessionTestCase, header

RATE_MODEL = "i4-test-model"
RATE_ROW = {
	"model": RATE_MODEL,
	"effective_from": date(2026, 1, 1),
	"llm_input_usd_per_million_tokens": 2.0,
	"llm_output_usd_per_million_tokens": 8.0,
	"stt_usd_per_minute": 0.5,
	"tts_usd_per_minute": 0.25,
	"tts_usd_per_million_characters": 10.0,
}
MEASURED = {
	"provider": "livekit-inference",
	"model": RATE_MODEL,
	"turns": 4,
	"llm_input_tokens": 1_000_000,
	"llm_output_tokens": 500_000,
	"stt_audio_seconds": 120.0,
	"tts_audio_seconds": 60.0,
	"tts_characters": 200_000,
	"e2e_latency_mean_seconds": 1.25,
	"e2e_latency_max_seconds": 2.5,
	"error_count": 2,
	"rate_limit_count": 1,
	"auth_error_count": 0,
	"handoff_status": "transferred",
	"human_took_over": True,
}
# 1M in * $2 + 0.5M out * $8 + 2 min STT * $0.5 + 1 min TTS * $0.25 + 0.2M chars * $10 per 1M
EXPECTED_COST = 2.0 + 4.0 + 1.0 + 0.25 + 2.0


class UsageTestCase(SessionTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.set_rates([RATE_ROW])
		self.addCleanup(self.set_rates, [])

	@staticmethod
	def set_rates(rows: list[dict]) -> None:
		frappe.set_user("Administrator")
		doc = frappe.get_single("AI Usage Rates")
		doc.set("rates", [])
		for row in rows:
			doc.append("rates", row)
		doc.save(ignore_permissions=True)
		frappe.db.commit()

	def end_with(self, usage: object | None) -> tuple[str, str, object]:
		session_id, token = self.started()
		body: dict = {"outcome": "resolved_by_ai"}
		if usage is not None:
			body["usage"] = usage
		response = http("POST", END_PATH, headers={**self.runtime.auth, **header(token)}, json_body=body)
		return session_id, token, response


class TestUsageStoredOnEnd(UsageTestCase):
	def test_measured_usage_is_stored_on_the_session_with_a_snapshot_cost(self) -> None:
		session_id, _token, response = self.end_with(MEASURED)
		self.assertEqual(response.status, 200, response.body)
		frappe.db.rollback()
		row = frappe.get_doc("AI Session", session_id)
		self.assertEqual(row.state, "ended")
		self.assertIsNotNone(row.usage_recorded_at)
		self.assertEqual(row.usage_provider, "livekit-inference")
		self.assertEqual(row.usage_model, RATE_MODEL)
		self.assertEqual(row.usage_turns, 4)
		self.assertEqual(row.usage_llm_input_tokens, 1_000_000)
		self.assertEqual(row.usage_llm_output_tokens, 500_000)
		self.assertEqual(flt(row.usage_stt_audio_seconds), 120.0)
		self.assertEqual(flt(row.usage_tts_audio_seconds), 60.0)
		self.assertEqual(row.usage_tts_characters, 200_000)
		self.assertEqual(flt(row.usage_e2e_latency_mean_seconds, 3), 1.25)
		self.assertEqual(flt(row.usage_e2e_latency_max_seconds, 3), 2.5)
		self.assertEqual(
			(row.usage_error_count, row.usage_rate_limit_count, row.usage_auth_error_count), (2, 1, 0)
		)
		self.assertEqual(row.usage_handoff_status, "transferred")
		self.assertEqual(row.usage_human_took_over, 1)
		self.assertAlmostEqual(flt(row.usage_estimated_cost, 6), EXPECTED_COST, places=6)
		self.assertEqual(row.usage_price_version, f"{RATE_MODEL}@2026-01-01")  # I4b: the version that priced it

	def test_absent_keys_stay_empty_never_zero(self) -> None:
		partial = {"provider": "gemini-live", "model": RATE_MODEL, "turns": 0, "error_count": 0}
		session_id, _token, response = self.end_with(partial)
		self.assertEqual(response.status, 200, response.body)
		frappe.db.rollback()
		row = frappe.db.get_value("AI Session", session_id, "*", as_dict=True)  # raw columns: get_doc reads NULL numbers as 0
		self.assertIsNone(row.usage_stt_audio_seconds)
		self.assertIsNone(row.usage_e2e_latency_mean_seconds)
		self.assertIsNone(row.usage_tts_characters)
		self.assertIsNone(row.usage_handoff_status)
		# No token count was measured, so the cost has nothing to price: no estimate, not zero.
		self.assertIsNone(row.usage_estimated_cost)

	def test_a_model_without_a_rate_row_has_no_estimate_but_keeps_the_quantities(self) -> None:
		session_id, _token, response = self.end_with({**MEASURED, "model": "i4-unpriced-model"})
		self.assertEqual(response.status, 200, response.body)
		frappe.db.rollback()
		row = frappe.db.get_value("AI Session", session_id, "*", as_dict=True)
		self.assertEqual(row.usage_llm_input_tokens, 1_000_000)
		self.assertIsNone(row.usage_estimated_cost)

	def test_end_without_usage_is_unchanged(self) -> None:
		session_id, _token, response = self.end_with(None)
		self.assertEqual(response.status, 200, response.body)
		frappe.db.rollback()
		row = frappe.db.get_value("AI Session", session_id, "*", as_dict=True)
		self.assertEqual(row.state, "ended")
		self.assertIsNone(row.usage_recorded_at)
		self.assertIsNone(row.usage_estimated_cost)


class TestUsageBoundary(UsageTestCase):
	def assert_refused_and_session_open(self, usage: object, code: str = "invalid_request") -> None:
		session_id, token = self.started()
		response = http(
			"POST",
			END_PATH,
			headers={**self.runtime.auth, **header(token)},
			json_body={"outcome": "resolved_by_ai", "usage": usage},
		)
		self.assertError(response, 400, code)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("AI Session", session_id, "state"), "anonymous")
		self.assertIsNone(frappe.db.get_value("AI Session", session_id, "usage_recorded_at"))

	def test_a_negative_or_oversized_quantity_refuses_the_whole_request(self) -> None:
		self.assert_refused_and_session_open({**MEASURED, "llm_input_tokens": -1})
		self.assert_refused_and_session_open({**MEASURED, "llm_input_tokens": 10**12})

	def test_an_unknown_key_refuses_the_request(self) -> None:
		self.assert_refused_and_session_open({**MEASURED, "transcript": "hello"})

	def test_a_boolean_or_string_where_a_number_belongs_is_refused(self) -> None:
		self.assert_refused_and_session_open({**MEASURED, "turns": True})
		self.assert_refused_and_session_open({**MEASURED, "stt_audio_seconds": "120"})

	def test_a_bad_handoff_status_or_label_is_refused(self) -> None:
		self.assert_refused_and_session_open({**MEASURED, "handoff_status": "granted"})
		self.assert_refused_and_session_open({**MEASURED, "model": "x" * 81})
		self.assert_refused_and_session_open({**MEASURED, "model": "bad model name"})

	def test_mean_latency_above_max_is_refused(self) -> None:
		self.assert_refused_and_session_open({**MEASURED, "e2e_latency_mean_seconds": 5.0})
