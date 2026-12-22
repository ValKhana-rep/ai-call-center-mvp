"""C-02 and C-07: concurrent booking attempts for the same free slot (use 15:00 on 2026-12-14).

Pool capacity is 1 in the demo seed (``seed/03_appointment_booking_settings.json``), so this
combined run covers both C-02 (concurrent same-slot race) and C-07 (pooled capacity == 1 =>
exactly one winner).

Prepares N independent verified sessions and confirmed proposals for the same ``slot_id``,
snapshots slot-scoped Appointment and Event counts before, releases all N ``booking.book`` calls at
a ``threading.Barrier``, captures per-request send/receive timestamps, and asserts:
- Client request windows overlapped (otherwise INDETERMINATE, never PASS);
- Exactly 1 attempt commits with ``appointment_id``, ``calendar_event_id``, and ``operation_id``;
- The remaining N - 1 attempts receive HTTP 409 ``slot_no_longer_available`` (no other 4xx);
- Run-scoped and slot-scoped counts increase by exactly +1 (no double booking).

Usage::

    python scripts/acceptance/acc_c02_c07.py --run-id c02-run --date 2026-12-14 --time 15:00 \\
        --dry-run
"""

from __future__ import annotations

import argparse
import datetime
import sys
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from acc_booking_config import SOURCE_NONE, SettingsUnavailable, read_booking_config
from acc_client import AcceptanceClient, Transport, new_key
from acc_config import ConfigError, Settings, require_synthetic_contact, validate_run_id
from acc_docker import DockerRefused, Runner, default_runner, require_demo_site
from acc_envelope import Envelope, mask_appointment_name
from acc_evidence import (
    LABEL_LIVE,
    STATUS_FAIL,
    STATUS_PARTIAL,
    STATUS_PASS,
    EvidenceError,
    EvidenceRecord,
)
from acc_flow import (
    BOOK,
    DEFAULT_CONTACT,
    Outcome,
    appointment_links,
    confirm,
    propose,
    read_counts,
    row,
    verified_session,
)
from acc_gate_a import (
    aggregate_status,
    load_driver_settings,
    prepare_driver_run,
    record_crash,
    run_then_write,
    scheduled_time_for_slot,
    slot_id_for_local,
    windows_overlap,
    write_driver_evidence,
)

TIER = "product-host scripted"
ROLES = ("trusted_runtime", "receptionist", "readback", "test_inbox")


@dataclass
class ConcurrencyOutcome(Outcome):
    slot_id: str = ""
    time_hhmm: str = ""
    concurrency: int = 0
    pool_capacity: int | None = None
    capacity_unknown: bool = False
    indeterminate_reason: str = ""
    open_before: int = 0
    winner_appointment: str = ""
    winner_operation: str = ""
    winner_event: str = ""
    overlap_observed: bool = False
    request_windows: list[tuple[float, float]] = field(default_factory=list)
    summaries: list[str] = field(default_factory=list)
    counts_summary: str = ""
    settings_source: str = SOURCE_NONE


def plan_lines(contact_ref: str, local_date: str, time_hhmm: str, concurrency: int) -> list[str]:
    slot_id = slot_id_for_local(local_date, time_hhmm)
    return [
        f"C-02 / C-07 concurrent booking race ({concurrency} parallel callers, no network)",
        "  before any call: assert_demo_site in the backend container",
        f"  contact_ref: {contact_ref}, date: {local_date}, target slot: {slot_id}",
        f"  1 prepare {concurrency} verified sessions + propose + confirm for {slot_id}",
        "  2 read slot-scoped counts before (Appointment, Event, Open at slot)",
        f"  3 barrier-sync {concurrency} parallel {BOOK} calls + capture send/recv timestamps",
        "  4 assert: request windows overlapped; exactly 1 committed; "
        f"{concurrency - 1} rejected with 409 slot_no_longer_available",
        "  5 read slot-scoped counts after -> +1 Appointment (op & slot), +1 Event in slot",
    ]


def _is_clean_conflict(env: Envelope) -> bool:
    return not env.succeeded and env.http_status == 409 and env.code == "slot_no_longer_available"


def _overlap_filters(slot_dt: str, duration: int) -> list[list[object]]:
    """ERPNext ``count_overlapping_appointments`` as list filters (before and after the race)."""
    start = datetime.datetime.fromisoformat(slot_dt)
    delta = datetime.timedelta(minutes=duration)
    return [
        ["scheduled_time", ">", (start - delta).strftime("%Y-%m-%d %H:%M:%S")],
        ["scheduled_time", "<", (start + delta).strftime("%Y-%m-%d %H:%M:%S")],
        ["status", "not in", ["Closed", "Unverified"]],
    ]


def run_concurrency_race(
    client: AcceptanceClient,
    settings: Settings,
    *,
    contact_ref: str,
    local_date: str,
    time_hhmm: str,
    concurrency: int,
    run_id: str,
    runner: Runner | None = None,
    outcome: ConcurrencyOutcome | None = None,
) -> ConcurrencyOutcome:
    """Execute N parallel booking attempts for the same slot."""
    outcome = outcome or ConcurrencyOutcome(
        slot_id=slot_id_for_local(local_date, time_hhmm),
        time_hhmm=time_hhmm,
        concurrency=concurrency,
    )
    try:
        _flow(client, settings, outcome, contact_ref, run_id, runner)
    except Exception as exc:
        record_crash(outcome, exc)
    return outcome


def _flow(
    client: AcceptanceClient,
    settings: Settings,
    outcome: ConcurrencyOutcome,
    contact_ref: str,
    run_id: str,
    runner: Runner | None,
) -> None:
    trusted = settings.credential("trusted_runtime")
    receptionist = settings.credential("receptionist")
    readback = settings.credential("readback")

    try:
        config = read_booking_config(client, readback, settings, runner)
    except SettingsUnavailable as exc:
        outcome.indeterminate_reason = f"INDETERMINATE: {exc}"
        outcome.check("Appointment Booking Settings readable", False, outcome.indeterminate_reason)
        return
    outcome.settings_source = config.source
    booking_cfg = config.settings
    raw_agents = booking_cfg.get("number_of_agents")
    if raw_agents is None or raw_agents == "":
        outcome.pool_capacity = None
        outcome.capacity_unknown = True
        outcome.indeterminate_reason = "INDETERMINATE: capacity unknown (number_of_agents missing)"
        outcome.check(
            "pool capacity (number_of_agents) readable for C-07",
            False,
            outcome.indeterminate_reason,
        )
        return
    outcome.pool_capacity = int(raw_agents)
    pool_ok = outcome.pool_capacity == 1
    outcome.check(
        "pool capacity (number_of_agents) == 1 for C-07",
        pool_ok,
        f"number_of_agents={outcome.pool_capacity}",
    )

    duration = int(booking_cfg.get("appointment_duration") or 0)
    if duration <= 0:
        outcome.indeterminate_reason = (
            f"INDETERMINATE: appointment_duration missing or invalid ({duration!r})"
        )
        outcome.check(
            "appointment_duration > 0 for overlap precondition",
            False,
            outcome.indeterminate_reason,
        )
        return

    slot_dt = scheduled_time_for_slot(outcome.slot_id)
    overlap_filters = _overlap_filters(slot_dt, duration)
    before = read_counts(
        client, readback, operation_id=None, slot_id=outcome.slot_id, contact_ref=contact_ref
    )
    open_before = client.get_count("Appointment", overlap_filters, readback)
    outcome.open_before = open_before
    if open_before != 0:
        outcome.indeterminate_reason = (
            f"INDETERMINATE: target slot {outcome.slot_id} has {open_before} "
            f"overlapping Open appointment(s) within {duration} minutes"
        )
    if not outcome.check(
        "target slot is free before the race (no overlapping Open appointments)",
        open_before == 0,
        f"open_before={open_before}",
    ):
        return

    prepared: list[tuple[str, str, str]] = []
    for idx in range(outcome.concurrency):
        session_token = verified_session(
            client, settings, outcome, contact_ref=contact_ref, ref=f"acc-c02-c07-{run_id}-{idx}"
        )
        if session_token is None:
            return
        proposal = propose(client, receptionist, outcome, session_token, outcome.slot_id)
        if proposal is None:
            return
        if not confirm(client, trusted, outcome, session_token, proposal.confirmation_token):
            return
        key = new_key()
        outcome.hold(key)
        prepared.append((session_token, proposal.confirmation_token, key))

    barrier = threading.Barrier(len(prepared))

    def _attempt(item: tuple[str, str, str]) -> tuple[Envelope, float, float]:
        sess, tok, key = item
        barrier.wait(timeout=30.0)
        t_send = time.perf_counter()
        env = client.call(
            BOOK,
            http_method="POST",
            principal=receptionist,
            session_token=sess,
            idempotency_key=key,
            params={"slot_id": outcome.slot_id, "confirmation_token": tok},
        )
        t_recv = time.perf_counter()
        outcome.note_created(
            env.data.get("appointment_id"), env.data.get("calendar_event_id"), outcome.slot_id
        )
        return env, t_send, t_recv

    with ThreadPoolExecutor(max_workers=len(prepared)) as pool:
        timed_results = list(pool.map(_attempt, prepared))

    results = [r for r, _, _ in timed_results]
    windows = [(s, e) for _, s, e in timed_results]
    outcome.request_windows = windows
    outcome.overlap_observed = windows_overlap(windows)
    outcome.check(
        "client request windows overlapped",
        outcome.overlap_observed,
        f"overlap={outcome.overlap_observed}, count={len(windows)}",
    )

    outcome.summaries = [r.summary() for r in results]
    winners = [r for r in results if r.succeeded]
    conflicts = [r for r in results if _is_clean_conflict(r)]

    outcome.check(
        "exactly one concurrent booking succeeds",
        len(winners) == 1,
        f"winners={len(winners)}, summaries={outcome.summaries}",
    )
    outcome.check(
        "all other concurrent bookings receive 409 slot_no_longer_available",
        len(conflicts) == outcome.concurrency - 1,
        f"conflicts={len(conflicts)}/{outcome.concurrency - 1}",
    )
    if len(winners) != 1:
        return

    win = winners[0]
    apmt_id = win.data.get("appointment_id")
    event_id = win.data.get("calendar_event_id")
    op_id = win.operation_id
    has_ids = (
        isinstance(apmt_id, str)
        and bool(apmt_id)
        and isinstance(event_id, str)
        and bool(event_id)
        and isinstance(op_id, str)
        and bool(op_id)
    )
    outcome.check(
        "winner carries appointment_id, calendar_event_id, and operation_id",
        has_ids,
        win.summary(),
    )
    if not has_ids:
        return

    outcome.winner_appointment = mask_appointment_name(str(apmt_id))
    outcome.winner_operation = str(op_id)
    outcome.winner_event = str(event_id)

    after = read_counts(
        client,
        readback,
        operation_id=outcome.winner_operation,
        slot_id=outcome.slot_id,
        contact_ref=contact_ref,
    )
    open_after = client.get_count("Appointment", overlap_filters, readback)
    counts_ok = (
        after.appointments_for_operation == 1
        and after.appointments_for_contact_slot == before.appointments_for_contact_slot + 1
        and after.events_in_slot == before.events_in_slot + 1
        and open_after == 1
    )
    outcome.counts_summary = (
        f"op={after.appointments_for_operation}, "
        f"contact_slot={before.appointments_for_contact_slot}->"
        f"{after.appointments_for_contact_slot}, "
        f"events_slot={before.events_in_slot}->{after.events_in_slot}, "
        f"open_overlap={open_before}->{open_after}"
    )
    outcome.check(
        "slot-scoped and run-scoped counts increased by +1 with no double booking",
        counts_ok,
        outcome.counts_summary,
    )

    persisted = row(
        client, readback, "Appointment", str(apmt_id), ("ai_operation", "calendar_event", "status")
    )
    linked, link_detail = (
        appointment_links(
            persisted, operation_id=outcome.winner_operation, event_id=outcome.winner_event
        )
        if persisted is not None
        else (False, "appointment read-back returned None")
    )
    outcome.check("winner Appointment links to Event and operation_id", linked, link_detail)
    outcome.completed = True


def build_records(
    outcome: ConcurrencyOutcome, evidence_location: str, revision: str
) -> list[EvidenceRecord]:
    time_label = outcome.time_hhmm or "15:00"
    passed = outcome.passed
    non_overlap_only = (
        outcome.completed
        and not outcome.overlap_observed
        and outcome.failed() == ["client request windows overlapped"]
    )
    if outcome.indeterminate_reason:
        status = STATUS_PARTIAL
        missing: tuple[str, ...] = (outcome.indeterminate_reason,)
    elif passed:
        status = STATUS_PASS
        missing = ()
    elif non_overlap_only:
        status = STATUS_PARTIAL
        missing = ("INDETERMINATE: client request windows did not overlap",)
    else:
        status = STATUS_FAIL
        missing = ()

    actual = (
        f"concurrency={outcome.concurrency}, slot={outcome.slot_id}, "
        f"winner={outcome.winner_appointment} (op={outcome.winner_operation}), "
        f"overlap={outcome.overlap_observed}, counts=({outcome.counts_summary})"
        if passed
        else "failed checks: " + ", ".join(outcome.failed() or ["incomplete"])
    )
    limitations = (
        "Product-host scripted concurrency race against synthetic demo seed (C-07 covered by "
        f"this combined {time_label} run at pool capacity 1); client barriers and send/receive "
        "timestamps show client-side request window overlap only and cannot prove server-side "
        f"execution overlap; booking settings source: {outcome.settings_source}"
    )
    records = []
    for elem, req in (
        ("C-02", "Concurrent booking requests for same free slot: <=1 succeeds, rest get 409"),
        (
            "C-07",
            "Concurrent booking requests respect pool capacity 1 "
            f"(covered by combined {time_label} run)",
        ),
    ):
        elem_status = status
        elem_missing = missing
        if outcome.indeterminate_reason or outcome.crash:
            pass
        elif elem == "C-07" and outcome.pool_capacity != 1:
            elem_status = STATUS_PARTIAL
            elem_missing = (
                f"INDETERMINATE: pool capacity number_of_agents={outcome.pool_capacity!r} != 1",
            )
        elif elem == "C-02" and outcome.pool_capacity != 1:
            c02_failed = [
                c.name
                for c in outcome.checks
                if not c.passed and c.name != "pool capacity (number_of_agents) == 1 for C-07"
            ]
            if outcome.completed and not c02_failed:
                elem_status = STATUS_PASS
                elem_missing = ()
        records.append(
            EvidenceRecord(
                element=elem,
                requirement=req,
                method=(
                    f"{outcome.concurrency}-way barrier-synchronized booking.book race on "
                    f"{time_label}"
                ),
                tested_revision=revision,
                expected=(
                    "Overlapping client windows; 1 committed booking, N-1 409 "
                    "slot_no_longer_available, +1 slot-scoped Appointment/+1 Event"
                ),
                actual=actual,
                evidence_location=evidence_location,
                limitations=limitations,
                label=LABEL_LIVE,
                tier=TIER,
                status=elem_status,
                missing=elem_missing,
            )
        )
    return records


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: Transport | None = None,
    runner: Runner | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="C-02 / C-07 concurrent booking race driver.")
    parser.add_argument("--run-id", required=True, help="run namespace, e.g. gateA-c02-1")
    parser.add_argument("--date", default="2026-12-14", help="local date YYYY-MM-DD")
    parser.add_argument("--time", default="15:00", help="free slot local time HH:MM")
    parser.add_argument("--concurrency", type=int, default=4, help="parallel callers (>= 2)")
    parser.add_argument("--contact", default=DEFAULT_CONTACT, help="synthetic contact reference")
    parser.add_argument("--base-url", default=None, help="override ACC_BASE_URL")
    parser.add_argument(
        "--env-file", default=None, help="path to dotenv file (overrides ACC_ENV_FILE)"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the plan; no network, no creds"
    )
    args = parser.parse_args(argv)

    try:
        run_id = validate_run_id(args.run_id)
        contact = require_synthetic_contact(args.contact)
        slot_id_for_local(args.date, args.time)
    except (ConfigError, EvidenceError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.concurrency < 2:
        print("error: --concurrency must be >= 2", file=sys.stderr)
        return 2

    if args.dry_run:
        print("\n".join(plan_lines(contact, args.date, args.time, args.concurrency)))
        return 0

    try:
        settings = load_driver_settings(ROLES, base_url=args.base_url, env_file=args.env_file)
        run_dir = prepare_driver_run(settings, run_id, ("c02_c07.md", "c02_c07.records.json"))
        require_demo_site(runner or default_runner, settings)
    except (ConfigError, EvidenceError, DockerRefused, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    client = AcceptanceClient(settings.base_url, transport=transport)
    outcome = ConcurrencyOutcome(
        slot_id=slot_id_for_local(args.date, args.time),
        time_hhmm=args.time,
        concurrency=args.concurrency,
    )

    def _write() -> int:
        revision = settings.deployed_main_sha or "not recorded (set ACC_DEPLOYED_MAIN_SHA)"
        records = build_records(outcome, str(run_dir / "c02_c07.md"), revision)
        agg_passed, agg_status = aggregate_status(records)
        return write_driver_evidence(
            run_dir=run_dir,
            run_id=run_id,
            title=f"C-02 / C-07 run {run_id}",
            md_name="c02_c07.md",
            json_name="c02_c07.records.json",
            records=records,
            extra_json={
                "run_id": run_id,
                "slot_id": outcome.slot_id,
                "settings_source": outcome.settings_source,
                "concurrency": outcome.concurrency,
                "pool_capacity": outcome.pool_capacity,
                "open_before": outcome.open_before,
                "overlap_observed": outcome.overlap_observed,
                "request_windows": [
                    {"request": idx, "send": send, "recv": recv}
                    for idx, (send, recv) in enumerate(outcome.request_windows)
                ],
                "winner": outcome.winner_appointment,
                "operation_id": outcome.winner_operation,
                "completed": outcome.completed,
                "status": agg_status,
                "checks": [c.__dict__ for c in outcome.checks],
            },
            settings=settings,
            outcome=outcome,
            passed=bool(outcome.passed and agg_passed),
        )

    return run_then_write(
        outcome,
        lambda: run_concurrency_race(
            client,
            settings,
            contact_ref=contact,
            local_date=args.date,
            time_hhmm=args.time,
            concurrency=args.concurrency,
            run_id=run_id,
            runner=runner or default_runner,
            outcome=outcome,
        ),
        _write,
    )


if __name__ == "__main__":
    raise SystemExit(main())
