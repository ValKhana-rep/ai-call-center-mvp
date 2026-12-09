"""C-02 and C-07: concurrent booking attempts for the same free slot (use 15:00 on 2026-12-14).

Prepares N independent verified sessions and confirmed proposals for the same ``slot_id``,
snapshots Appointment and Event counts before, releases all N ``booking.book`` calls at a
``threading.Barrier``, and asserts:
- Exactly 1 attempt commits with ``appointment_id`` and ``calendar_event_id``;
- The remaining N - 1 attempts receive a clean conflict (HTTP 409 ``slot_no_longer_available`` or
  ``operation_in_progress``);
- Scoped Appointment and Event counts increase by exactly +1 (no double booking).

Usage::

    python scripts/acceptance/acc_c02_c07.py --run-id c02-run --date 2026-12-14 --time 15:00 --dry-run
"""

from __future__ import annotations

import argparse
import sys
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from acc_client import AcceptanceClient, ContractError, Transport, new_key
from acc_config import ConfigError, Settings, require_synthetic_contact, validate_run_id
from acc_docker import DockerRefused, Runner, default_runner, require_demo_site
from acc_envelope import Envelope, mask_appointment_name
from acc_evidence import LABEL_LIVE, STATUS_FAIL, STATUS_PASS, EvidenceError, EvidenceRecord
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
    load_driver_settings,
    prepare_driver_run,
    slot_id_for_local,
    write_driver_evidence,
)

TIER = "product-host scripted"
ELEMENTS = ("C-02", "C-07")
ROLES = ("trusted_runtime", "receptionist", "readback")


@dataclass
class ConcurrencyOutcome(Outcome):
    slot_id: str = ""
    concurrency: int = 0
    winner_appointment: str = ""
    winner_operation: str = ""
    winner_event: str = ""
    summaries: list[str] = field(default_factory=list)
    counts_summary: str = ""


def plan_lines(contact_ref: str, local_date: str, time_hhmm: str, concurrency: int) -> list[str]:
    slot_id = slot_id_for_local(local_date, time_hhmm)
    return [
        f"C-02 / C-07 concurrent booking race ({concurrency} parallel callers, no network in dry-run)",
        "  before any call: assert_demo_site in the backend container",
        f"  contact_ref: {contact_ref}, date: {local_date}, target slot: {slot_id}",
        f"  1 prepare {concurrency} verified sessions + propose_booking + confirm_booking_choice for {slot_id}",
        "  2 read_counts before (Appointment, Event, open_for_resource)",
        f"  3 barrier-sync {concurrency} parallel {BOOK} calls [receptionist, fresh Idempotency-Key each]",
        "  4 assert: exactly 1 committed (with appointment_id + calendar_event_id); "
        f"{concurrency - 1} rejected with 409 slot_no_longer_available/operation_in_progress",
        "  5 read_counts after -> +1 Appointment (operation & contact+slot), +1 Event, +1 open",
    ]


def _is_clean_conflict(env: Envelope) -> bool:
    return (
        not env.succeeded
        and env.http_status == 409
        and env.code in ("slot_no_longer_available", "operation_in_progress")
    )


def run_concurrency_race(
    client: AcceptanceClient,
    settings: Settings,
    *,
    contact_ref: str,
    local_date: str,
    time_hhmm: str,
    concurrency: int,
    run_id: str,
) -> ConcurrencyOutcome:
    """Execute N parallel booking attempts for the same slot."""
    outcome = ConcurrencyOutcome(
        slot_id=slot_id_for_local(local_date, time_hhmm),
        concurrency=concurrency,
    )
    try:
        _flow(client, settings, outcome, contact_ref, run_id)
    except (RuntimeError, ValueError) as exc:
        detail = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        outcome.check("run completed without a read failure", False, detail)
    return outcome


def _flow(
    client: AcceptanceClient,
    settings: Settings,
    outcome: ConcurrencyOutcome,
    contact_ref: str,
    run_id: str,
) -> None:
    trusted = settings.credential("trusted_runtime")
    receptionist = settings.credential("receptionist")
    readback = settings.credential("readback")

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

    before = read_counts(
        client, readback, operation_id=None, slot_id=outcome.slot_id, contact_ref=contact_ref
    )

    barrier = threading.Barrier(len(prepared))

    def _attempt(item: tuple[str, str, str]) -> Envelope:
        sess, tok, key = item
        barrier.wait(timeout=30.0)
        return client.call(
            BOOK,
            http_method="POST",
            principal=receptionist,
            session_token=sess,
            idempotency_key=key,
            params={"slot_id": outcome.slot_id, "confirmation_token": tok},
        )

    with ThreadPoolExecutor(max_workers=len(prepared)) as pool:
        results = list(pool.map(_attempt, prepared))

    outcome.summaries = [r.summary() for r in results]
    winners = [r for r in results if r.succeeded]
    conflicts = [r for r in results if _is_clean_conflict(r)]

    outcome.check(
        "exactly one concurrent booking succeeds",
        len(winners) == 1,
        f"winners={len(winners)}, summaries={outcome.summaries}",
    )
    outcome.check(
        "all other concurrent bookings receive a clean 409 conflict",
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
    outcome.check("winner carries appointment_id, calendar_event_id, and operation_id", has_ids, win.summary())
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
    counts_ok = (
        after.appointments_for_operation == 1
        and after.appointments_for_contact_slot == before.appointments_for_contact_slot + 1
        and after.events_in_slot == before.events_in_slot + 1
        and after.events_total == before.events_total + 1
        and after.open_for_resource == before.open_for_resource + 1
    )
    outcome.counts_summary = (
        f"op={after.appointments_for_operation}, "
        f"contact_slot={before.appointments_for_contact_slot}->{after.appointments_for_contact_slot}, "
        f"events_slot={before.events_in_slot}->{after.events_in_slot}, "
        f"open={before.open_for_resource}->{after.open_for_resource}"
    )
    outcome.check("counts increased by exactly +1 with no double booking", counts_ok, outcome.counts_summary)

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


def build_records(outcome: ConcurrencyOutcome, evidence_location: str, revision: str) -> list[EvidenceRecord]:
    passed = outcome.passed
    actual = (
        f"concurrency={outcome.concurrency}, slot={outcome.slot_id}, winner={outcome.winner_appointment} "
        f"(op={outcome.winner_operation}), counts=({outcome.counts_summary})"
        if passed
        else "failed checks: " + ", ".join(outcome.failed() or ["incomplete"])
    )
    records = []
    for elem, req in (
        ("C-02", "Concurrent booking requests for same free slot: <=1 succeeds, rest get conflict"),
        ("C-07", "Concurrent booking requests respect pooled capacity with exact +1 record counts"),
    ):
        records.append(
            EvidenceRecord(
                element=elem,
                requirement=req,
                method=f"{outcome.concurrency}-way barrier-synchronized booking.book race",
                tested_revision=revision,
                expected="Exactly 1 committed booking, N-1 409 conflicts, +1 Appointment/+1 Event",
                actual=actual,
                evidence_location=evidence_location,
                limitations="Product-host scripted concurrency race against synthetic demo seed",
                label=LABEL_LIVE,
                tier=TIER,
                status=STATUS_PASS if passed else STATUS_FAIL,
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
    parser.add_argument("--env-file", default=None, help="path to dotenv file (overrides ACC_ENV_FILE)")
    parser.add_argument("--dry-run", action="store_true", help="print the plan; no network, no creds")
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
    try:
        outcome = run_concurrency_race(
            client,
            settings,
            contact_ref=contact,
            local_date=args.date,
            time_hhmm=args.time,
            concurrency=args.concurrency,
            run_id=run_id,
        )
    except (RuntimeError, ValueError, ContractError) as exc:
        print(f"error: run stopped on a read failure: {exc}", file=sys.stderr)
        return 1

    revision = settings.deployed_main_sha or "not recorded (set ACC_DEPLOYED_MAIN_SHA)"
    records = build_records(outcome, str(run_dir / "c02_c07.md"), revision)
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
            "concurrency": outcome.concurrency,
            "winner": outcome.winner_appointment,
            "operation_id": outcome.winner_operation,
            "completed": outcome.completed,
            "status": records[0].status,
            "checks": [c.__dict__ for c in outcome.checks],
        },
        settings=settings,
        outcome=outcome,
        passed=outcome.passed,
    )


if __name__ == "__main__":
    raise SystemExit(main())
