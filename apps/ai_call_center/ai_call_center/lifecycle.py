"""Call lifecycle events: the vocabulary, the field rules and the MIS arithmetic (S1-10 / W10).

Contract: ``docs/receptionist/contracts/events.md`` (``acc-receptionist/1``). The worker records each
Frappe-recorded event through ``calls.record_call_event`` (``api/calls.py``), which writes one
``AI Action Log`` row with ``action = "call.lifecycle"``. This module holds only pure rules and
arithmetic: no database access, no delivery, no personal data (events.md §4). Lifecycle rows never reach
``events.py`` or ``delivery.py`` (events.md §1), so they are never an ``AI Event Delivery`` candidate.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from ai_call_center.boundary import InvalidRequest

CONTRACT = "acc-receptionist/1"
LIFECYCLE_ACTION = "call.lifecycle"  # AI Action Log.action of every lifecycle row (events.md §3)
DETAILS_VERSION = 1
MAX_DATA_BYTES = 1024  # events.md §3: data serialized at most 1024 bytes
MAX_DETAILS_BYTES = 2048  # events.md P1: details at most 2 KB
FUTURE_SKEW_SECONDS = 300  # events.md §3: at most 300 s in the future

# Enumerations of events.md §2 (the Frappe-recorded table).
ADMISSION_KINDS = ("protocol", "rerun", "canary", "none")
ESCALATION_NUMBERS = (1, 2)
ATTEMPTS = (1, 2)
HOLD_KINDS = ("initial", "staff")
HOLD_HOWS = ("joined", "resume", "return_to_ai", "hang_up", "limit", "staff_left")
RECOVERY_REASONS = ("no_recipients", "unanswered", "staff_left", "hold_limit", "staff_return")
UNANSWERED_REASONS = ("no_recipients", "unanswered")
END_REASONS = (
	"guest_hangup",
	"staff_hangup",
	"max_duration",
	"guest_lost",
	"recovery_failed",
	"floor_unverifiable",
	"no_show",
	"ai_unavailable",
	"provider_error",
)
END_BY = ("guest", "staff", "system")
STAFF_LEFT_HOWS = ("left", "lost")

# Integer bounds: wait and durations in milliseconds up to 24 h (the call maximum), counts small.
MAX_MS = 86_400_000
MAX_COUNT = 10


@dataclass(frozen=True)
class Enum:
	options: tuple[Any, ...]


@dataclass(frozen=True)
class Whole:
	high: int


# event -> field -> rule. A recorded event carries exactly these fields (events.md §2, §3).
EVENT_FIELDS: dict[str, dict[str, Enum | Whole]] = {
	"call.requested": {"admission_kind": Enum(ADMISSION_KINDS), "max_call_s": Whole(86_400)},
	"call.connected": {},
	"escalation.requested": {"n": Enum(ESCALATION_NUMBERS), "live_recipients": Whole(MAX_COUNT)},
	"staff.invited": {"attempt": Enum(ATTEMPTS)},
	"staff.joined": {"n": Enum(ESCALATION_NUMBERS), "wait_ms": Whole(MAX_MS), "attempt": Enum(ATTEMPTS)},
	"hold.started": {"kind": Enum(HOLD_KINDS)},
	"hold.ended": {"kind": Enum(HOLD_KINDS), "how": Enum(HOLD_HOWS), "duration_ms": Whole(MAX_MS)},
	"ai.recovered": {"reason": Enum(RECOVERY_REASONS), "gap_ms": Whole(MAX_MS)},
	"returned_to_ai": {},
	"escalation.unanswered": {
		"n": Enum(ESCALATION_NUMBERS),
		"reason": Enum(UNANSWERED_REASONS),
		"waited_ms": Whole(MAX_MS),
	},
	"call.ended": {
		"reason": Enum(END_REASONS),
		"by": Enum(END_BY),
		"duration_ms": Whole(MAX_MS),
		"ai_ms": Whole(MAX_MS),
		"staff_ms": Whole(MAX_MS),
		"hold_ms": Whole(MAX_MS),
		"escalations": Whole(2),
		"recovered": Whole(MAX_COUNT),
		"model_sessions": Whole(MAX_COUNT),
	},
	"staff.left": {"how": Enum(STAFF_LEFT_HOWS)},
	"escalation.capped": {},
	"hold.warned": {},
	"recovery.failed": {"attempts": Whole(MAX_COUNT)},
}
RECORDED_EVENTS: tuple[str, ...] = tuple(EVENT_FIELDS)

# events.md §2 "Worker log only": structured worker log lines (harness events.jsonl), never Frappe rows.
# ``calls.record_call_event`` refuses every one of them as an unknown event (400 ``unknown_event``).
WORKER_LOG_ONLY_EVENTS: tuple[str, ...] = (
	"admission.started",
	"admission.released",
	"admission.refused",
	"admission.token_issued",
	"admission.rejoin_token_issued",
	"floor.granted",
	"floor.revoked_verified",
	"staff.reconnecting",
	"staff.reconnected",
	"guest.reconnecting",
	"guest.reconnected",
	"renotify.skipped",
	"recovery.retry",
	"recovery.refused_unverified",
	"capability.refused",
	"dispatch.duplicate_rejected",
	"dispatch.binding_mismatch",
	"context.binding_mismatch",
	"late_event.ignored",
	"event.ignored",
	"finalization.completed",
	"finalization.abandoned",
	"usage.aggregate",
)


def _check_value(event: str, name: str, rule: Enum | Whole, value: Any) -> None:
	if isinstance(rule, Enum):
		if value not in rule.options or isinstance(value, bool):
			raise InvalidRequest("event_data")
		return
	# A bool is an int in Python: refuse it explicitly. Only integers in [0, high] are accepted.
	if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= rule.high:
		raise InvalidRequest("event_data")


def check_data(event: str, data: Any) -> dict[str, Any]:
	"""Validate ``data`` for ``event``: exactly the listed fields, each an allowed enum or integer, at most
	1024 bytes serialized (events.md §3). Raises :class:`InvalidRequest` (400) otherwise."""
	if event not in EVENT_FIELDS:
		raise InvalidRequest("unknown_event")
	if not isinstance(data, dict):
		raise InvalidRequest("event_data")
	rules = EVENT_FIELDS[event]
	if set(data) != set(rules):
		raise InvalidRequest("event_data")
	for name, rule in rules.items():
		_check_value(event, name, rule, data[name])
	if len(serialize(data).encode("utf-8")) > MAX_DATA_BYTES:
		raise InvalidRequest("event_data")
	return data


def serialize(value: Any) -> str:
	return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def correlation_id(call_key: str, seq: int) -> str:
	"""The event's unique key (events.md §3): ``<call_key>:<seq>``."""
	return f"{call_key}:{seq}"


def details(*, event: str, call_key: str, seq: int, at: str, ticket: str | None, data: dict) -> dict:
	"""The ``AI Action Log.details`` payload of one lifecycle row (events.md §3)."""
	return {
		"v": DETAILS_VERSION,
		"event": event,
		"call_key": call_key,
		"seq": seq,
		"at": at,
		"ticket": ticket,
		"data": data,
	}


# --- MIS arithmetic (events.md §5) -------------------------------------------------------------


@dataclass(frozen=True)
class CallFacts:
	"""What one call's lifecycle rows say (pure summary of ``details`` values, no identities)."""

	escalated: bool
	joined: bool
	unanswered: bool
	recovered: bool
	abandoned: bool
	wait_ms: int | None
	holds: tuple[tuple[str, int], ...]  # (kind, duration_ms) of every hold.ended


def call_facts(events: Iterable[tuple[str, dict[str, Any]]]) -> CallFacts:
	"""Facts of one call from its ``(event, data)`` pairs in ``seq`` order."""
	names = [event for event, _data in events]
	by_name: dict[str, list[dict[str, Any]]] = {}
	for event, data in events:
		by_name.setdefault(event, []).append(data)
	escalated = "escalation.requested" in by_name
	joined = escalated and "staff.joined" in by_name
	ended = by_name.get("call.ended", [{}])[-1] if "call.ended" in by_name else {}
	abandoned = escalated and not joined and ended.get("by") == "guest"
	joined_first = by_name.get("staff.joined", [{}])[0] if joined else {}
	holds = tuple(
		(str(data.get("kind")), int(data.get("duration_ms", 0))) for data in by_name.get("hold.ended", [])
	)
	return CallFacts(
		escalated=escalated,
		joined=joined,
		unanswered=escalated and "escalation.unanswered" in names,
		recovered="ai.recovered" in names,
		abandoned=abandoned,
		wait_ms=int(joined_first["wait_ms"]) if joined else None,
		holds=holds,
	)
