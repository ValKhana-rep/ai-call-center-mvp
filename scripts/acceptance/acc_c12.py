"""C-12: staff-leg race (staff reschedule racing an AI confirmation on the same slot).

Flow:
1. Book a synthetic appointment A1 at ``--source-time`` (default ``11:00``) so staff has an open
   appointment to reschedule.
2. Prepare an AI booking proposal + confirmation for ``--target-time`` (default ``11:30``).
3. Snapshot Appointment and Event counts for ``target_slot``.
4. Release both legs simultaneously at a ``threading.Barrier(2)``:
   - Staff leg: ``PUT /api/resource/Appointment/<A1>`` with ``scheduled_time`` = ``target_slot``.
   - AI leg: ``POST /api/method/ai_call_center.api.booking.book`` with ``target_slot`` and
     ``confirmation_token``.
5. Assert:
   - Exactly one leg wins (``staff_won ^ ai_won``);
   - The losing leg receives a clean conflict/refusal (not 5xx, not transport error);
   - Counts at ``target_slot`` show at most +1 open Appointment / +1 Event (no double booking).

Usage::

    python scripts/acceptance/acc_c12.py --run-id c12-run --date 2026-12-14 --dry-run
"""

from __future__ import annotations

import argparse
import sys
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from acc_client import AcceptanceClient, ContractError, Transport, new_key
from acc_config import ConfigError, Settings, require_synthetic_contact, validate_run_id
from acc_docker import DockerRefused, Runner, default_runner, require_demo_site
from acc_envelope import Envelope, mask_appointment_name
from acc_evidence import LABEL_LIVE, STATUS_FAIL, STATUS_PASS, EvidenceError, EvidenceRecord
from acc_flow import (
    BOOK,
    DEFAULT_CONTACT,
    Outcome,
    confirm,
    propose,
    read_counts,
    verified_session,
)
from acc_gate_a import (
    book_slot_for_setup,
    load_driver_settings,
    prepare_driver_run,
    scheduled_time_for_slot,
    slot_id_for_local,
    write_driver_evidence,
)

TIER = "product-host scripted"
ELEMENT = "C-12"
ROLES = ("trusted_runtime", "receptionist", "readback", "staff")


@dataclass
class StaffRaceOutcome(Outcome):
    source_slot_id: str = ""
    target_slot_id: str = ""
    winner: str = ""
    staff_http: int = 0
    ai_summary: str = ""
    counts_summary: str = ""


def plan_lines(
    contact_ref: str, local_date: str, source_hhmm: str, target_hhmm: str
) -> list[str]:
    s_slot = slot_id_for_local(local_date, source_hhmm)
    t_slot = slot_id_for_local(local_date, target_hhmm)
    return [
        "C-12 staff-leg vs AI-leg race on the same slot (no network in dry-run)",
        "  before any call: assert_demo_site in the backend container",
        f"  contact_ref: {contact_ref}, source slot: {s_slot}, contended target slot: {t_slot}",
        f"  1 setup: book synthetic Appointment A1 at {s_slot}",
        f"  2 setup: verified session + propose_booking + confirm_booking_choice for {t_slot}",
        "  3 read_counts before for target slot",
        f"  4 barrier-sync 2 legs: staff PUT Appointment/<A1> -> {t_slot} vs AI booking.book -> {t_slot}",
        "  5 assert: exactly 1 winner, clean conflict for loser, no double booking in readback counts",
    ]


def run_staff_race(
    client: AcceptanceClient,
    settings: Settings,
    *,
    contact_ref: str,
    local_date: str,
    source_hhmm: str,
    target_hhmm: str,
    run_id: str,
) -> StaffRaceOutcome:
    """Execute the C-12 staff reschedule vs AI booking race."""
    outcome = StaffRaceOutcome(
        source_slot_id=slot_id_for_local(local_date, source_hhmm),
        target_slot_id=slot_id_for_local(local_date, target_hhmm),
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
    outcome: StaffRaceOutcome,
    contact_ref: str,
    run_id: str,
) -> None:
    trusted = settings.credential("trusted_runtime")
    receptionist = settings.credential("receptionist")
    readback = settings.credential("readback")
    staff = settings.credential("staff")

    setup = book_slot_for_setup(
        client,
        settings,
        outcome,
        contact_ref=contact_ref,
        slot_id=outcome.source_slot_id,
        ref=f"acc-c12-src-{run_id}",
    )
    if setup is None:
        return
    staff_apmt_id, _, _ = setup

    ai_session = verified_session(
        client, settings, outcome, contact_ref=contact_ref, ref=f"acc-c12-ai-{run_id}"
    )
    if ai_session is None:
        return
    proposal = propose(client, receptionist, outcome, ai_session, outcome.target_slot_id)
    if proposal is None:
        return
    if not confirm(client, trusted, outcome, ai_session, proposal.confirmation_token):
        return
    book_key = new_key()
    outcome.hold(book_key)

    before = read_counts(
        client, readback, operation_id=None, slot_id=outcome.target_slot_id, contact_ref=contact_ref
    )

    target_dt = scheduled_time_for_slot(outcome.target_slot_id)
    barrier = threading.Barrier(2)

    def _staff_leg() -> tuple[int, str]:
        barrier.wait(timeout=30.0)
        return client.put_native(
            f"/api/resource/Appointment/{staff_apmt_id}",
            {"scheduled_time": target_dt},
            staff,
        )

    def _ai_leg() -> Envelope:
        barrier.wait(timeout=30.0)
        return client.call(
            BOOK,
            http_method="POST",
            principal=receptionist,
            session_token=ai_session,
            idempotency_key=book_key,
            params={"slot_id": outcome.target_slot_id, "confirmation_token": proposal.confirmation_token},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        staff_fut = pool.submit(_staff_leg)
        ai_fut = pool.submit(_ai_leg)
        staff_http, _ = staff_fut.result()
        ai_env = ai_fut.result()

    outcome.staff_http = staff_http
    outcome.ai_summary = ai_env.summary()
    staff_won = staff_http == 200
    ai_won = ai_env.succeeded

    outcome.check(
        "exactly one leg wins the race",
        staff_won != ai_won,
        f"staff_http={staff_http}, ai={outcome.ai_summary}",
    )
    if staff_won and not ai_won:
        outcome.winner = f"staff ({mask_appointment_name(staff_apmt_id)})"
        ai_clean_conflict = (
            ai_env.http_status == 409
            and ai_env.code in ("slot_no_longer_available", "operation_in_progress")
        )
        outcome.check("losing AI leg received a clean 409 conflict", ai_clean_conflict, outcome.ai_summary)
    elif ai_won and not staff_won:
        apmt = ai_env.data.get("appointment_id")
        outcome.winner = f"ai ({mask_appointment_name(str(apmt or ''))})"
        staff_clean_refusal = staff_http in (400, 409, 417)
        outcome.check(
            "losing staff leg received a clean conflict/validation refusal",
            staff_clean_refusal,
            f"staff_http={staff_http}",
        )

    after = read_counts(
        client, readback, operation_id=None, slot_id=outcome.target_slot_id, contact_ref=contact_ref
    )
    target_delta = after.appointments_for_contact_slot - before.appointments_for_contact_slot
    outcome.counts_summary = (
        f"target_contact_slot={before.appointments_for_contact_slot}->{after.appointments_for_contact_slot}, "
        f"events_slot={before.events_in_slot}->{after.events_in_slot}"
    )
    outcome.check(
        "no double booking on contended target slot (delta == 1)",
        target_delta == 1,
        outcome.counts_summary,
    )
    outcome.completed = True


def build_records(
    outcome: StaffRaceOutcome, evidence_location: str, revision: str
) -> list[EvidenceRecord]:
    passed = outcome.passed
    actual = (
        f"winner={outcome.winner}, slot={outcome.target_slot_id}, "
        f"staff_http={outcome.staff_http}, ai={outcome.ai_summary}, counts=({outcome.counts_summary})"
        if passed
        else "failed checks: " + ", ".join(outcome.failed() or ["incomplete"])
    )
    return [
        EvidenceRecord(
            element=ELEMENT,
            requirement="Staff reschedule racing AI confirmation on same slot yields one winner and no double booking",
            method="Barrier-synchronized 2-way race: staff native PUT Appointment vs AI booking.book",
            tested_revision=revision,
            expected="Exactly one winner, clean conflict on losing leg, +1 appointment on target slot",
            actual=actual,
            evidence_location=evidence_location,
            limitations="Product-host scripted race against synthetic demo seed",
            label=LABEL_LIVE,
            tier=TIER,
            status=STATUS_PASS if passed else STATUS_FAIL,
        )
    ]


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: Transport | None = None,
    runner: Runner | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="C-12 staff-leg vs AI-leg race driver.")
    parser.add_argument("--run-id", required=True, help="run namespace, e.g. gateA-c12-1")
    parser.add_argument("--date", default="2026-12-14", help="local date YYYY-MM-DD")
    parser.add_argument("--source-time", default="11:00", help="initial staff appointment slot HH:MM")
    parser.add_argument("--target-time", default="11:30", help="contended target slot HH:MM")
    parser.add_argument("--contact", default=DEFAULT_CONTACT, help="synthetic contact reference")
    parser.add_argument("--base-url", default=None, help="override ACC_BASE_URL")
    parser.add_argument("--env-file", default=None, help="path to dotenv file (overrides ACC_ENV_FILE)")
    parser.add_argument("--dry-run", action="store_true", help="print the plan; no network, no creds")
    args = parser.parse_args(argv)

    try:
        run_id = validate_run_id(args.run_id)
        contact = require_synthetic_contact(args.contact)
        s1 = slot_id_for_local(args.date, args.source_time)
        s2 = slot_id_for_local(args.date, args.target_time)
    except (ConfigError, EvidenceError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if s1 == s2:
        print("error: --target-time must differ from --source-time", file=sys.stderr)
        return 2

    if args.dry_run:
        print("\n".join(plan_lines(contact, args.date, args.source_time, args.target_time)))
        return 0

    try:
        settings = load_driver_settings(ROLES, base_url=args.base_url, env_file=args.env_file)
        run_dir = prepare_driver_run(settings, run_id, ("c12.md", "c12.records.json"))
        require_demo_site(runner or default_runner, settings)
    except (ConfigError, EvidenceError, DockerRefused, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    client = AcceptanceClient(settings.base_url, transport=transport)
    try:
        outcome = run_staff_race(
            client,
            settings,
            contact_ref=contact,
            local_date=args.date,
            source_hhmm=args.source_time,
            target_hhmm=args.target_time,
            run_id=run_id,
        )
    except (RuntimeError, ValueError, ContractError) as exc:
        print(f"error: run stopped on a read failure: {exc}", file=sys.stderr)
        return 1

    revision = settings.deployed_main_sha or "not recorded (set ACC_DEPLOYED_MAIN_SHA)"
    records = build_records(outcome, str(run_dir / "c12.md"), revision)
    return write_driver_evidence(
        run_dir=run_dir,
        run_id=run_id,
        title=f"C-12 run {run_id}",
        md_name="c12.md",
        json_name="c12.records.json",
        records=records,
        extra_json={
            "run_id": run_id,
            "source_slot_id": outcome.source_slot_id,
            "target_slot_id": outcome.target_slot_id,
            "winner": outcome.winner,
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
