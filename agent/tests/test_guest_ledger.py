"""S1-3 and S1-3a: the durable reservation ledger, the admission hook and the call watchdog.

Hermetic: the SQLite file lives in ``tmp_path``, time is injected, and the job objects are fakes.
Admissions are real signed tokens verified by ``verify_admission`` before the ledger sees them.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from receptionist import guest_ledger, guest_token
from receptionist.guest_admission import AdmissionClaims, verify_admission
from receptionist.guest_contract import (
    AGENT_NAME,
    CAMPAIGN_STOP_REPORT_MICROS,
    GLOBAL_MAX_CALL_S,
    ROOM_PREFIX,
)
from receptionist.guest_ledger import (
    ACTIVE,
    AMBIGUOUS,
    DISPATCHED,
    EXPIRED,
    RESERVED,
    SETTLED,
    Ledger,
    LedgerSchemaError,
    MeasuredUsage,
    Refused,
    Reservation,
    _cli,
    elapsed_minutes,
    max_model_turns,
    measured_cost_micros,
    reservation_cost_micros,
)
from receptionist.guest_token import (
    MaxDuration,
    activate,
    admit_job,
    guest_call_limit_s,
    guest_job_from_metadata,
)
from receptionist.ids import is_ulid
from tests.guest_support import (
    ADMISSION_KEY_RAW,
    ADMISSION_KEY_TEXT,
    CAMPAIGN,
    Clock,
    admission_token,
    body_of,
    endpoint_for,
    ledger_at,
    make_settings,
    post,
    reservation_rows,
)

RUN = "acc-ah-protocol-r1-20261218"
RUN_TWO = "acc-ah-protocol-r2-20261218"


def admit_claims(clock: Clock, **fields: Any) -> AdmissionClaims:
    """Sign an admission with the test key and verify it, as the endpoint does."""
    token = admission_token(clock, **fields)
    return verify_admission(token, ADMISSION_KEY_RAW, now=clock(), campaign=CAMPAIGN)


def reserve(ledger: Ledger, clock: Clock, *, max_concurrent: int = 10, **fields: Any) -> Any:
    return ledger.reserve(
        admit_claims(clock, **fields),
        campaign=CAMPAIGN,
        max_concurrent=max_concurrent,
        now=clock(),
    )


_CAP_SETTERS = {
    "max_calls": "UPDATE campaign SET max_calls = ? WHERE name = ?",
    "max_reruns": "UPDATE campaign SET max_reruns = ? WHERE name = ?",
    "max_minutes": "UPDATE campaign SET max_minutes = ? WHERE name = ?",
    "stop_report_micros": "UPDATE campaign SET stop_report_micros = ? WHERE name = ?",
    "hard_cap_micros": "UPDATE campaign SET hard_cap_micros = ? WHERE name = ?",
    "max_calls_per_run": "UPDATE campaign SET max_calls_per_run = ? WHERE name = ?",
}


def set_campaign(ledger: Ledger, **columns: int) -> None:
    conn = sqlite3.connect(ledger._path)
    try:
        for column, value in columns.items():
            conn.execute(_CAP_SETTERS[column], (value, CAMPAIGN))
        conn.commit()
    finally:
        conn.close()


def states(ledger: Ledger) -> dict[str, int]:
    return dict(ledger.status(CAMPAIGN)["states"])


def settle_all(ledger: Ledger, clock: Clock, reservation: Reservation) -> None:
    ledger.claim(
        reservation.id, room=reservation.room, agent_name=AGENT_NAME, job_id="j", now=clock()
    )
    ledger.settle(reservation.id, None, now=clock())


# --- settlement arithmetic (integer micro-dollars only) -----------------------------------------


def test_costs_are_integer_micros_and_minutes_round_up() -> None:
    assert isinstance(reservation_cost_micros(360), int)
    assert elapsed_minutes(61) == 2
    assert elapsed_minutes(3600) == 60
    assert elapsed_minutes(0) == 0


@pytest.mark.parametrize(
    ("max_call_s", "turns", "total", "minutes"),
    [
        (60, 4, 172_000, 1),
        (90, 6, 248_000, 2),
        (360, 24, 932_000, 6),
        (600, 40, 1_540_000, 10),
    ],
)
def test_the_reservation_formula_is_the_contract_worst_case(
    max_call_s: int, turns: int, total: int, minutes: int
) -> None:
    # call-token-api.md section 6 (addendum A-1): audio + context + text + Wren, integer micros.
    assert max_model_turns(max_call_s) == turns
    assert reservation_cost_micros(max_call_s) == total
    assert -(-max_call_s // 60) == minutes
    assert max_model_turns(600) == 40 and max_model_turns(90) == 6


# --- admission: single use, the jti, and refusals that consume nothing -------------------------


def test_a_jti_is_single_use_and_the_refused_second_use_reserves_nothing(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    claims = admit_claims(clock)
    ledger.reserve(claims, campaign=CAMPAIGN, max_concurrent=10, now=clock())
    with pytest.raises(Refused, match=r"^admission_used$"):
        ledger.reserve(claims, campaign=CAMPAIGN, max_concurrent=10, now=clock())
    assert states(ledger) == {RESERVED: 1}


def test_a_refused_reservation_leaves_the_jti_unconsumed(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    first = reserve(ledger, clock, max_concurrent=1)
    later = admit_claims(clock, run=RUN_TWO)
    with pytest.raises(Refused, match=r"^concurrency$"):
        ledger.reserve(later, campaign=CAMPAIGN, max_concurrent=1, now=clock())
    settle_all(ledger, clock, first)
    ledger.reserve(later, campaign=CAMPAIGN, max_concurrent=1, now=clock())  # not consumed
    assert states(ledger) == {SETTLED: 1, RESERVED: 1}


def test_a_failed_reservation_insert_rolls_back_the_jti(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    first = reserve(ledger, clock)
    claims = admit_claims(clock, run=RUN_TWO)

    # the new id collides with the first reservation's primary key: the jti INSERT runs first in
    # the same transaction, then the reservation INSERT fails
    with pytest.raises(sqlite3.IntegrityError):
        ledger.reserve(
            claims, campaign=CAMPAIGN, max_concurrent=10, now=clock(), new_id=lambda: first.id
        )
    conn = sqlite3.connect(ledger._path)  # a fresh connection sees only committed rows
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM admission_jti WHERE jti = ?", (claims.jti,)
        ).fetchone()
    finally:
        conn.close()
    assert row[0] == 0
    assert [row["id"] for row in reservation_rows(ledger)] == [first.id]
    ledger.reserve(claims, campaign=CAMPAIGN, max_concurrent=10, now=clock())  # still usable


def test_two_racing_threads_cannot_both_consume_one_jti(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    claims = admit_claims(clock)

    def attempt(_: int) -> str:
        try:
            ledger.reserve(claims, campaign=CAMPAIGN, max_concurrent=10, now=clock())
            return "ok"
        except Refused as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = sorted(pool.map(attempt, range(2)))
    assert outcomes == ["admission_used", "ok"]
    assert states(ledger) == {RESERVED: 1}


def test_a_mint_failure_expires_the_reservation_and_keeps_the_jti_consumed(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    claims = admit_claims(clock)
    reservation = ledger.reserve(claims, campaign=CAMPAIGN, max_concurrent=10, now=clock())
    assert ledger.release(reservation.id) is True
    assert states(ledger) == {EXPIRED: 1}
    # The admission was used; the harness re-mints with a new jti (a new admission).
    with pytest.raises(Refused, match=r"^admission_used$"):
        ledger.reserve(claims, campaign=CAMPAIGN, max_concurrent=10, now=clock())


# --- caps: refusal at each boundary, and a refused request reserves nothing --------------------


def test_the_calls_cap_refuses_the_next_call_at_the_exact_limit(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    set_campaign(ledger, max_calls=2, max_reruns=0)
    reserve(ledger, clock, run=RUN)
    reserve(ledger, clock, run=RUN)
    with pytest.raises(Refused, match=r"^cap_calls$"):
        reserve(ledger, clock, run=RUN)
    assert states(ledger) == {RESERVED: 2}


def test_the_per_run_cap_refuses_the_ninth_protocol_call_of_one_run(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    for _ in range(8):
        reserve(ledger, clock, run=RUN, max_call_s=60)
    with pytest.raises(Refused, match=r"^cap_calls_per_run$"):
        reserve(ledger, clock, run=RUN, max_call_s=60)
    reserve(ledger, clock, run=RUN_TWO, max_call_s=60)  # another run is not affected


def test_the_minutes_cap_refuses_at_the_exact_limit(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    set_campaign(ledger, max_minutes=20)  # two 10-minute calls fit exactly
    reserve(ledger, clock, run=RUN, max_call_s=600)
    reserve(ledger, clock, run=RUN_TWO, max_call_s=600)
    with pytest.raises(Refused, match=r"^cap_minutes$"):
        reserve(ledger, clock, run="acc-ah-protocol-r3-20261218", max_call_s=60)


def test_the_cost_cap_refuses_at_the_exact_stop_line(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    one_call = reservation_cost_micros(60)
    set_campaign(ledger, stop_report_micros=2 * one_call, hard_cap_micros=10_000_000)
    reserve(ledger, clock, run=RUN, max_call_s=60)
    reserve(ledger, clock, run=RUN_TWO, max_call_s=60)  # exactly at the line
    # Settled-or-reserved spend has reached the stop line: admissions stop (budget_stop).
    with pytest.raises(Refused, match=r"^cap_stop$"):
        reserve(ledger, clock, run="acc-ah-protocol-r3-20261218", max_call_s=60)


def test_r11_a_reservation_beyond_the_remaining_dollars_is_refused(tmp_path: Path) -> None:
    # R11: the audio term alone fits the remainder, the full reservation does not.
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    set_campaign(ledger, stop_report_micros=1_000_000, hard_cap_micros=10_000_000)
    assert 600 * 23_000 // 60 <= 1_000_000 < reservation_cost_micros(600)
    with pytest.raises(Refused, match=r"^cap_cost$"):
        reserve(ledger, clock, max_call_s=600)
    assert states(ledger) == {}  # nothing reserved, the admission is not consumed


def test_the_default_stop_line_is_the_lower_of_stop_and_hard_cap(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    status = ledger.status(CAMPAIGN)
    assert status["stop_report_micros"] == CAMPAIGN_STOP_REPORT_MICROS == 6_500_000
    assert status["hard_cap_micros"] == 7_500_000


def test_a_refused_request_leaves_the_admission_reusable(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    set_campaign(ledger, max_calls=1, max_reruns=0)
    first = admit_claims(clock, run=RUN)
    ledger.reserve(first, campaign=CAMPAIGN, max_concurrent=10, now=clock())
    later = admit_claims(clock, run=RUN_TWO)
    with pytest.raises(Refused):
        ledger.reserve(later, campaign=CAMPAIGN, max_concurrent=10, now=clock())
    set_campaign(ledger, max_calls=2)
    ledger.reserve(later, campaign=CAMPAIGN, max_concurrent=10, now=clock())  # not consumed
    assert states(ledger) == {RESERVED: 2}


def test_reservation_ids_and_rooms_are_random_and_bound(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    first = reserve(ledger, clock, run=RUN)
    second = reserve(ledger, clock, run=RUN_TWO)
    assert first.id != second.id and is_ulid(first.id) and is_ulid(second.id)
    assert first.room == ROOM_PREFIX + first.id
    identity_id = first.identity[len("guest-") :]
    assert first.identity.startswith("guest-") and is_ulid(identity_id)
    assert identity_id != first.id and is_ulid(second.identity[len("guest-") :])
    assert first.claim_deadline == clock.now + 120 + 60  # TTL + 60 s (call-token-api.md 6)


def test_the_stored_state_values_are_the_contract_names(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    reservation = reserve(ledger, clock, run=RUN)
    row = reservation_rows(ledger)[0]
    assert row["state"] == "reserved"
    assert (row["kind"], row["round"], row["max_call_s"]) == ("protocol", 1, 360)
    assert row["jti"] and row["id"] == reservation.id


# --- the rerun allowance and the per-run cap ---------------------------------------------------


def test_the_rerun_allowance_is_two(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    for run in (RUN, RUN):
        settle_all(ledger, clock, reserve(ledger, clock, run=run, kind="rerun"))
    refused = admit_claims(clock, run=RUN, kind="rerun")
    with pytest.raises(Refused, match=r"^cap_reruns$"):
        ledger.reserve(refused, campaign=CAMPAIGN, max_concurrent=10, now=clock())
    # the refused re-run consumed nothing, and a protocol call is still accepted
    reserve(ledger, clock, run=RUN_TWO)
    ledger.reserve(admit_claims(clock, run=RUN), campaign=CAMPAIGN, max_concurrent=10, now=clock())


def test_an_expired_rerun_does_not_use_the_allowance(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    expired = reserve(ledger, clock, run=RUN, kind="rerun")
    assert ledger.release(expired.id) is True
    reserve(ledger, clock, run=RUN, kind="rerun")
    reserve(ledger, clock, run=RUN, kind="rerun")
    with pytest.raises(Refused, match=r"^cap_reruns$"):
        reserve(ledger, clock, run=RUN, kind="rerun")


def test_protocol_and_canary_calls_are_capped_at_calls_minus_reruns(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    set_campaign(ledger, max_calls=4, max_reruns=2)
    reserve(ledger, clock, run=RUN)
    reserve(ledger, clock, run=RUN_TWO)
    with pytest.raises(Refused, match=r"^cap_calls$"):
        reserve(ledger, clock, run="acc-ah-protocol-r3-20261218")
    reserve(ledger, clock, run=RUN, kind="rerun")  # a re-run still passes (3 of 4 calls)


def test_the_per_run_cap_counts_protocol_calls_only(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    set_campaign(ledger, max_calls_per_run=1)
    reserve(ledger, clock, run=RUN, max_call_s=60)
    reserve(ledger, clock, run=RUN, kind="rerun", max_call_s=60)
    reserve(ledger, clock, round=0, kind="canary", scenario="canary", max_call_s=60)
    with pytest.raises(Refused, match=r"^cap_calls_per_run$"):
        reserve(ledger, clock, run=RUN, max_call_s=60)


# --- the reserved amount, mark_active and measured settlement ---------------------------------


def test_max_call_s_comes_from_the_claims(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    reservation = reserve(ledger, clock, max_call_s=90)
    assert reservation.reserved_minutes == 2
    assert reservation.reserved_cost_micros == 248_000
    assert ledger.reservation_max_call_s(reservation.id) == 90
    assert ledger.reservation_max_call_s("0" * 26) is None


def test_mark_active_moves_dispatched_to_active_once(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    reservation = reserve(ledger, clock, run=RUN)
    assert ledger.mark_active(reservation.id, now=clock()) is False  # reserved
    assert ledger.claim(
        reservation.id, room=reservation.room, agent_name=AGENT_NAME, job_id="j", now=clock()
    )
    assert ledger.mark_active(reservation.id, now=clock()) is True
    assert ledger.mark_active(reservation.id, now=clock()) is True  # idempotent
    assert states(ledger) == {ACTIVE: 1}
    ledger.settle(reservation.id, None, now=clock())
    assert ledger.mark_active(reservation.id, now=clock()) is False  # settled
    expired = reserve(ledger, clock, run=RUN_TWO)
    ledger.release(expired.id)
    assert ledger.mark_active(expired.id, now=clock()) is False


def test_settle_with_measured_usage(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    reservation = reserve(ledger, clock, run=RUN, max_call_s=600)
    ledger.claim(
        reservation.id, room=reservation.room, agent_name=AGENT_NAME, job_id="j", now=clock()
    )
    usage = MeasuredUsage.from_fields(
        {
            "llm_in": "20000",
            "llm_in_audio": "15000",
            "llm_in_text": "5000",
            "llm_out": "9000",
            "llm_out_audio": "8000",
            "llm_out_text": "900",
            "llm_out_reasoning": "100",
        },
        model_sessions=2,
    )
    assert usage is not None
    assert ledger.settle(reservation.id, usage, now=clock.now + 61) is True
    row = reservation_rows(ledger)[0]
    assert row["actual_cost_micros"] == 180_500  # 60,000 + 96,000 + 4,500 + 20,000
    assert row["settle_basis"] == "measured"
    assert row["actual_minutes"] == 2
    assert states(ledger) == {SETTLED: 1}


def test_two_sessions_sum_into_one_settle(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    reservation = reserve(ledger, clock, run=RUN, max_call_s=600)
    ledger.claim(
        reservation.id, room=reservation.room, agent_name=AGENT_NAME, job_id="j", now=clock()
    )
    first = {"llm_in": "1000", "llm_in_audio": "1000", "llm_in_text": "0", "llm_out": "500"}
    second = {"llm_in": "2000", "llm_in_audio": "2000", "llm_in_text": "0", "llm_out": "700"}
    fields = {
        "llm_out_audio": "0",
        "llm_out_text": "0",
        "llm_out_reasoning": "0",
    }
    summed = {key: str(int(first[key]) + int(second[key])) for key in first}
    summed.update(fields)
    usage = MeasuredUsage.from_fields(summed, model_sessions=2)
    assert usage is not None and usage.input_tokens == 3000
    assert ledger.settle(reservation.id, usage, now=clock.now + 10) is True
    cost = reservation_rows(ledger)[0]["actual_cost_micros"]
    other = MeasuredUsage.from_fields({key: "999999" for key in summed}, model_sessions=1)
    assert other is not None
    assert ledger.settle(reservation.id, other, now=clock.now + 9999) is True  # first wins
    assert reservation_rows(ledger)[0]["actual_cost_micros"] == cost


@pytest.mark.parametrize(
    ("fields", "sessions"),
    [
        pytest.param(None, 1, id="no-usage"),
        pytest.param("unavailable", 1, id="unavailable"),
        pytest.param("missing", 1, id="missing-key"),
        pytest.param("-1", 1, id="negative"),
        pytest.param("1.5", 1, id="decimal"),
        pytest.param("ok", 0, id="no-sessions"),
    ],
)
def test_unmeasurable_usage_settles_the_full_reservation(
    tmp_path: Path, fields: str | None, sessions: int
) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    reservation = reserve(ledger, clock, run=RUN, max_call_s=60)
    ledger.claim(
        reservation.id, room=reservation.room, agent_name=AGENT_NAME, job_id="j", now=clock()
    )
    usage: MeasuredUsage | None = None
    if fields is not None:
        base = {key: "10" for key in ("llm_in", "llm_in_audio", "llm_in_text")}
        base.update({key: "10" for key in ("llm_out", "llm_out_audio", "llm_out_text")})
        base["llm_out_reasoning"] = "10"
        if fields == "unavailable":
            base["llm_in"] = "unavailable"
        elif fields == "missing":
            del base["llm_out_reasoning"]
        elif fields == "-1":
            base["llm_in"] = "-1"
        elif fields == "1.5":
            base["llm_in"] = "1.5"
        usage = MeasuredUsage.from_fields(base, model_sessions=sessions)
        assert usage is None
    assert ledger.settle(reservation.id, usage, now=clock.now + 30) is True
    row = reservation_rows(ledger)[0]
    assert row["settle_basis"] == "reserved"
    assert row["actual_cost_micros"] == reservation.reserved_cost_micros


def test_measured_cost_above_the_reservation_is_recorded_and_counts(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    set_campaign(ledger, stop_report_micros=600_000, hard_cap_micros=10_000_000)
    first = reserve(ledger, clock, run=RUN, max_call_s=60)  # reserves 172,000
    ledger.claim(first.id, room=first.room, agent_name=AGENT_NAME, job_id="j", now=clock())
    usage = MeasuredUsage.from_fields(
        {
            "llm_in": "160000",
            "llm_in_audio": "160000",
            "llm_in_text": "0",
            "llm_out": "0",
            "llm_out_audio": "0",
            "llm_out_text": "0",
            "llm_out_reasoning": "0",
        },
        model_sessions=1,
    )
    assert usage is not None and measured_cost_micros(usage) == 500_000
    ledger.settle(first.id, usage, now=clock.now + 60)
    assert reservation_rows(ledger)[0]["actual_cost_micros"] == 500_000
    # 500,000 settled + 172,000 reserved is over the 600,000 line: the cost check uses the measure
    with pytest.raises(Refused, match=r"^cap_cost$"):
        reserve(ledger, clock, run=RUN_TWO, max_call_s=60)


def test_other_output_tokens_are_priced_at_the_audio_rate() -> None:
    usage = MeasuredUsage.from_fields(
        {
            "llm_in": "1000",
            "llm_in_audio": "0",
            "llm_in_text": "0",
            "llm_out": "10000",
            "llm_out_audio": "2000",
            "llm_out_text": "0",
            "llm_out_reasoning": "0",
        },
        model_sessions=1,
    )
    assert usage is not None
    assert usage.output_other_tokens == 8000
    assert measured_cost_micros(usage) == 3 * 1000 + 12 * 10_000 + 20_000


# --- the admission hook -------------------------------------------------------------------------


@dataclass
class FakeRoom:
    name: str


@dataclass
class FakeJob:
    metadata: str | None


@dataclass
class FakeRequest:
    job: FakeJob
    room: FakeRoom
    agent_name: str = AGENT_NAME
    id: str = "job-1"
    accepted: bool = False
    rejected: list[bool] = field(default_factory=list)

    async def accept(self, **_: Any) -> None:
        self.accepted = True

    async def reject(self, *, terminate: bool = True) -> None:
        self.rejected.append(terminate)


@pytest.fixture
def active_endpoint(tmp_path: Path) -> Any:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    endpoint = endpoint_for(ledger, clock, settings=make_settings())
    activate(endpoint)
    yield clock, ledger, tmp_path
    activate(None)


def metadata_for(reservation_id: str, context_ref: str | None = None) -> str:
    return json.dumps({"v": 1, "reservation": "res-" + reservation_id, "ctx": context_ref})


async def test_a_matching_reserved_job_is_dispatched_and_accepted(active_endpoint: Any) -> None:
    clock, ledger, _ = active_endpoint
    reservation = reserve(ledger, clock, run=RUN)
    request = FakeRequest(FakeJob(metadata_for(reservation.id)), FakeRoom(reservation.room))
    await admit_job(request)  # type: ignore[arg-type]
    assert request.accepted and request.rejected == []
    assert states(ledger) == {DISPATCHED: 1}


async def test_a_duplicate_dispatch_is_rejected_with_terminate(active_endpoint: Any) -> None:
    clock, ledger, _ = active_endpoint
    reservation = reserve(ledger, clock, run=RUN)
    first = FakeRequest(FakeJob(metadata_for(reservation.id)), FakeRoom(reservation.room))
    second = FakeRequest(FakeJob(metadata_for(reservation.id)), FakeRoom(reservation.room), id="j2")
    await admit_job(first)  # type: ignore[arg-type]
    await admit_job(second)  # type: ignore[arg-type]
    assert first.accepted and second.rejected == [True] and not second.accepted


@pytest.mark.parametrize(
    "case",
    [
        "room_mismatch",
        "no_metadata",
        "garbage_metadata",
        "wrong_version",
        "agent_name",
        "unknown_id",
    ],
)
async def test_every_other_job_shape_is_rejected_with_terminate(
    active_endpoint: Any, case: str
) -> None:
    clock, ledger, _ = active_endpoint
    reservation = reserve(ledger, clock, run=RUN)
    room = FakeRoom(reservation.room)
    metadata: str | None = metadata_for(reservation.id)
    agent = AGENT_NAME
    if case == "room_mismatch":
        room = FakeRoom(ROOM_PREFIX + "0" * 26)
    elif case == "no_metadata":
        metadata = None
    elif case == "garbage_metadata":
        metadata = "{not json"
    elif case == "wrong_version":
        metadata = json.dumps({"v": 2, "reservation": "res-" + reservation.id, "ctx": None})
    elif case == "agent_name":
        agent = "someone-else"
    else:
        metadata = metadata_for("f" * 26)
    request = FakeRequest(FakeJob(metadata), room, agent_name=agent)
    await admit_job(request)  # type: ignore[arg-type]
    assert request.rejected == [True] and not request.accepted
    assert states(ledger) == {RESERVED: 1}


async def test_an_expired_reservation_is_rejected_and_never_billed(active_endpoint: Any) -> None:
    clock, ledger, _ = active_endpoint
    reservation = reserve(ledger, clock, run=RUN)
    clock.advance(181)  # past TTL + 60 s claim grace
    request = FakeRequest(FakeJob(metadata_for(reservation.id)), FakeRoom(reservation.room))
    await admit_job(request)  # type: ignore[arg-type]
    assert request.rejected == [True]
    assert states(ledger) == {RESERVED: 1}


def test_job_metadata_is_strict_and_carries_references_only() -> None:
    good = "a" * 26
    ctx = "ctx-" + "B" * 22
    parsed = guest_job_from_metadata(json.dumps({"v": 1, "reservation": "res-" + good, "ctx": ctx}))
    assert parsed == guest_job_from_metadata(metadata_for(good, ctx))
    assert parsed is not None and parsed.reservation_id == good and parsed.context_ref == ctx
    no_context = guest_job_from_metadata(metadata_for(good))
    assert no_context is not None and no_context.context_ref is None
    bad = [
        {"v": True, "reservation": "res-" + good, "ctx": None},
        {"v": 1, "reservation": good, "ctx": None},  # the res- prefix is required
        {"v": 1, "reservation": "res-" + "A" * 26, "ctx": None},
        {"v": 1, "reservation": "res-" + "i" * 26, "ctx": None},
        {"v": 1, "reservation": "res-" + "a" * 25, "ctx": None},
        {"v": 1, "reservation": "res-" + good, "ctx": "ctx-short"},
        {"v": 1, "reservation": "res-" + good, "ctx": 5},
        {"v": 1, "reservation": "res-" + good},  # ctx is required (null when none)
        {"v": 1, "reservation": "res-" + good, "ctx": None, "x": 1},
        {"v": 1, "reservation_id": good, "ctx": None},
    ]
    for data in bad:
        assert guest_job_from_metadata(json.dumps(data)) is None, data
    assert guest_job_from_metadata(None) is None
    assert guest_job_from_metadata("{not json") is None


# --- reconciliation -----------------------------------------------------------------------------


def test_reconcile_expires_reservations_and_marks_active_ones_ambiguous(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    reserve(ledger, clock, run=RUN)
    clock.advance(200)
    counts = ledger.reconcile(now=clock(), startup=False)
    assert counts == {"expired": 1, "ambiguous": 0}
    assert states(ledger) == {EXPIRED: 1}

    clock2 = Clock(clock() + 1)
    claimed = reserve(ledger, clock2, run=RUN_TWO)
    assert ledger.claim(
        claimed.id, room=claimed.room, agent_name=AGENT_NAME, job_id="j", now=clock2()
    )

    # Worker restart: the dispatched call was billable and never settled.
    counts = ledger.reconcile(now=clock2(), startup=True)
    assert counts["ambiguous"] == 1
    status = ledger.status(CAMPAIGN)
    assert status["halted"] is True and status["halt_reason"] == "ambiguous"
    with pytest.raises(Refused, match=r"^campaign_halted$"):
        reserve(ledger, clock2, run="acc-ah-protocol-r3-20261218")

    assert ledger.settle_ambiguous(claimed.id, minutes=1, cost_micros=45_000, now=clock2())
    assert ledger.status(CAMPAIGN)["halted"] is False
    reserve(ledger, clock2, run="acc-ah-protocol-r3-20261218")


def test_startup_reconcile_marks_reserved_dispatched_and_active_ambiguous(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    reserved = reserve(ledger, clock, run=RUN)
    dispatched = reserve(ledger, clock, run=RUN_TWO)
    ledger.claim(
        dispatched.id, room=dispatched.room, agent_name=AGENT_NAME, job_id="j", now=clock()
    )
    active = reserve(ledger, clock, run="acc-ah-protocol-r3-20261218")
    ledger.claim(active.id, room=active.room, agent_name=AGENT_NAME, job_id="k", now=clock())
    ledger.mark_active(active.id, now=clock())
    counts = ledger.reconcile(now=clock(), startup=True)
    assert counts == {"expired": 0, "ambiguous": 3}
    assert states(ledger) == {AMBIGUOUS: 3}
    assert ledger.status(CAMPAIGN)["halted"] is True
    for reservation_id in (reserved.id, dispatched.id):
        assert ledger.settle_ambiguous(reservation_id, minutes=1, cost_micros=1, now=clock())
        assert ledger.status(CAMPAIGN)["halted"] is True  # one ambiguous row is still left
    assert ledger.settle_ambiguous(active.id, minutes=1, cost_micros=1, now=clock())
    assert ledger.status(CAMPAIGN)["halted"] is False
    assert not ledger.settle_ambiguous(active.id, minutes=1, cost_micros=1, now=clock())


def test_an_old_schema_file_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "old-ledger.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE reservation (id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()
    with pytest.raises(LedgerSchemaError):
        Ledger(path).init()
    conn = sqlite3.connect(path)  # refused, and left exactly as it was
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM reservation").fetchone()[0] == 0
    finally:
        conn.close()


def _schema_state(path: Path) -> tuple[int, int]:
    conn = sqlite3.connect(path)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite%'"
        ).fetchone()[0]
    finally:
        conn.close()
    return version, tables


def test_a_crash_before_the_version_stamp_leaves_nothing_and_the_restart_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "guest-ledger.sqlite3"
    # a statement that fails after the DDL and before the user_version stamp: the crash point
    monkeypatch.setattr(guest_ledger, "SCHEMA", guest_ledger.SCHEMA + "CREATE TABLE crash (;\n")
    with pytest.raises(sqlite3.OperationalError):
        Ledger(path).init()
    monkeypatch.undo()
    assert _schema_state(path) == (0, 0)  # the DDL rolled back with the stamp
    Ledger(path).init()  # the restart is an ordinary first start
    assert _schema_state(path) == (2, 3)  # campaign, admission_jti, reservation


def test_two_concurrent_initializers_both_succeed(tmp_path: Path) -> None:
    path = tmp_path / "guest-ledger.sqlite3"
    # both threads reach init() on the fresh file together; the barrier times out rather than hangs
    barrier = threading.Barrier(2, timeout=10)

    def initialise() -> None:
        ledger = Ledger(path)
        barrier.wait()
        ledger.init()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(initialise) for _ in range(2)]
        for future in futures:
            future.result()  # raises if either initializer failed
    # user_version 2, plus campaign, admission_jti and reservation
    assert _schema_state(path) == (2, 3)


def test_the_wal_switch_retries_a_busy_lock_then_succeeds() -> None:
    calls: list[str] = []

    def flaky(sql: str) -> object:
        calls.append(sql)
        if len(calls) < 3:
            raise sqlite3.OperationalError("database is locked")
        return None

    guest_ledger._switch_to_wal(flaky)
    assert calls == ["PRAGMA journal_mode=WAL"] * 3


def test_the_wal_switch_refuses_other_errors_at_once() -> None:
    calls: list[str] = []

    def broken(sql: str) -> object:
        calls.append(sql)
        raise sqlite3.OperationalError("unable to open database file")

    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        guest_ledger._switch_to_wal(broken)
    assert len(calls) == 1


def test_the_wal_switch_gives_up_after_its_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guest_ledger, "_WAL_RETRY_SECONDS", 0.05)

    def always_locked(sql: str) -> object:
        raise sqlite3.OperationalError("database is locked")

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        guest_ledger._switch_to_wal(always_locked)


def test_an_initialised_ledger_is_left_alone_by_a_second_init(tmp_path: Path) -> None:
    path = tmp_path / "guest-ledger.sqlite3"
    Ledger(path).init()
    Ledger(path).init()
    assert _schema_state(path) == (2, 3)  # campaign, admission_jti, reservation


def test_call_view_reports_kind_and_max_call_s(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    reservation = reserve(ledger, clock, run=RUN, kind="rerun", max_call_s=90)
    view = ledger.call_view(reservation.id)
    assert view is not None
    assert (view.kind, view.max_call_s, view.state) == ("rerun", 90, "reserved")
    assert view.room not in repr(view) and view.identity not in repr(view)
    assert ledger.call_view("0" * 26) is None


# --- settlement ---------------------------------------------------------------------------------


def test_settle_is_idempotent_and_never_bills_more_than_the_reservation(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    reservation = reserve(ledger, clock, run=RUN)
    assert ledger.settle(reservation.id, None, now=clock()) is False  # RESERVED: not settled
    assert ledger.claim(
        reservation.id, room=reservation.room, agent_name=AGENT_NAME, job_id="j", now=clock()
    )
    assert ledger.settle(reservation.id, None, now=clock.now + 61) is True
    assert ledger.settle(reservation.id, None, now=clock.now + 9999) is True  # idempotent
    status = ledger.status(CAMPAIGN)
    assert status["states"] == {SETTLED: 1}
    assert status["minutes_committed_or_reserved"] == 2
    assert status["cost_micros_committed_or_reserved"] == reservation.reserved_cost_micros


def test_settle_charges_the_full_reservation_for_a_short_call(tmp_path: Path) -> None:
    # A 5-minute call on a 10-minute reservation settles on the full reservation when usage is not
    # measured, so the campaign spend is not understated (contract section 6).
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    reservation = reserve(ledger, clock, run=RUN, max_call_s=600)
    ledger.claim(
        reservation.id, room=reservation.room, agent_name=AGENT_NAME, job_id="j", now=clock()
    )
    ledger.settle(reservation.id, None, now=clock.now + 5 * 60)
    status = ledger.status(CAMPAIGN)
    assert status["minutes_committed_or_reserved"] == 5
    assert status["cost_micros_committed_or_reserved"] == reservation.reserved_cost_micros
    assert reservation.reserved_cost_micros == 1_540_000


# --- the watchdog --------------------------------------------------------------------------------


async def test_max_duration_deletes_the_room_once_at_the_limit() -> None:
    now = {"t": 0.0}
    deleted: list[str] = []
    watchdog = MaxDuration(
        limit_s=360,
        clock=lambda: now["t"],
        delete_room=lambda: deleted.append("room"),
    )
    watchdog.start()
    now["t"] = 359
    assert await watchdog.check() is False
    now["t"] = 360
    assert await watchdog.check() is True
    now["t"] = 500
    assert await watchdog.check() is False
    assert deleted == ["room"] and watchdog.fired


async def test_the_claimed_max_call_s_is_the_call_limit(
    active_endpoint: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock, ledger, _ = active_endpoint
    reservation = reserve(ledger, clock, run=RUN, max_call_s=600)
    assert await guest_call_limit_s(reservation.id) == 600.0
    monkeypatch.setattr(guest_token, "GLOBAL_MAX_CALL_S", 300)
    assert await guest_call_limit_s(reservation.id) == 300.0
    assert GLOBAL_MAX_CALL_S == 900  # the production constant is untouched by the test


async def test_mints_are_refused_while_an_ambiguous_row_is_outstanding(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    claimed = reserve(ledger, clock, run=RUN)
    ledger.claim(claimed.id, room=claimed.room, agent_name=AGENT_NAME, job_id="j", now=clock())
    ledger.reconcile(now=clock(), startup=True)
    endpoint = endpoint_for(ledger, clock)
    response = await endpoint.handle(post(body_of(admission_token(clock, run=RUN_TWO))))
    assert response.status == 503  # reconciliation_pending: fail closed
    assert states(ledger)[AMBIGUOUS] == 1


# --- the admission CLI (no token, jti or key is printed) ----------------------------------------


def _key_file(tmp_path: Path) -> Path:
    path = tmp_path / "admission.key"
    path.write_text(ADMISSION_KEY_TEXT + "\n", encoding="utf-8")
    return path


def test_admit_writes_a_verifiable_file_and_prints_no_secret(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "admission-1.txt"
    code = _cli(
        [
            "admit",
            "--key-file",
            str(_key_file(tmp_path)),
            "--run",
            RUN,
            "--round",
            "1",
            "--scenario",
            "AH-01",
            "--kind",
            "protocol",
            "--max-call-s",
            "360",
            "--out",
            str(out),
        ]
    )
    assert code == 0
    printed = capsys.readouterr().out
    token = out.read_text(encoding="utf-8").strip()
    verify_admission(token, ADMISSION_KEY_RAW, now=time.time(), campaign=CAMPAIGN)
    assert token not in printed and ADMISSION_KEY_TEXT not in printed
    assert json.loads(printed)["admitted"] == "AH-01"
    if os.name == "posix":
        assert out.stat().st_mode & 0o777 == 0o600


def _admit_argv(key: str, out: Path, overrides: dict[str, str] | None = None) -> list[str]:
    values = {
        "--run": RUN,
        "--round": "1",
        "--scenario": "AH-01",
        "--kind": "protocol",
        "--max-call-s": "360",
        **(overrides or {}),
    }
    argv = ["admit", "--key-file", key, "--out", str(out)]
    for name, value in values.items():
        argv.extend([name, value])
    return argv


def test_admit_refuses_a_canary_with_round_one_and_an_existing_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    key = str(_key_file(tmp_path))
    out = tmp_path / "canary.txt"
    canary = {"--round": "1", "--scenario": "canary", "--kind": "canary", "--max-call-s": "60"}
    assert _cli(_admit_argv(key, out, canary)) == 2 and not out.exists()
    out.write_text("keep me", encoding="utf-8")
    assert _cli(_admit_argv(key, out)) == 2
    assert out.read_text(encoding="utf-8") == "keep me"
    assert "refused" in capsys.readouterr().err


def test_admit_with_a_bad_key_file_is_refused(tmp_path: Path) -> None:
    bad_key = tmp_path / "bad.key"
    bad_key.write_text("MARKER-not-a-key", encoding="utf-8")
    out = tmp_path / "never.txt"
    assert _cli(_admit_argv(str(bad_key), out)) == 2 and not out.exists()


def test_status_shows_the_contract_state_names_and_reruns_used(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    reserve(ledger, clock, run=RUN)
    reserve(ledger, clock, run=RUN_TWO, kind="rerun")
    assert _cli(["status", "--db", str(ledger._path)]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["states"] == {"reserved": 2}
    assert status["reruns_used"] == 1
