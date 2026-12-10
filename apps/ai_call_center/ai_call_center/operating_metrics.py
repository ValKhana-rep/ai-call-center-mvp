"""Measured AI operating metrics per customer session (I4; Insights "AI operating costs", "AI receptionist",
"call-center operations").

The voice agent reports what the LiveKit SDK measured for one call, once, in the optional ``usage`` object
of ``session.end_session``. This module owns the vocabulary and the bounds of that object, the stored field
names on ``AI Session`` (``usage_<key>``), and the cost estimate: measured quantities times the
admin-editable ``AI Usage Rates`` table, snapshotted onto the session when it ends.

* Nothing here carries content: no transcript, prompt, tool argument or result, caller text, credential or
  contact. The object is numbers, a fixed set of keys, and two short labels (provider, model name).
* Every value is bounded and checked server side; an unknown key, a wrong type, a boolean where a number is
  expected, a non-finite number or an out-of-range value refuses the whole request (the agent then ends the
  session without ``usage``, see ``receptionist.session_runtime``).
* A value the SDK did not measure is absent, never zero. The stored field stays empty.
* The module imports nothing from Frappe at import time, so the vocabulary and the arithmetic are testable
  without a site.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any

RATES_DOCTYPE = "AI Usage Rates"
RATE_ROW_DOCTYPE = "AI Usage Rate"
RATE_TABLE_FIELD = "rates"
HANDOFF_STATUSES = ("none", "requested", "queued", "transferred", "failed")
LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,79}")
LABEL_MAX = 80

MAX_COUNT = 1_000_000  # turns, errors
MAX_TOKENS = 100_000_000  # LLM tokens; TTS characters
MAX_SECONDS = 86_400.0  # one day: audio seconds per call
MAX_LATENCY = 3_600.0  # seconds per reply

# key -> (kind, low, high). Kinds: label, int, float, bool, choice.
SPECS: dict[str, tuple[str, Any, Any]] = {
	"provider": ("label", None, None),
	"model": ("label", None, None),
	"turns": ("int", 0, MAX_COUNT),
	"llm_input_tokens": ("int", 0, MAX_TOKENS),
	"llm_output_tokens": ("int", 0, MAX_TOKENS),
	"stt_audio_seconds": ("float", 0.0, MAX_SECONDS),
	"tts_audio_seconds": ("float", 0.0, MAX_SECONDS),
	"tts_characters": ("int", 0, MAX_TOKENS),
	"e2e_latency_mean_seconds": ("float", 0.0, MAX_LATENCY),
	"e2e_latency_max_seconds": ("float", 0.0, MAX_LATENCY),
	"error_count": ("int", 0, MAX_COUNT),
	"rate_limit_count": ("int", 0, MAX_COUNT),
	"auth_error_count": ("int", 0, MAX_COUNT),
	"handoff_status": ("choice", HANDOFF_STATUSES, None),
	"human_took_over": ("bool", None, None),
}

# Rate-table columns and the quantity each one prices (USD).
RATE_FIELDS = (
	"llm_input_usd_per_million_tokens",
	"llm_output_usd_per_million_tokens",
	"stt_usd_per_minute",
	"tts_usd_per_minute",
	"tts_usd_per_million_characters",
)


class UsageRejected(ValueError):
	"""A ``usage`` object outside the vocabulary or bounds. ``code`` names the key or the rule, never a value."""

	def __init__(self, code: str) -> None:
		super().__init__(code)
		self.code = code


def stored_field(key: str) -> str:
	"""The ``AI Session`` field that holds one measured key."""
	return f"usage_{key}"


def _label(key: str, value: Any) -> str:
	if not isinstance(value, str) or not LABEL_RE.fullmatch(value) or ".." in value:
		raise UsageRejected(f"{key}_label")
	return value


def _int(key: str, value: Any, low: int, high: int) -> int:
	if isinstance(value, bool) or not isinstance(value, int):
		raise UsageRejected(f"{key}_type")
	if not low <= value <= high:
		raise UsageRejected(f"{key}_range")
	return value


def _float(key: str, value: Any, low: float, high: float) -> float:
	if isinstance(value, bool) or not isinstance(value, int | float):
		raise UsageRejected(f"{key}_type")
	number = float(value)
	if not math.isfinite(number) or not low <= number <= high:
		raise UsageRejected(f"{key}_range")
	return number


def parse(raw: Any) -> dict[str, Any]:
	"""Validate a ``usage`` object and return the cleaned values (absent keys stay absent)."""
	if not isinstance(raw, Mapping):
		raise UsageRejected("usage_type")
	unknown = set(raw) - set(SPECS)
	if unknown:
		raise UsageRejected("usage_unknown_key")
	cleaned: dict[str, Any] = {}
	for key, raw_value in raw.items():
		if raw_value is None:
			continue
		kind, low, high = SPECS[key]
		if kind == "label":
			cleaned[key] = _label(key, raw_value)
		elif kind == "int":
			cleaned[key] = _int(key, raw_value, low, high)
		elif kind == "float":
			cleaned[key] = _float(key, raw_value, low, high)
		elif kind == "bool":
			if not isinstance(raw_value, bool):
				raise UsageRejected(f"{key}_type")
			cleaned[key] = raw_value
		else:  # choice
			if raw_value not in low:
				raise UsageRejected(f"{key}_choice")
			cleaned[key] = raw_value
	mean, peak = cleaned.get("e2e_latency_mean_seconds"), cleaned.get("e2e_latency_max_seconds")
	if mean is not None and peak is not None and mean > peak + 1e-6:
		raise UsageRejected("e2e_latency_order")
	return cleaned


def estimate_cost(measured: Mapping[str, Any], rate: Mapping[str, Any] | None) -> float | None:
	"""USD estimate for one call: each measured quantity times its rate. ``None`` when there is no rate row
	for the model or nothing that the rates price was measured. A blank rate prices nothing (it adds 0);
	the estimate covers only the quantities the rate row prices, and it is an estimate, not an invoice."""
	if not rate:
		return None
	per_token_in = rate.get("llm_input_usd_per_million_tokens")
	per_token_out = rate.get("llm_output_usd_per_million_tokens")
	per_min_stt = rate.get("stt_usd_per_minute")
	per_min_tts = rate.get("tts_usd_per_minute")
	per_char_tts = rate.get("tts_usd_per_million_characters")
	priced = (
		("llm_input_tokens", per_token_in, 1_000_000),
		("llm_output_tokens", per_token_out, 1_000_000),
		("stt_audio_seconds", per_min_stt, 60),
		("tts_audio_seconds", per_min_tts, 60),
		("tts_characters", per_char_tts, 1_000_000),
	)
	seen = False
	total = 0.0
	for key, unit_rate, unit in priced:
		quantity = measured.get(key)
		if quantity is None:
			continue
		seen = True
		if unit_rate:
			total += float(quantity) / unit * float(unit_rate)
	if not seen:
		return None
	return round(total, 6)


def rate_row(model: str | None) -> dict[str, Any] | None:
	"""The admin-entered rate row for one model name, or ``None``. Reads the Single's child table."""
	if not model:
		return None
	import frappe

	rows = frappe.get_all(
		RATE_ROW_DOCTYPE,
		filters={"parent": RATES_DOCTYPE, "parentfield": RATE_TABLE_FIELD, "model": model},
		fields=list(RATE_FIELDS),
		limit=1,
	)
	return dict(rows[0]) if rows else None


def apply(session: Any, measured: Mapping[str, Any] | None, *, now: Any) -> None:
	"""Copy the validated values onto an ``AI Session`` document (the caller saves it, inside the trusted
	write that ends the session) and snapshot the cost estimate from the rate table in force now."""
	if not measured:
		return
	for key, value in measured.items():
		session.set(stored_field(key), value)
	session.usage_recorded_at = now
	session.usage_estimated_cost = estimate_cost(measured, rate_row(measured.get("model")))
