"""S1-3: the durable reservation ledger, the admission hook and the call-duration watchdog.

Hermetic: the SQLite file lives in ``tmp_path``, time is injected, and the job objects are fakes.
"""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from receptionist import guest_token
from receptionist.guest_contract import (
    AGENT_NAME,
    CAMPAIGN_STOP_REPORT_MICROS,
    GLOBAL_MAX_CALL_S,
    ROOM_PREFIX,
    SCENARIO_CAP_MINUTES,
)
from receptionist.guest_ledger import (
    CLAIMED,
    ENDED,
    ORPHANED,
    RELEASED,
    RESERVED,
    Ledger,
    Refused,
    max_model_turns,
    scenario_cost_micros,
    settled_charge,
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
    CAMPAIGN,
    Clock,
    admit,
    body_of,
    endpoint_for,
    ledger_at,
    make_settings,
    post,
)


def reserve(ledger: Ledger, secret: str, clock: Clock, *, max_concurrent: int = 10) -> Any:
    return ledger.reserve(secret, campaign=CAMPAIGN, max_concurrent=max_concurrent, now=clock())


_CAP_SETTERS = {
    "max_calls": "UPDATE campaign SET max_calls = ? WHERE name = ?",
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


# --- settlement arithmetic (integer micro-dollars only) -----------------------------------------


def test_costs_are_integer_micros_and_the_settlement_is_capped() -> None:
    assert isinstance(scenario_cost_micros(6), int)
    # Minutes are the elapsed time rounded up; the cost is the full reservation (contract section
    # 6): elapsed time does not measure the re-billed context or the text output.
    assert settled_charge(61, 170_000) == (2, 170_000)
    assert settled_charge(3600, 170_000) == (60, 170_000)
    assert settled_charge(0, 170_000) == (0, 170_000)


def test_the_reservation_formula_is_the_contract_worst_case() -> None:
    # call-token-api.md section 6: a 10-minute cap is US$1.54 (audio 0.23, context 1.20, text
    # 0.09, Wren 0.02): max_model_turns = min(40, 4 x 10) = 40.
    assert max_model_turns(10) == 40 and max_model_turns(6) == 24
    assert scenario_cost_micros(10) == 1_540_000
    # Six minutes: 24 turns; audio 138,000 + context 720,000 + text 54,000 + Wren 20,000.
    assert scenario_cost_micros(6) == 932_000
    # One minute: 4 turns; audio 23,000 + context 120,000 + text 9,000 + Wren 20,000.
    assert scenario_cost_micros(1) == 172_000
    assert scenario_cost_micros(SCENARIO_CAP_MINUTES["AH-06"]) == 1_540_000


# --- admission: single use, expiry, campaign ---------------------------------------------------


def test_an_admission_is_single_use_and_the_refused_second_use_reserves_nothing(
    tmp_path: Path,
) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    secret = admit(ledger, tmp_path)
    reserve(ledger, secret, clock)
    with pytest.raises(Refused, match=r"^admission_used$"):
        reserve(ledger, secret, clock)
    assert states(ledger) == {RESERVED: 1}


@pytest.mark.parametrize("case", ["expired", "unknown", "wrong_campaign"])
def test_expired_unknown_and_wrong_campaign_admissions_are_refused(
    tmp_path: Path, case: str
) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    if case == "unknown":
        secret = "MARKER-never-issued"
    elif case == "expired":
        secret = admit(ledger, tmp_path)
        clock.advance(3600)
    else:
        ledger.ensure_campaign("other-campaign")
        secret = admit(ledger, tmp_path, campaign="other-campaign")
    with pytest.raises(Refused):
        reserve(ledger, secret, clock)
    assert states(ledger) == {}


def test_the_admission_secret_is_stored_as_a_hash_only(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    secret = admit(ledger, tmp_path)
    conn = sqlite3.connect(ledger._path)
    try:
        stored = [row[0] for row in conn.execute("SELECT secret_hash FROM admission")]
    finally:
        conn.close()
    assert stored and all(len(value) == 64 for value in stored)
    assert secret not in stored


# --- caps: refusal at each boundary, and a refused request reserves nothing --------------------


def test_the_calls_cap_refuses_the_next_call_at_the_exact_limit(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    set_campaign(ledger, max_calls=2)
    for index in range(2):
        reserve(ledger, admit(ledger, tmp_path, run=f"run-{index}", name=f"a{index}.txt"), clock)
    with pytest.raises(Refused, match=r"^cap_calls$"):
        reserve(ledger, admit(ledger, tmp_path, run="run-9", name="a9.txt"), clock)
    assert states(ledger) == {RESERVED: 2}


def test_the_per_run_cap_refuses_the_ninth_call_of_one_run(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    # Nine 6-minute reservations (932,000 each) would pass the default stop line: widen it so the
    # per-run cap, not the dollar line, is what refuses the ninth.
    set_campaign(ledger, stop_report_micros=10_000_000, hard_cap_micros=10_000_000)
    for index in range(8):
        reserve(ledger, admit(ledger, tmp_path, run="one", name=f"r{index}.txt"), clock)
    with pytest.raises(Refused, match=r"^cap_calls_per_run$"):
        reserve(ledger, admit(ledger, tmp_path, run="one", name="r8.txt"), clock)
    # Another run is not affected.
    reserve(ledger, admit(ledger, tmp_path, run="two", name="r9.txt"), clock)


def test_the_minutes_cap_refuses_at_the_exact_limit(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    set_campaign(ledger, max_minutes=20)  # two AH-06 calls (10 minutes each) fit exactly
    reserve(ledger, admit(ledger, tmp_path, scenario="AH-06", run="a", name="m1.txt"), clock)
    reserve(ledger, admit(ledger, tmp_path, scenario="AH-06", run="b", name="m2.txt"), clock)
    with pytest.raises(Refused, match=r"^cap_minutes$"):
        reserve(ledger, admit(ledger, tmp_path, scenario="AH-01", run="c", name="m3.txt"), clock)


def test_the_cost_cap_refuses_at_the_exact_stop_line(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    one_call = scenario_cost_micros(SCENARIO_CAP_MINUTES["AH-01"])
    set_campaign(ledger, stop_report_micros=2 * one_call, hard_cap_micros=10_000_000)
    reserve(ledger, admit(ledger, tmp_path, run="a", name="c1.txt"), clock)
    reserve(ledger, admit(ledger, tmp_path, run="b", name="c2.txt"), clock)  # exactly at the line
    # Settled-or-reserved spend has reached the stop line: admissions stop (budget_stop).
    with pytest.raises(Refused, match=r"^cap_stop$"):
        reserve(ledger, admit(ledger, tmp_path, run="c", name="c3.txt"), clock)


def test_r11_a_reservation_beyond_the_remaining_dollars_is_refused(tmp_path: Path) -> None:
    # R11: the audio term alone fits the remainder, the full five-term reservation does not.
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    set_campaign(ledger, stop_report_micros=1_000_000, hard_cap_micros=10_000_000)
    ten_minutes = SCENARIO_CAP_MINUTES["AH-06"]
    audio_only = ten_minutes * 23_000
    assert audio_only <= 1_000_000 < scenario_cost_micros(ten_minutes)
    with pytest.raises(Refused, match=r"^cap_cost$"):
        reserve(ledger, admit(ledger, tmp_path, scenario="AH-06", name="r11.txt"), clock)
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
    set_campaign(ledger, max_calls=1)
    first = admit(ledger, tmp_path, run="a", name="x1.txt")
    reserve(ledger, first, clock)
    later = admit(ledger, tmp_path, run="b", name="x2.txt")
    with pytest.raises(Refused):
        reserve(ledger, later, clock)
    set_campaign(ledger, max_calls=2)
    reserve(ledger, later, clock)  # not consumed by the refusal
    assert states(ledger) == {RESERVED: 2}


def test_reservation_ids_and_rooms_are_random_and_bound(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    first = reserve(ledger, admit(ledger, tmp_path, run="a", name="u1.txt"), clock)
    second = reserve(ledger, admit(ledger, tmp_path, run="b", name="u2.txt"), clock)
    assert first.id != second.id and is_ulid(first.id) and is_ulid(second.id)
    assert first.room == ROOM_PREFIX + first.id
    identity_id = first.identity[len("guest-") :]
    assert first.identity.startswith("guest-") and is_ulid(identity_id)
    assert identity_id != first.id and is_ulid(second.identity[len("guest-") :])
    assert first.claim_deadline == clock.now + 120 + 60  # TTL + 60 s (call-token-api.md 6)


# --- concurrency: the cap holds under two racing threads ---------------------------------------


def test_the_concurrency_cap_refuses_while_a_reservation_is_active(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    reserve(ledger, admit(ledger, tmp_path, run="a", name="k1.txt"), clock, max_concurrent=1)
    with pytest.raises(Refused, match=r"^concurrency$"):
        reserve(ledger, admit(ledger, tmp_path, run="b", name="k2.txt"), clock, max_concurrent=1)


def test_two_racing_threads_cannot_both_pass_a_concurrency_cap_of_one(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    secrets = [admit(ledger, tmp_path, run=f"r{i}", name=f"t{i}.txt") for i in range(2)]

    def attempt(secret: str) -> str:
        try:
            reserve(ledger, secret, clock, max_concurrent=1)
            return "ok"
        except Refused as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = sorted(pool.map(attempt, secrets))
    assert outcomes == ["concurrency", "ok"]
    assert states(ledger) == {RESERVED: 1}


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


async def test_a_matching_reserved_job_is_claimed_and_accepted(active_endpoint: Any) -> None:
    clock, ledger, tmp_path = active_endpoint
    reservation = reserve(ledger, admit(ledger, tmp_path, name="j1.txt"), clock)
    request = FakeRequest(FakeJob(metadata_for(reservation.id)), FakeRoom(reservation.room))
    await admit_job(request)  # type: ignore[arg-type]
    assert request.accepted and request.rejected == []
    assert states(ledger) == {CLAIMED: 1}


async def test_a_duplicate_dispatch_is_rejected_with_terminate(active_endpoint: Any) -> None:
    clock, ledger, tmp_path = active_endpoint
    reservation = reserve(ledger, admit(ledger, tmp_path, name="j2.txt"), clock)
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
    clock, ledger, tmp_path = active_endpoint
    reservation = reserve(ledger, admit(ledger, tmp_path, name=f"bad-{case}.txt"), clock)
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
    clock, ledger, tmp_path = active_endpoint
    reservation = reserve(ledger, admit(ledger, tmp_path, name="late.txt"), clock)
    clock.advance(181)  # past TTL + 60 s claim grace
    request = FakeRequest(FakeJob(metadata_for(reservation.id)), FakeRoom(reservation.room))
    await admit_job(request)  # type: ignore[arg-type]
    assert request.rejected == [True]
    assert states(ledger) == {RESERVED: 1}


def test_job_metadata_is_strict_and_carries_references_only() -> None:
    good = "a" * 26
    ctx = "ctx-" + "B" * 22
    parsed = guest_job_from_metadata(
        json.dumps({"v": 1, "reservation": "res-" + good, "ctx": ctx})
    )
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


def test_reconcile_releases_expired_reservations_and_orphans_claimed_ones(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    reserve(ledger, admit(ledger, tmp_path, run="e", name="rc1.txt"), clock)
    clock.advance(200)
    counts = ledger.reconcile(now=clock(), startup=False)
    assert counts["released"] == 1 and counts["orphaned"] == 0
    assert states(ledger) == {RELEASED: 1}

    clock2 = Clock(clock() + 1)
    claimed = reserve(ledger, admit(ledger, tmp_path, run="c", name="rc2.txt"), clock2)
    assert ledger.claim(
        claimed.id, room=claimed.room, agent_name=AGENT_NAME, job_id="j", now=clock2()
    )

    # Worker restart: the claimed call was billable and never settled.
    counts = ledger.reconcile(now=clock2(), startup=True)
    assert counts["orphaned"] == 1
    status = ledger.status(CAMPAIGN)
    assert status["halted"] is True and status["halt_reason"] == "orphaned"
    with pytest.raises(Refused, match=r"^campaign_halted$"):
        reserve(ledger, admit(ledger, tmp_path, run="d", name="rc3.txt"), clock2)

    assert ledger.clear_orphan(claimed.id, minutes=1, cost_micros=45_000, now=clock2())
    status = ledger.status(CAMPAIGN)
    assert status["halted"] is False
    reserve(ledger, admit(ledger, tmp_path, run="d", name="rc4.txt"), clock2)


async def test_mints_are_refused_while_an_orphan_is_outstanding(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    secret = admit(ledger, tmp_path, name="orph.txt")
    claimed = reserve(ledger, admit(ledger, tmp_path, run="o", name="orph0.txt"), clock)
    ledger.claim(claimed.id, room=claimed.room, agent_name=AGENT_NAME, job_id="j", now=clock())
    ledger.reconcile(now=clock(), startup=True)
    endpoint = endpoint_for(ledger, clock)
    response = await endpoint.handle(post(body_of(secret)))
    assert response.status == 503  # reconciliation_pending: fail closed
    assert states(ledger)[ORPHANED] == 1


def test_a_reservation_inside_its_window_is_ambiguous_after_a_restart(tmp_path: Path) -> None:
    # call-token-api.md section 6: a reserved row found at worker start, still inside its window,
    # may have reached a room the worker cannot see: it is orphaned and mints fail closed.
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    reserve(ledger, admit(ledger, tmp_path, run="w", name="amb.txt"), clock)
    counts = ledger.reconcile(now=clock(), startup=True)
    assert counts == {"released": 0, "orphaned": 1}
    assert states(ledger) == {ORPHANED: 1}
    assert ledger.status(CAMPAIGN)["halted"] is True


# --- settlement ---------------------------------------------------------------------------------


def test_finalize_is_idempotent_and_never_bills_more_than_the_reservation(tmp_path: Path) -> None:
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    reservation = reserve(ledger, admit(ledger, tmp_path, name="f1.txt"), clock)
    assert ledger.finalize(reservation.id, now=clock()) is False  # RESERVED: not settled
    assert ledger.claim(
        reservation.id, room=reservation.room, agent_name=AGENT_NAME, job_id="j", now=clock()
    )
    assert ledger.finalize(reservation.id, now=clock.now + 61) is True
    assert ledger.finalize(reservation.id, now=clock.now + 9999) is True  # idempotent
    status = ledger.status(CAMPAIGN)
    assert status["states"] == {ENDED: 1}
    assert status["minutes_committed_or_reserved"] == 2
    assert status["cost_micros_committed_or_reserved"] == reservation.reserved_cost_micros


def test_finalize_settles_the_full_reservation_for_a_short_call(tmp_path: Path) -> None:
    # A 5-minute call on a 10-minute scenario: the settled cost is the reservation, not audio only,
    # so the campaign spend is not understated (contract section 6).
    clock = Clock()
    ledger = ledger_at(tmp_path, clock)
    secret = admit(ledger, tmp_path, scenario="AH-06", name="f2.txt")
    reservation = reserve(ledger, secret, clock)
    ledger.claim(
        reservation.id, room=reservation.room, agent_name=AGENT_NAME, job_id="j", now=clock()
    )
    ledger.finalize(reservation.id, now=clock.now + 5 * 60)
    status = ledger.status(CAMPAIGN)
    cost = status["cost_micros_committed_or_reserved"]
    assert status["minutes_committed_or_reserved"] == 5
    assert cost == reservation.reserved_cost_micros == 1_540_000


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


async def test_the_global_maximum_wins_over_a_longer_scenario_cap(
    active_endpoint: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock, ledger, tmp_path = active_endpoint
    reservation = reserve(ledger, admit(ledger, tmp_path, scenario="AH-06", name="g1.txt"), clock)
    assert await guest_call_limit_s(reservation.id) == 600.0  # scenario cap 10 min, below 900 s
    monkeypatch.setattr(guest_token, "GLOBAL_MAX_CALL_S", 300)
    assert await guest_call_limit_s(reservation.id) == 300.0
    assert GLOBAL_MAX_CALL_S == 900  # the production constant is untouched by the test


def test_scenario_caps_match_the_campaign_table() -> None:
    assert SCENARIO_CAP_MINUTES == {
        "AH-01": 6,
        "AH-02": 7,
        "AH-03": 7,
        "AH-04": 8,
        "AH-05": 9,
        "AH-06": 10,
        "AH-07": 10,
        "AH-08": 6,
        "CANARY": 1,
    }
