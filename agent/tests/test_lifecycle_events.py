"""The lifecycle events the worker records (S1-4b, section 6): every recorded name maps to the
server's own shape (an independent copy of the S1-10 table), call.requested is seq 1, the keep-
alive replays it byte-equal, and nothing is sent for a session that never started."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from receptionist.call_binding import CallBinding
from receptionist.call_events import CallEventRecorder
from receptionist.call_state import Event, Transition
from receptionist.call_wiring import RECORDED_EVENTS, LifecycleEvents

# An independent copy of the server's EVENT_FIELDS (apps/ai_call_center lifecycle.py, S1-10):
# ("enum", options) or ("whole", high). Changing one side without the other fails this test.
ESCALATION_NUMBERS = (1, 2)
SERVER_FIELDS: dict[str, dict[str, tuple[str, Any]]] = {
    "call.requested": {
        "admission_kind": ("enum", ("protocol", "rerun", "canary", "none")),
        "max_call_s": ("whole", 86_400),
    },
    "call.connected": {},
    "escalation.requested": {
        "n": ("enum", ESCALATION_NUMBERS),
        "live_recipients": ("whole", 10),
    },
    "staff.invited": {"attempt": ("enum", (1, 2))},
    "staff.joined": {
        "n": ("enum", ESCALATION_NUMBERS),
        "wait_ms": ("whole", 86_400_000),
        "attempt": ("enum", (1, 2)),
    },
    "hold.started": {"kind": ("enum", ("initial", "staff"))},
    "hold.ended": {
        "kind": ("enum", ("initial", "staff")),
        "how": ("enum", ("joined", "resume", "return_to_ai", "hang_up", "limit", "staff_left")),
        "duration_ms": ("whole", 86_400_000),
    },
    "ai.recovered": {
        "reason": (
            "enum",
            ("no_recipients", "unanswered", "staff_left", "hold_limit", "staff_return"),
        ),
        "gap_ms": ("whole", 86_400_000),
    },
    "returned_to_ai": {},
    "escalation.unanswered": {
        "n": ("enum", ESCALATION_NUMBERS),
        "reason": ("enum", ("no_recipients", "unanswered")),
        "waited_ms": ("whole", 86_400_000),
    },
    "call.ended": {
        "reason": (
            "enum",
            (
                "guest_hangup",
                "staff_hangup",
                "max_duration",
                "guest_lost",
                "recovery_failed",
                "floor_unverifiable",
                "no_show",
                "ai_unavailable",
                "provider_error",
            ),
        ),
        "by": ("enum", ("guest", "staff", "system")),
        "duration_ms": ("whole", 86_400_000),
        "ai_ms": ("whole", 86_400_000),
        "staff_ms": ("whole", 86_400_000),
        "hold_ms": ("whole", 86_400_000),
        "escalations": ("whole", 2),
        "recovered": ("whole", 10),
        "model_sessions": ("whole", 10),
    },
    "staff.left": {"how": ("enum", ("left", "lost"))},
    "escalation.capped": {},
    "hold.warned": {},
    "recovery.failed": {"attempts": ("whole", 10)},
}


def _check(name: str, data: dict[str, Any]) -> None:
    rules = SERVER_FIELDS[name]
    assert set(data) == set(rules), (name, sorted(data))
    for field, (kind, rule) in rules.items():
        value = data[field]
        assert not isinstance(value, bool), (name, field)
        if kind == "enum":
            assert value in rule, (name, field, value)
        else:
            assert isinstance(value, int) and 0 <= value <= rule, (name, field, value)


class _Sent:
    def __init__(self) -> None:
        self.params: list[dict[str, Any]] = []

    async def __call__(self, params: Any) -> Any:
        self.params.append(dict(params))
        return SimpleNamespace(succeeded=True, code=None, status="ok", retryable=False)


def _binding() -> CallBinding:
    return CallBinding(
        reservation_id="res-1",
        call_key="acc-call-" + "0" * 26,
        guest_identity="guest-1",
        limit_s=600.0,
        minted_at=datetime(2026, 12, 18, 10, 0, tzinfo=UTC),
        admission_kind="none",
    )


def _lifecycle(sent: _Sent, *, machine: Any = None) -> LifecycleEvents:
    recorder = CallEventRecorder(sent, clock=lambda: datetime(2026, 12, 18, 10, 0, tzinfo=UTC))
    ctx = SimpleNamespace(
        escalations=1,
        invite_attempt=1,
        recovery_reason="unanswered",
        recovery_attempt=1,
        end_reason="guest_hangup",
        end_by="guest",
        connected_at=0,
        state="ai_active",
        floor="ai",
        hold=None,
    )

    def fallback() -> Any:
        return SimpleNamespace(ctx=ctx)

    return LifecycleEvents(
        recorder=recorder,
        send=sent,
        binding=_binding(),
        machine=machine or fallback,
        model_sessions=lambda: 1,
        audit=lambda name: None,
    )


TABLE_PATH = Path(__file__).resolve().parents[1] / "src" / "receptionist" / "call_state.json"
# Every transition row whose audit holds a recorded name (the 15 names of events.md section 2).
TABLE_ROWS: list[tuple[str, str]] = [
    (transition["id"], name)
    for transition in json.loads(TABLE_PATH.read_text(encoding="utf-8"))["transitions"]
    for name in transition.get("audit", [])
    if name in RECORDED_EVENTS
]


@pytest.mark.parametrize(("row", "name"), TABLE_ROWS)
def test_every_table_row_maps_to_the_server_shape(row: str, name: str) -> None:
    sent = _Sent()
    lifecycle = _lifecycle(sent)
    lifecycle.requested()
    if name == "hold.ended":  # a hold must have started for its end to be mapped
        started = Transition(
            row_id="T22",
            effects=(),
            audit=("hold.started",),
            epoch=1,
            epoch_changed=False,
            metadata={},
        )
        lifecycle.observe(Event(name="call.hold", at_ms=500, recipients=2), started)
    transition = Transition(
        row_id=row, effects=(), audit=(name,), epoch=1, epoch_changed=False, metadata={}
    )
    event = Event(name=name, at_ms=1_000, recipients=2, reason="client_initiated")
    lifecycle.observe(event, transition)
    assert asyncio.run(lifecycle.flush()) == []
    sent_for_name = [params for params in sent.params if params["event"] == name]
    assert sent_for_name, (row, name)  # an unmapped row is audited and sends nothing
    for params in sent_for_name:
        _check(name, params["data"])


def test_the_call_requested_is_seq_one_and_the_keepalive_replays_it_byte_equal() -> None:
    sent = _Sent()
    lifecycle = _lifecycle(sent)
    lifecycle.requested()
    asyncio.run(lifecycle.flush())
    asyncio.run(lifecycle.keepalive())
    assert len(sent.params) == 2
    assert sent.params[0]["seq"] == 1 and sent.params[0]["event"] == "call.requested"
    assert sent.params[0] == sent.params[1]


def test_nothing_is_sent_for_a_session_that_never_started() -> None:
    sent = _Sent()
    lifecycle = _lifecycle(sent)
    lifecycle.observe(
        Event(name="call.connected", at_ms=1_000),
        Transition(
            row_id="T01",
            effects=(),
            audit=("call.connected",),
            epoch=1,
            epoch_changed=False,
            metadata={},
        ),
    )
    assert asyncio.run(lifecycle.flush()) == []
    asyncio.run(lifecycle.keepalive())
    assert sent.params == []


def test_a_call_with_no_connected_time_reports_zero_duration() -> None:
    sent = _Sent()
    lifecycle = _lifecycle(sent)
    lifecycle.requested()
    ctx = SimpleNamespace(
        escalations=0,
        end_reason="guest_hangup",
        end_by="guest",
        connected_at=0,
        state="connecting",
    )
    data = lifecycle._call_ended(ctx, 5_000)
    assert data is not None
    _check("call.ended", data)
    assert data["duration_ms"] == 0


def test_the_call_ended_sums_split_the_duration_between_ai_staff_and_hold() -> None:
    sent = _Sent()
    ctx = SimpleNamespace(
        escalations=0,
        invite_attempt=0,
        recovery_reason="unanswered",
        recovery_attempt=0,
        end_reason="guest_hangup",
        end_by="guest",
        connected_at=0,
        state="ai_active",
        floor="ai",
        hold=None,
    )
    lifecycle = _lifecycle(sent, machine=lambda: SimpleNamespace(ctx=ctx))

    def step(at: int, row: str, audit: tuple[str, ...] = ()) -> None:
        transition = Transition(
            row_id=row, effects=(), audit=audit, epoch=1, epoch_changed=False, metadata={}
        )
        lifecycle.observe(Event(name=row, at_ms=at, recipients=2), transition)

    lifecycle.requested()
    step(0, "T01", ("call.connected",))  # ai floor, no hold
    ctx.hold = "initial"
    step(10_000, "T22", ("hold.started",))  # 0-10 s on the ai floor
    ctx.hold, ctx.floor = None, "staff"
    step(20_000, "T41", ("hold.ended",))  # 10-20 s on the ai floor, under the initial hold
    step(30_000, "T45")  # 20-30 s on the staff floor
    step(40_000, "T72", ("call.ended",))  # 30-40 s on the staff floor, then the hang-up
    assert asyncio.run(lifecycle.flush()) == []

    (ended,) = [params["data"] for params in sent.params if params["event"] == "call.ended"]
    assert ended["duration_ms"] == 40_000
    assert ended["ai_ms"] == 20_000
    assert ended["staff_ms"] == 20_000
    assert ended["hold_ms"] == 10_000
    assert ended["ai_ms"] + ended["staff_ms"] == ended["duration_ms"]
    _check("call.ended", ended)
