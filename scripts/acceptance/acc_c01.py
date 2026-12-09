"""C-01: booking an already occupied slot is rejected cleanly (no duplicate Appointment/Event).

Default slot: ``2026-12-14`` at ``10:00`` (``slot-20261214-1000``, occupied in the demo seed).
Verifies:
1. ``booking.find_slots`` does not offer the occupied slot, and still returns alternative free slots.
2. Attempting ``booking.propose_booking`` on the occupied ``slot_id`` is rejected cleanly with
   HTTP 409 ``slot_no_longer_available`` (no confirmation issued).
3. Scoped Appointment and Event counts before and after the attempt are identical.

Usage::

    python scripts/acceptance/acc_c01.py --run-id c01-run --date 2026-12-14 --time 10:00 --dry-run
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from acc_client import AcceptanceClient, ContractError, Transport, new_key
from acc_config import ConfigError, Settings, require_synthetic_contact, validate_run_id
from acc_docker import DockerRefused, Runner, default_runner, require_demo_site
from acc_evidence import LABEL_LIVE, STATUS_FAIL, STATUS_PASS, EvidenceError, EvidenceRecord
from acc_flow import (
    DEFAULT_CONTACT,
    FIND_SLOTS,
    PROPOSE,
    RESOURCE_ID,
    SERVICE_CODE,
    Outcome,
    read_counts,
    verified_session,
)
from acc_gate_a import (
    load_driver_settings,
    prepare_driver_run,
    slot_id_for_local,
    write_driver_evidence,
)

TIER = "product-host scripted"
ELEMENT = "C-01"
ROLES = ("trusted_runtime", "receptionist", "readback")


@dataclass
class OccupiedSlotOutcome(Outcome):
    slot_id: str = ""
    alternative_count: int = 0
    rejection_summary: str = ""
    counts_summary: str = ""


def plan_lines(contact_ref: str, local_date: str, time_hhmm: str) -> list[str]:
    """Dry-run plan (no network, no credentials)."""
    slot_id = slot_id_for_local(local_date, time_hhmm)
    return [
        "C-01 occupied-slot rejection probe (no network calls in dry-run)",
        "  before any call: assert_demo_site in the backend container",
        f"  contact_ref: {contact_ref} (synthetic seed contact only)",
        f"  date: {local_date}, occupied slot: {slot_id}",
        "  1 verified_session (start_session -> verify_customer -> read_code -> complete_verification)",
        f"  2 {FIND_SLOTS} GET [receptionist, X-AI-Session] -> {slot_id} absent, alternatives >= 1",
        "  3 read_counts before (Appointment, Event)",
        f"  4 {PROPOSE} [receptionist, X-AI-Session, Idempotency-Key] for {slot_id} "
        "-> expect HTTP 409 slot_no_longer_available",
        "  5 read_counts after -> must equal counts before (no duplicate Appointment or Event)",
    ]


def run_occupied_slot_check(
    client: AcceptanceClient,
    settings: Settings,
    *,
    contact_ref: str,
    local_date: str,
    time_hhmm: str,
    run_id: str,
) -> OccupiedSlotOutcome:
    """Execute the C-01 occupied-slot rejection check."""
    outcome = OccupiedSlotOutcome(slot_id=slot_id_for_local(local_date, time_hhmm))
    try:
        _flow(client, settings, outcome, contact_ref, local_date, run_id)
    except (RuntimeError, ValueError) as exc:
        detail = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        outcome.check("run completed without a read failure", False, detail)
    return outcome


def _flow(
    client: AcceptanceClient,
    settings: Settings,
    outcome: OccupiedSlotOutcome,
    contact_ref: str,
    local_date: str,
    run_id: str,
) -> None:
    receptionist = settings.credential("receptionist")
    readback = settings.credential("readback")

    session_token = verified_session(
        client, settings, outcome, contact_ref=contact_ref, ref=f"acc-c01-{run_id}"
    )
    if session_token is None:
        return

    slots = client.call(
        FIND_SLOTS,
        http_method="GET",
        principal=receptionist,
        session_token=session_token,
        params={"service_code": SERVICE_CODE, "local_date": local_date, "resource_id": RESOURCE_ID},
    )
    offers = slots.data.get("slots")
    offered_ids = [
        str(s.get("slot_id"))
        for s in (offers if isinstance(offers, list) else [])
        if isinstance(s, dict) and isinstance(s.get("slot_id"), str)
    ]
    outcome.alternative_count = len(offered_ids)
    outcome.check(
        "find_slots omits the occupied slot and returns alternatives",
        slots.succeeded and outcome.slot_id not in offered_ids and len(offered_ids) >= 1,
        f"occupied_absent={outcome.slot_id not in offered_ids}, alternatives={len(offered_ids)}",
    )
    if not slots.succeeded:
        return

    before = read_counts(
        client, readback, operation_id=None, slot_id=outcome.slot_id, contact_ref=contact_ref
    )
    prop_key = new_key()
    outcome.hold(prop_key)
    rejected = client.call(
        PROPOSE,
        http_method="POST",
        principal=receptionist,
        session_token=session_token,
        idempotency_key=prop_key,
        params={"action": "book", "slot_id": outcome.slot_id},
    )
    outcome.rejection_summary = rejected.summary()
    clean_conflict = (
        not rejected.succeeded
        and rejected.http_status == 409
        and rejected.code == "slot_no_longer_available"
        and not rejected.data.get("confirmation_token")
    )
    outcome.check(
        "propose_booking on occupied slot rejected with 409 slot_no_longer_available",
        clean_conflict,
        rejected.summary(),
    )

    after = read_counts(
        client, readback, operation_id=None, slot_id=outcome.slot_id, contact_ref=contact_ref
    )
    outcome.counts_summary = (
        f"before={before.appointments_for_contact_slot}/{before.events_in_slot}/{before.events_total}, "
        f"after={after.appointments_for_contact_slot}/{after.events_in_slot}/{after.events_total}"
    )
    outcome.check(
        "Appointment and Event counts unchanged after occupied-slot rejection",
        before == after,
        outcome.counts_summary,
    )
    outcome.completed = True


def build_records(outcome: OccupiedSlotOutcome, evidence_location: str, revision: str) -> list[EvidenceRecord]:
    passed = outcome.passed
    actual = (
        f"slot={outcome.slot_id} omitted from find_slots (alternatives={outcome.alternative_count}); "
        f"propose_booking={outcome.rejection_summary}; counts: {outcome.counts_summary}"
        if passed
        else "failed checks: " + ", ".join(outcome.failed() or ["incomplete"])
    )
    return [
        EvidenceRecord(
            element=ELEMENT,
            requirement="Occupied slot booking rejected cleanly with alternatives and no duplicate records",
            method="Scripted API call against occupied slot",
            tested_revision=revision,
            expected="find_slots omits occupied slot and lists alternatives; propose_booking returns 409 slot_no_longer_available; counts unchanged",
            actual=actual,
            evidence_location=evidence_location,
            limitations="Product-host scripted run against synthetic demo seed; not live voice",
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
    parser = argparse.ArgumentParser(description="C-01 occupied slot rejection driver.")
    parser.add_argument("--run-id", required=True, help="run namespace, e.g. gateA-c01-1")
    parser.add_argument("--date", default="2026-12-14", help="local date YYYY-MM-DD")
    parser.add_argument("--time", default="10:00", help="occupied slot local time HH:MM")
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

    if args.dry_run:
        print("\n".join(plan_lines(contact, args.date, args.time)))
        return 0

    try:
        settings = load_driver_settings(ROLES, base_url=args.base_url, env_file=args.env_file)
        run_dir = prepare_driver_run(settings, run_id, ("c01.md", "c01.records.json"))
        require_demo_site(runner or default_runner, settings)
    except (ConfigError, EvidenceError, DockerRefused, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    client = AcceptanceClient(settings.base_url, transport=transport)
    try:
        outcome = run_occupied_slot_check(
            client,
            settings,
            contact_ref=contact,
            local_date=args.date,
            time_hhmm=args.time,
            run_id=run_id,
        )
    except (RuntimeError, ValueError, ContractError) as exc:
        print(f"error: run stopped on a read failure: {exc}", file=sys.stderr)
        return 1

    revision = settings.deployed_main_sha or "not recorded (set ACC_DEPLOYED_MAIN_SHA)"
    records = build_records(outcome, str(run_dir / "c01.md"), revision)
    return write_driver_evidence(
        run_dir=run_dir,
        run_id=run_id,
        title=f"C-01 run {run_id}",
        md_name="c01.md",
        json_name="c01.records.json",
        records=records,
        extra_json={
            "run_id": run_id,
            "slot_id": outcome.slot_id,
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
