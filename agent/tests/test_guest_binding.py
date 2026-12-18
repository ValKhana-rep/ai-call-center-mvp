"""The call binder over S1-3's reservation ledger (S1-4b, C-2): a claimed row binds, anything else
refuses, and the settle runs once. Nothing logged names the identity or the room."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from receptionist import guest_token
from receptionist.call_binding import CallBinding, admit_call
from receptionist.guest_admission import verify_admission
from receptionist.guest_binding import GuestLedgerBinder
from receptionist.guest_contract import AGENT_NAME, GLOBAL_MAX_CALL_S, RESERVATION_REF_PREFIX
from receptionist.guest_ledger import ACTIVE, DISPATCHED, MeasuredUsage
from receptionist.usage import UsageAggregate
from tests.guest_support import (
    ADMISSION_KEY_RAW,
    CAMPAIGN,
    Clock,
    admission_token,
    endpoint_for,
    ledger_at,
    reservation_rows,
)

OTHER_ROOM = "acc-call-" + "1" * 26


def _metadata(reservation_id: str, context_ref: str | None = None) -> str:
    return json.dumps(
        {"v": 1, "reservation": RESERVATION_REF_PREFIX + reservation_id, "ctx": context_ref},
        separators=(",", ":"),
    )


def _reserve(ledger: Any, clock: Clock, **fields: Any) -> Any:
    claims = verify_admission(
        admission_token(clock, **fields), ADMISSION_KEY_RAW, now=clock(), campaign=CAMPAIGN
    )
    return ledger.reserve(claims, campaign=CAMPAIGN, max_concurrent=1, now=clock())


@pytest.fixture
def claimed_call(tmp_path: Path) -> Any:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    reservation = _reserve(ledger, clock, kind="rerun", max_call_s=90)
    assert ledger.claim(
        reservation.id, room=reservation.room, agent_name=AGENT_NAME, job_id="job-1", now=clock()
    )
    endpoint = endpoint_for(ledger, clock)
    guest_token.activate(endpoint)
    try:
        yield reservation, ledger, clock
    finally:
        guest_token.activate(None)


async def test_a_claimed_reservation_binds_to_its_room_and_identity(claimed_call: Any) -> None:
    reservation, _ledger, clock = claimed_call
    binding = await GuestLedgerBinder(clock=clock).bind(reservation.room, _metadata(reservation.id))
    assert isinstance(binding, CallBinding)
    assert binding.call_key == reservation.room
    assert binding.guest_identity == reservation.identity
    assert binding.reservation_id == reservation.id
    # The admission's own cap (90 s) is tighter than its whole reserved minutes (120 s).
    assert binding.limit_s == float(min(90, reservation.reserved_minutes * 60, GLOBAL_MAX_CALL_S))
    assert binding.limit_s == 90.0
    assert binding.admission_kind == "rerun"
    assert binding.minted_at is not None
    assert admit_call(reservation.room, binding) is binding


async def test_an_unclaimed_reservation_is_refused(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    reservation = _reserve(ledger, clock)
    guest_token.activate(endpoint_for(ledger, clock))
    try:
        binder = GuestLedgerBinder(clock=clock)
        # RESERVED, not DISPATCHED (claimed): nothing is bound, whatever the room says.
        assert await binder.bind(reservation.room, _metadata(reservation.id)) is None
    finally:
        guest_token.activate(None)


async def test_another_room_unknown_id_bad_metadata_or_no_endpoint_give_none(
    claimed_call: Any,
) -> None:
    reservation, _ledger, clock = claimed_call
    binder = GuestLedgerBinder(clock=clock)
    assert await binder.bind(OTHER_ROOM, _metadata(reservation.id)) is None
    assert await binder.bind(reservation.room, _metadata("0" * 26)) is None
    assert await binder.bind(reservation.room, "{not json") is None
    guest_token.activate(None)
    assert await binder.bind(reservation.room, _metadata(reservation.id)) is None


FULL_FIELDS = {
    "llm_in": "20000",
    "llm_in_audio": "15000",
    "llm_in_text": "5000",
    "llm_out": "9000",
    "llm_out_audio": "8000",
    "llm_out_text": "900",
    "llm_out_reasoning": "100",
}


async def test_settle_passes_the_measured_usage_to_the_finish(
    claimed_call: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    reservation, _ledger, clock = claimed_call
    calls: list[tuple[str, MeasuredUsage | None]] = []

    async def finish(reservation_id: str, usage: MeasuredUsage | None = None) -> None:
        calls.append((reservation_id, usage))

    monkeypatch.setattr(guest_token, "finish_guest", finish)
    binder = GuestLedgerBinder(clock=clock)
    await binder.settle(reservation.id, UsageAggregate(fields=dict(FULL_FIELDS), model_sessions=2))
    await binder.settle(reservation.id, UsageAggregate())
    assert calls == [
        (reservation.id, MeasuredUsage.from_fields(FULL_FIELDS, 2)),
        (reservation.id, None),
    ]
    assert calls[0][1] is not None


async def test_a_full_aggregate_settles_at_the_measured_figures(claimed_call: Any) -> None:
    reservation, ledger, clock = claimed_call
    aggregate = UsageAggregate(fields=dict(FULL_FIELDS), model_sessions=2)
    await GuestLedgerBinder(clock=clock).settle(reservation.id, aggregate)
    row = reservation_rows(ledger)[0]
    assert row["settle_basis"] == "measured"
    assert row["actual_cost_micros"] == 180_500  # the same figures as the ledger test


async def test_a_missing_field_settles_on_the_full_reservation(claimed_call: Any) -> None:
    reservation, ledger, clock = claimed_call
    fields = dict(FULL_FIELDS)
    fields["llm_out_audio"] = "unavailable"
    await GuestLedgerBinder(clock=clock).settle(
        reservation.id, UsageAggregate(fields=fields, model_sessions=2)
    )
    row = reservation_rows(ledger)[0]
    assert row["settle_basis"] == "reserved"
    assert row["actual_cost_micros"] == reservation.reserved_cost_micros


async def test_connected_marks_the_reservation_active(claimed_call: Any) -> None:
    reservation, ledger, clock = claimed_call
    assert reservation_rows(ledger)[0]["state"] == DISPATCHED
    binder = GuestLedgerBinder(clock=clock)
    await binder.connected(reservation.id)
    assert reservation_rows(ledger)[0]["state"] == ACTIVE
    await binder.connected(reservation.id)  # idempotent
    assert reservation_rows(ledger)[0]["state"] == ACTIVE


async def test_connected_without_an_endpoint_is_a_no_op(claimed_call: Any) -> None:
    reservation, ledger, clock = claimed_call
    guest_token.activate(None)
    await GuestLedgerBinder(clock=clock).connected(reservation.id)
    assert reservation_rows(ledger)[0]["state"] == DISPATCHED


async def test_nothing_logged_names_the_identity_or_the_room(
    claimed_call: Any, caplog: pytest.LogCaptureFixture
) -> None:
    reservation, _ledger, clock = claimed_call
    caplog.set_level(logging.DEBUG)
    binder = GuestLedgerBinder(clock=clock)
    await binder.bind(OTHER_ROOM, _metadata(reservation.id))
    await binder.bind(reservation.room, _metadata("0" * 26))
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert reservation.identity not in text
    assert reservation.room not in text
