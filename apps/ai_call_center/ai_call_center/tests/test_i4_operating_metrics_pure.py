"""I4 pure checks: the usage vocabulary, its bounds and the cost arithmetic (no Frappe site needed).

``operating_metrics`` imports nothing from Frappe at import time, so these run under plain pytest:
``uvx --python 3.12 pytest -p no:cacheprovider apps/ai_call_center/ai_call_center/tests/test_i4_operating_metrics_pure.py``
(the site-bound proofs are in ``test_i4_operating_metrics.py``).
"""

from __future__ import annotations

import math
import unittest

from ai_call_center import operating_metrics as metrics

FULL = {
	"provider": "livekit-inference",
	"model": "gemini-live-2.5",
	"turns": 3,
	"llm_input_tokens": 1000,
	"llm_output_tokens": 250,
	"stt_audio_seconds": 30.0,
	"tts_audio_seconds": 12.5,
	"tts_characters": 900,
	"e2e_latency_mean_seconds": 0.8,
	"e2e_latency_max_seconds": 1.4,
	"error_count": 1,
	"rate_limit_count": 1,
	"auth_error_count": 0,
	"handoff_status": "requested",
	"human_took_over": False,
}


class TestParse(unittest.TestCase):
	def test_a_full_object_is_accepted_and_returned_clean(self) -> None:
		self.assertEqual(metrics.parse(FULL), FULL)

	def test_none_values_are_treated_as_not_measured(self) -> None:
		self.assertEqual(metrics.parse({"turns": 2, "stt_audio_seconds": None}), {"turns": 2})

	def test_an_empty_object_is_accepted(self) -> None:
		self.assertEqual(metrics.parse({}), {})

	def test_non_mapping_is_refused(self) -> None:
		for raw in ([], "usage", 3):
			with self.assertRaises(metrics.UsageRejected) as ctx:
				metrics.parse(raw)
			self.assertEqual(ctx.exception.code, "usage_type")

	def test_unknown_keys_are_refused_without_echoing_them(self) -> None:
		with self.assertRaises(metrics.UsageRejected) as ctx:
			metrics.parse({"transcript": "hello"})
		self.assertEqual(ctx.exception.code, "usage_unknown_key")
		self.assertNotIn("hello", str(ctx.exception))

	def test_booleans_are_not_numbers(self) -> None:
		for key in ("turns", "llm_input_tokens", "stt_audio_seconds", "error_count"):
			with self.assertRaises(metrics.UsageRejected) as ctx:
				metrics.parse({key: True})
			self.assertEqual(ctx.exception.code, f"{key}_type")

	def test_strings_are_not_numbers(self) -> None:
		with self.assertRaises(metrics.UsageRejected):
			metrics.parse({"stt_audio_seconds": "30"})

	def test_bounds_are_inclusive_and_enforced(self) -> None:
		self.assertEqual(metrics.parse({"turns": metrics.MAX_COUNT})["turns"], metrics.MAX_COUNT)
		for key, value in (
			("turns", -1),
			("turns", metrics.MAX_COUNT + 1),
			("llm_input_tokens", metrics.MAX_TOKENS + 1),
			("stt_audio_seconds", metrics.MAX_SECONDS + 0.5),
			("e2e_latency_max_seconds", -0.1),
		):
			with self.subTest(key=key, value=value), self.assertRaises(metrics.UsageRejected):
				metrics.parse({key: value})

	def test_non_finite_floats_are_refused(self) -> None:
		for value in (math.nan, math.inf, -math.inf):
			with self.subTest(value=value), self.assertRaises(metrics.UsageRejected):
				metrics.parse({"tts_audio_seconds": value})

	def test_labels_are_short_safe_tokens(self) -> None:
		for value in ("", "x" * 81, "has space", "<script>", "a/../b", 7):
			with self.subTest(value=value), self.assertRaises(metrics.UsageRejected):
				metrics.parse({"model": value})
		self.assertEqual(metrics.parse({"model": "gpt-4o-mini:2026-11"})["model"], "gpt-4o-mini:2026-11")

	def test_handoff_status_is_a_closed_choice(self) -> None:
		for status in metrics.HANDOFF_STATUSES:
			self.assertEqual(metrics.parse({"handoff_status": status})["handoff_status"], status)
		with self.assertRaises(metrics.UsageRejected):
			metrics.parse({"handoff_status": "granted"})

	def test_latency_mean_may_not_exceed_max(self) -> None:
		with self.assertRaises(metrics.UsageRejected) as ctx:
			metrics.parse({"e2e_latency_mean_seconds": 2.0, "e2e_latency_max_seconds": 1.0})
		self.assertEqual(ctx.exception.code, "e2e_latency_order")
		metrics.parse({"e2e_latency_mean_seconds": 1.0, "e2e_latency_max_seconds": 1.0})

	def test_stored_field_names(self) -> None:
		self.assertEqual(metrics.stored_field("llm_input_tokens"), "usage_llm_input_tokens")
		self.assertEqual(metrics.stored_field("human_took_over"), "usage_human_took_over")


RATE = {
	"llm_input_usd_per_million_tokens": 2.0,
	"llm_output_usd_per_million_tokens": 8.0,
	"stt_usd_per_minute": 0.5,
	"tts_usd_per_minute": 0.25,
	"tts_usd_per_million_characters": 10.0,
}


class TestEstimateCost(unittest.TestCase):
	def test_each_quantity_is_priced_by_its_unit(self) -> None:
		measured = {
			"llm_input_tokens": 1_000_000,  # 1M * $2
			"llm_output_tokens": 500_000,  # 0.5M * $8
			"stt_audio_seconds": 120.0,  # 2 min * $0.5
			"tts_audio_seconds": 60.0,  # 1 min * $0.25
			"tts_characters": 200_000,  # 0.2M * $10
		}
		self.assertEqual(metrics.estimate_cost(measured, RATE), 9.25)

	def test_no_rate_row_means_no_estimate(self) -> None:
		self.assertIsNone(metrics.estimate_cost({"llm_input_tokens": 10}, None))
		self.assertIsNone(metrics.estimate_cost({"llm_input_tokens": 10}, {}))

	def test_nothing_priced_was_measured_means_no_estimate(self) -> None:
		self.assertIsNone(metrics.estimate_cost({"turns": 3, "error_count": 0}, RATE))

	def test_a_blank_rate_prices_nothing_and_the_rest_still_counts(self) -> None:
		rate = {**RATE, "stt_usd_per_minute": None}
		measured = {"stt_audio_seconds": 600.0, "llm_input_tokens": 500_000}
		self.assertEqual(metrics.estimate_cost(measured, rate), 1.0)

	def test_an_unmeasured_quantity_adds_nothing(self) -> None:
		self.assertEqual(metrics.estimate_cost({"llm_output_tokens": 1_000_000}, RATE), 8.0)

	def test_zero_measured_is_priced_as_zero_not_missing(self) -> None:
		self.assertEqual(metrics.estimate_cost({"llm_input_tokens": 0}, RATE), 0.0)


if __name__ == "__main__":
	unittest.main()
