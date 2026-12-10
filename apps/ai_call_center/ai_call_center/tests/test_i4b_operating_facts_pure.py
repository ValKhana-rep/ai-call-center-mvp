"""I4b pure checks: call results, the TP Call Log status mapping, the versioned price table and its seed plan.

No Frappe site needed: ``operating_metrics`` imports nothing from Frappe at import time. Run with
``uvx --python 3.12 --with pytest python -I -m pytest -p no:cacheprovider -q apps/ai_call_center/ai_call_center/tests/test_i4b_operating_facts_pure.py``
(the site-bound proofs are in ``test_i4b_operating_facts.py``).
"""

from __future__ import annotations

import json
import math
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from ai_call_center import operating_metrics as metrics

TELEPHONY_OPTIONS = ("Initiated", "Ringing", "In Progress", "Completed", "Failed", "Busy", "No Answer", "Queued", "Canceled")


def _row(model: str = "model-a", effective_from: date = date(2026, 1, 1), **rates: float | None) -> dict:
	fields = {field: None for field in metrics.RATE_FIELDS}
	fields.update(rates)
	return {"model": model, "effective_from": effective_from, **fields}


class TestClassify(unittest.TestCase):
	def test_escalated_with_a_joined_human_is_answered_by_ai(self) -> None:
		self.assertEqual(metrics.classify("escalated", handoff_joined=True), "answered_by_ai")

	def test_escalated_without_a_joined_human_is_escalated_not_joined(self) -> None:
		self.assertEqual(metrics.classify("escalated", handoff_joined=False), "escalated_not_joined")

	def test_resolved_and_unresolved_calls_were_answered_by_ai(self) -> None:
		for outcome in ("resolved_by_ai", "unresolved"):
			with self.subTest(outcome=outcome):
				self.assertEqual(metrics.classify(outcome, handoff_joined=False), "answered_by_ai")

	def test_abandoned_before_any_reply_is_abandoned_before_answer(self) -> None:
		self.assertEqual(metrics.classify("abandoned", handoff_joined=False), "abandoned_before_answer")
		self.assertEqual(metrics.classify("abandoned", handoff_joined=False, turns=0, errors=0), "abandoned_before_answer")

	def test_abandoned_after_an_ai_reply_is_answered_by_ai(self) -> None:
		self.assertEqual(metrics.classify("abandoned", handoff_joined=False, turns=2, errors=0), "answered_by_ai")

	def test_abandoned_with_errors_and_no_reply_is_failed(self) -> None:
		self.assertEqual(metrics.classify("abandoned", handoff_joined=False, turns=0, errors=3), "failed")

	def test_unknown_or_unrecognised_outcome_is_failed(self) -> None:
		self.assertEqual(metrics.classify("unknown", handoff_joined=False), "failed")
		self.assertEqual(metrics.classify("not-an-outcome", handoff_joined=True), "failed")


class TestTelephonyStatus(unittest.TestCase):
	def test_every_result_maps_to_a_telephony_option_and_only_real_options_are_used(self) -> None:
		self.assertEqual(set(metrics.TELEPHONY_STATUS), set(metrics.CALL_RESULTS))
		for result in metrics.CALL_RESULTS:
			with self.subTest(result=result):
				self.assertIn(metrics.telephony_status(result), TELEPHONY_OPTIONS)

	def test_the_mapping_is_the_one_documented(self) -> None:
		self.assertEqual(metrics.telephony_status("answered_by_ai"), "Completed")
		self.assertEqual(metrics.telephony_status("abandoned_before_answer"), "Canceled")
		self.assertEqual(metrics.telephony_status("failed"), "Failed")
		self.assertEqual(metrics.telephony_status("escalated_not_joined"), "No Answer")

	def test_an_unknown_result_is_failed_never_completed(self) -> None:
		self.assertEqual(metrics.telephony_status("whatever"), "Failed")


class TestPriceVersions(unittest.TestCase):
	def test_a_price_version_is_the_model_and_its_effective_day(self) -> None:
		self.assertEqual(metrics.price_version("model-a", date(2026, 6, 1)), "model-a@2026-06-01")

	def test_the_version_in_force_is_the_latest_effective_on_or_before_the_day(self) -> None:
		rows = [_row(effective_from=date(2026, 1, 1), llm_input_usd_per_million_tokens=1.0),
			_row(effective_from=date(2026, 6, 1), llm_input_usd_per_million_tokens=2.0)]
		self.assertIsNone(metrics.select_rate(rows, "model-a", date(2025, 12, 31)))
		self.assertEqual(metrics.select_rate(rows, "model-a", date(2026, 5, 31))["effective_from"], date(2026, 1, 1))
		chosen = metrics.select_rate(rows, "model-a", datetime(2026, 6, 1, 0, 30))
		self.assertEqual(chosen["effective_from"], date(2026, 6, 1))
		self.assertEqual(chosen["llm_input_usd_per_million_tokens"], 2.0)

	def test_another_model_or_no_model_has_no_version(self) -> None:
		rows = [_row(model="model-a")]
		self.assertIsNone(metrics.select_rate(rows, "model-b", date(2026, 2, 1)))
		self.assertIsNone(metrics.select_rate(rows, None, date(2026, 2, 1)))

	def test_a_duplicate_model_and_day_is_refused(self) -> None:
		with self.assertRaises(metrics.PriceRejected) as ctx:
			metrics.validate_rate_rows([_row(), _row()])
		self.assertEqual(ctx.exception.code, "duplicate_version")

	def test_rates_must_be_finite_non_negative_and_within_their_bound(self) -> None:
		bad_values = (-0.01, math.nan, math.inf, metrics.MAX_USD_PER_MILLION_TOKENS + 1, True, "2")
		for value in bad_values:
			with self.subTest(value=value), self.assertRaises(metrics.PriceRejected):
				metrics.validate_rate_rows([_row(llm_input_usd_per_million_tokens=value)])

	def test_the_model_label_and_the_row_count_are_bounded(self) -> None:
		for model in ("", "has space", "a/../b", "x" * 81):
			with self.subTest(model=model), self.assertRaises(metrics.PriceRejected):
				metrics.validate_rate_rows([_row(model=model)])
		too_many = [_row(model=f"m{i}") for i in range(metrics.MAX_RATE_ROWS + 1)]
		with self.assertRaises(metrics.PriceRejected) as ctx:
			metrics.validate_rate_rows(too_many)
		self.assertEqual(ctx.exception.code, "rows_over_bound")

	def test_blank_rates_are_allowed_and_each_row_is_stamped_with_its_version(self) -> None:
		rows = metrics.validate_rate_rows([_row(effective_from=datetime(2026, 3, 2, 9, 0))])
		self.assertEqual(rows[0]["effective_from"], date(2026, 3, 2))
		self.assertEqual(rows[0]["price_version"], "model-a@2026-03-02")
		self.assertIsNone(rows[0]["stt_usd_per_minute"])

	def test_an_estimate_uses_only_the_selected_version(self) -> None:
		old = _row(effective_from=date(2026, 1, 1), llm_input_usd_per_million_tokens=1.0)
		new = _row(effective_from=date(2026, 6, 1), llm_input_usd_per_million_tokens=3.0)
		measured = {"llm_input_tokens": 1_000_000}
		self.assertEqual(metrics.estimate_cost(measured, metrics.select_rate([old, new], "model-a", date(2026, 5, 1))), 1.0)
		self.assertEqual(metrics.estimate_cost(measured, metrics.select_rate([old, new], "model-a", date(2026, 7, 1))), 3.0)

	def test_no_priced_quantity_means_no_estimate_rather_than_zero(self) -> None:
		rate = _row(llm_input_usd_per_million_tokens=2.0)
		self.assertIsNone(metrics.estimate_cost({"stt_audio_seconds": 600.0}, rate))


class TestSeedPlan(unittest.TestCase):
	def test_the_committed_fixture_is_versioned_and_blank(self) -> None:
		rows = metrics.load_price_fixture()
		self.assertTrue(rows)
		versions = [row["price_version"] for row in rows]
		self.assertEqual(len(versions), len(set(versions)))
		for row in rows:
			for field in metrics.RATE_FIELDS:
				self.assertIsNone(row[field], f"{row['model']} must ship without a vendor price")

	def test_the_seed_adds_only_missing_versions_and_is_idempotent(self) -> None:
		rows = metrics.validate_rate_rows([_row(model="a"), _row(model="b")])
		first = metrics.plan_seed([], rows)
		self.assertEqual(len(first), 2)
		present = [(row["model"], row["effective_from"]) for row in first]
		self.assertEqual(metrics.plan_seed(present, rows), [])

	def test_a_version_already_present_is_never_replaced_by_the_seed(self) -> None:
		seeded = metrics.validate_rate_rows([_row(model="a", llm_input_usd_per_million_tokens=None)])
		owned = [("a", date(2026, 1, 1))]
		self.assertEqual(metrics.plan_seed(owned, seeded), [])

	def test_a_fixture_with_the_wrong_version_is_refused(self) -> None:
		with tempfile.TemporaryDirectory() as folder:
			path = Path(folder) / "table.json"
			path.write_text(json.dumps({"version": 2, "rows": []}), encoding="utf-8")
			with self.assertRaises(metrics.PriceRejected) as ctx:
				metrics.load_price_fixture(path)
		self.assertEqual(ctx.exception.code, "fixture_version")


if __name__ == "__main__":
	unittest.main()
