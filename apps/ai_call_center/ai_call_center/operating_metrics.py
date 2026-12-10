"""Measured AI operating metrics per customer session (I4, I4b; Insights "AI operating costs", "AI receptionist",
"call-center operations").

The voice agent reports what the LiveKit SDK measured for one call, once, in the optional ``usage`` object
of ``session.end_session``. This module owns:

* the vocabulary and the bounds of that object, and the stored field names on ``AI Session`` (``usage_<key>``);
* the versioned AI price table (``AI Usage Rates``): one row per model and effective-from date, each row a
  price version, seeded idempotently from ``price_table/ai_usage_price_table.json``;
* the cost estimate: measured quantities times the price version in force when the call started;
* the call result (I4b): what the caller actually got (answered by AI, abandoned before answer, failed,
  escalated and not joined), and the TP Call Log status that mirrors it.

* Nothing here carries content: no transcript, prompt, tool argument or result, caller text, credential or
  contact. The object is numbers, a fixed set of keys, and two short labels (provider, model name).
* Every value is bounded and checked server side; an unknown key, a wrong type, a boolean where a number is
  expected, a non-finite number or an out-of-range value refuses the whole request (the agent then ends the
  session without ``usage``, see ``receptionist.session_runtime``).
* A value the SDK did not measure is absent, never zero. The stored field stays empty.
* The module imports nothing from Frappe at import time, so the vocabulary, the arithmetic and the
  classification are testable without a site. Frappe is imported lazily inside the functions that read or
  write records.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any

RATES_DOCTYPE = "AI Usage Rates"
RATE_ROW_DOCTYPE = "AI Usage Rate"
RATE_TABLE_FIELD = "rates"
SESSION_DOCTYPE = "AI Session"
CALL_LOG = "TP Call Log"  # native Telephony DocType (tp_call_log.json: id, status, duration)
CALL_ID_PREFIX = "AI-CALL-"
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

# Price-table columns and the quantity each one prices (USD).
RATE_FIELDS = (
	"llm_input_usd_per_million_tokens",
	"llm_output_usd_per_million_tokens",
	"stt_usd_per_minute",
	"tts_usd_per_minute",
	"tts_usd_per_million_characters",
)

# Price table bounds (a rate above these is refused as a typing error, not priced).
MAX_RATE_ROWS = 500
MAX_USD_PER_MILLION_TOKENS = 10_000.0
MAX_USD_PER_MINUTE = 100.0
MAX_USD_PER_MILLION_CHARACTERS = 10_000.0
PRICE_TABLE_FILE = Path(__file__).resolve().parent / "price_table" / "ai_usage_price_table.json"
PRICE_TABLE_VERSION = 1
_RATE_BOUNDS = {
	"llm_input_usd_per_million_tokens": MAX_USD_PER_MILLION_TOKENS,
	"llm_output_usd_per_million_tokens": MAX_USD_PER_MILLION_TOKENS,
	"stt_usd_per_minute": MAX_USD_PER_MINUTE,
	"tts_usd_per_minute": MAX_USD_PER_MINUTE,
	"tts_usd_per_million_characters": MAX_USD_PER_MILLION_CHARACTERS,
}

# Call result (I4b): what the caller got. The TP Call Log status mirrors it with a Telephony status
# (tp_call_log.json options: Initiated, Ringing, In Progress, Completed, Failed, Busy, No Answer, Queued, Canceled).
CALL_RESULTS = ("answered_by_ai", "abandoned_before_answer", "failed", "escalated_not_joined")
TELEPHONY_STATUS: dict[str, str] = {
	"answered_by_ai": "Completed",
	"abandoned_before_answer": "Canceled",
	"failed": "Failed",
	"escalated_not_joined": "No Answer",
}


class UsageRejected(ValueError):
	"""A ``usage`` object outside the vocabulary or bounds. ``code`` names the key or the rule, never a value."""

	def __init__(self, code: str) -> None:
		super().__init__(code)
		self.code = code


class PriceRejected(ValueError):
	"""A price table row outside the bounds or the shape. ``code`` names the rule, never a value."""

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


# --- call result (I4b) -----------------------------------------------------------------------------


def classify(
	outcome: str,
	*,
	handoff_joined: bool,
	turns: int | None = None,
	errors: int | None = None,
) -> str:
	"""The call result from what the server knows: the session outcome, whether a human joined, and, when the
	agent's usage is known, the measured turns and errors. ``None`` means not measured yet (the TP Call Log is
	written before the session ends, so ``log_call`` classifies without usage; ``end_session`` refines it).

	* escalated and a human joined -> answered_by_ai (the AI answered and transferred the caller);
	* escalated and nobody joined -> escalated_not_joined;
	* resolved_by_ai or unresolved -> answered_by_ai (the AI answered);
	* abandoned with no AI reply measured -> abandoned_before_answer, or failed when errors were measured;
	* abandoned after at least one AI reply -> answered_by_ai (the caller hung up mid-call);
	* unknown, or anything else -> failed (the call could not be concluded)."""
	if outcome == "escalated":
		return "answered_by_ai" if handoff_joined else "escalated_not_joined"
	if outcome in ("resolved_by_ai", "unresolved"):
		return "answered_by_ai"
	if outcome == "abandoned":
		if turns:
			return "answered_by_ai"
		return "failed" if errors else "abandoned_before_answer"
	return "failed"


def telephony_status(result: str) -> str:
	"""The TP Call Log status for a call result (a closed mapping; an unknown result is ``Failed``)."""
	return TELEPHONY_STATUS.get(result, TELEPHONY_STATUS["failed"])


# --- price table (I4b) ------------------------------------------------------------------------------


def price_version(model: str, effective_from: date) -> str:
	"""The price version id of one row: the model and its effective-from date (deterministic, so re-seeding
	and the stored session snapshot name the same version)."""
	return f"{model}@{effective_from.isoformat()}"


def _as_day(value: Any) -> date:
	if isinstance(value, datetime):
		return value.date()
	if isinstance(value, date):
		return value
	if isinstance(value, str) and len(value) >= 10:
		return date.fromisoformat(value[:10])
	raise PriceRejected("effective_from_type")


def _rate(key: str, value: Any) -> float | None:
	if value is None:
		return None  # a blank rate prices nothing
	if isinstance(value, bool) or not isinstance(value, int | float):
		raise PriceRejected(f"{key}_type")
	number = float(value)
	if not math.isfinite(number) or not 0.0 <= number <= _RATE_BOUNDS[key]:
		raise PriceRejected(f"{key}_range")
	return number


def validate_rate_rows(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
	"""Validate price table rows and return them normalized, in the same order, each with its
	``price_version``. Bounded: at most ``MAX_RATE_ROWS`` rows; every rate finite, non-negative and within its
	bound; one row per (model, effective-from date). A blank rate is allowed (it prices nothing)."""
	normalized: list[dict[str, Any]] = []
	seen: set[tuple[str, date]] = set()
	for row in rows:
		if len(normalized) >= MAX_RATE_ROWS:
			raise PriceRejected("rows_over_bound")
		model = row.get("model")
		if not isinstance(model, str) or not LABEL_RE.fullmatch(model) or ".." in model:
			raise PriceRejected("model_label")
		try:
			day = _as_day(row.get("effective_from"))
		except (TypeError, ValueError):
			raise PriceRejected("effective_from_type") from None
		key = (model, day)
		if key in seen:
			raise PriceRejected("duplicate_version")
		seen.add(key)
		item: dict[str, Any] = {"model": model, "effective_from": day, "price_version": price_version(model, day)}
		for field in RATE_FIELDS:
			item[field] = _rate(field, row.get(field))
		normalized.append(item)
	return normalized


def select_rate(rows: Iterable[Mapping[str, Any]], model: str | None, at: Any) -> dict[str, Any] | None:
	"""The price version in force on ``at`` (the latest effective-from on or before that day) for one model,
	or ``None``. ``at`` is a date or a datetime (its day, in the clock it was written in)."""
	if not model:
		return None
	moment = _as_day(at)
	candidates = [
		dict(row)
		for row in rows
		if row.get("model") == model and _as_day(row.get("effective_from")) <= moment
	]
	if not candidates:
		return None
	return max(candidates, key=lambda row: _as_day(row.get("effective_from")))


def estimate_cost(measured: Mapping[str, Any], rate: Mapping[str, Any] | None) -> float | None:
	"""USD estimate for one call: each measured quantity times its rate. ``None`` when there is no price
	version for the model, or when no measured quantity has a rate (a blank rate prices nothing, so an
	unpriced call has no estimate rather than a zero one). It is an estimate, not an invoice."""
	if not rate:
		return None
	priced = (
		("llm_input_tokens", rate.get("llm_input_usd_per_million_tokens"), 1_000_000),
		("llm_output_tokens", rate.get("llm_output_usd_per_million_tokens"), 1_000_000),
		("stt_audio_seconds", rate.get("stt_usd_per_minute"), 60),
		("tts_audio_seconds", rate.get("tts_usd_per_minute"), 60),
		("tts_characters", rate.get("tts_usd_per_million_characters"), 1_000_000),
	)
	seen = False
	total = 0.0
	for key, unit_rate, unit in priced:
		quantity = measured.get(key)
		if quantity is None or unit_rate is None:
			continue
		seen = True
		total += float(quantity) / unit * float(unit_rate)
	if not seen:
		return None
	return round(total, 6)


def load_price_fixture(path: Path = PRICE_TABLE_FILE) -> list[dict[str, Any]]:
	"""The committed price table fixture: versioned, rows for the models the agent can run. The rates are
	blank in the repository (no vendor price is committed); the owner enters them on the site."""
	data = json.loads(path.read_text(encoding="utf-8"))
	if not isinstance(data, dict) or data.get("version") != PRICE_TABLE_VERSION:
		raise PriceRejected("fixture_version")
	rows = data.get("rows")
	if not isinstance(rows, list):
		raise PriceRejected("fixture_rows")
	return validate_rate_rows(rows)


def plan_seed(existing: Iterable[tuple[str, date]], rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
	"""The fixture rows not yet in the table. A row already present (same model and effective-from date) is
	never replaced, so an owner's edits survive re-seeding; running the plan again adds nothing."""
	present = set(existing)
	return [row for row in rows if (row["model"], row["effective_from"]) not in present]


def seed_price_table(path: Path = PRICE_TABLE_FILE) -> int:
	"""Insert the fixture's missing price versions into the ``AI Usage Rates`` Single. Idempotent; returns the
	number of rows added. Runs on install and migrate (``seeding.seed``)."""
	import frappe

	rates = frappe.get_single(RATES_DOCTYPE)
	existing = [(row.model, _as_day(row.effective_from)) for row in rates.get(RATE_TABLE_FIELD) or []]
	missing = plan_seed(existing, load_price_fixture(path))
	if not missing:
		return 0
	for row in missing:
		rates.append(RATE_TABLE_FIELD, {key: value for key, value in row.items() if key != "price_version"})
	rates.save(ignore_permissions=True)
	return len(missing)


def rate_row(model: str | None, at: Any) -> dict[str, Any] | None:
	"""The price version in force for one model on ``at``, read from the Single's child table, or ``None``."""
	if not model:
		return None
	import frappe

	rows = frappe.get_all(
		RATE_ROW_DOCTYPE,
		filters={"parent": RATES_DOCTYPE, "parentfield": RATE_TABLE_FIELD, "model": model},
		fields=["model", "effective_from", "price_version", *RATE_FIELDS],
		limit=MAX_RATE_ROWS,
	)
	return select_rate(rows, model, at)


def apply(session: Any, measured: Mapping[str, Any] | None, *, now: Any, priced_at: Any) -> None:
	"""Copy the validated values onto an ``AI Session`` document (the caller saves it, inside the trusted
	write that ends the session) and snapshot the cost estimate and its price version. ``priced_at`` is the
	call's start: the price version in force then applies to the whole call."""
	if not measured:
		return
	for key, value in measured.items():
		session.set(stored_field(key), value)
	session.usage_recorded_at = now
	rate = rate_row(measured.get("model"), priced_at)
	estimate = estimate_cost(measured, rate)
	session.usage_estimated_cost = estimate
	session.usage_price_version = rate["price_version"] if (rate and estimate is not None) else None


def sync_call_status(session_name: str, result: str) -> None:
	"""Mirror a call result onto its TP Call Log (``AI-CALL-<session>``) when that log exists and differs."""
	import frappe

	call_id = f"{CALL_ID_PREFIX}{session_name}"
	status = telephony_status(result)
	if frappe.db.exists(CALL_LOG, call_id) and frappe.db.get_value(CALL_LOG, call_id, "status") != status:
		frappe.db.set_value(CALL_LOG, call_id, "status", status, update_modified=False)
