"""The lifecycle events the worker records (S1-4b, section 6): every recorded name maps to the
server's own shape (an independent copy of the S1-10 table), call.requested is seq 1, the keep-
alive replays it byte-equal, and nothing is sent for a session that never started."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from receptionist import call_contract as cc
from receptionist.call_binding import CallBinding
from receptionist.call_events import CallEventRecorder
from receptionist.call_state import Event, Transition
from receptionist.call_wiring import LifecycleEvents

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
    return LifecycleEvents(
        recorder=recorder,
        send=sent,
        binding=_binding(),
        machine=machine or (lambda: SimpleNamespace(ctx=ctx)),
        model_sessions=lambda: 1,
        audit=lambda name: None,
    )


@pytest.mark.parametrize(
    ("name", "row"),
    [
        ("call.connected", "T01"),
        ("escalation.requested", "T10"),
        ("escalation.unanswered", "T31"),
        ("staff.invited", "T10"),
        ("staff.joined", "T41"),
        ("hold.started", "T22"),
        ("hold.ended", "T41"),
        ("ai.recovered", "T62"),
        ("returned_to_ai", "T71"),
        ("call.ended", "T72"),
        ("staff.left", "T75"),
        ("escalation.capped", "T12"),
        ("hold.warned", "T50"),
        ("recovery.failed", "T66"),
    ],
)
def test_each_recorded_event_maps_to_the_server_shape(name: str, row: str) -> None:
    sent = _Sent()
    lifecycle = _lifecycle(sent)
    lifecycle.requested()
    ctx = lifecycle._machine().ctx
    event = Event(name=name, at_ms=1_000, recipients=2, reason="client_initiated")
    transition = Transition(
        row_id=row, effects=(), audit=(name,), epoch=1, epoch_changed=False, metadata={}
    )
    if name == "hold.ended":  # a hold must have started for its end to be mapped
        started = Transition(
            row_id="T22",
            effects=(),
            audit=("hold.started",),
            epoch=1,
            epoch_changed=False,
            metadata={},
        )
        assert lifecycle._data_for("hold.started", event, started, ctx, 500) == {"kind": "initial"}
    data = lifecycle._data_for(name, event, transition, ctx, 1_000)
    assert data is not None, name
    _check(name, data)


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
