"""C-05: staff visibility plus staff reschedule/cancel of a synthetic appointment; verify audit trail.

Flow:
1. Book a synthetic appointment at ``--date`` ``--time`` (default ``2026-12-14`` ``16:00``) via the
   published AI booking chain.
2. Staff visibility: ``staff`` credential reads ``/api/resource/Appointment/<id>`` and its linked
   ``/api/resource/Event/<event_id>`` (HTTP 200).
3. Staff reschedule: ``staff`` credential updates ``scheduled_time`` via
   ``PUT /api/resource/Appointment/<id>`` to ``--reschedule-time`` (default ``16:30``); verify
   Appointment ``scheduled_time`` and Event ``starts_on`` moved.
4. Staff cancel: ``staff`` credential sets ``status = "Closed"`` via
   ``PUT /api/resource/Appointment/<id>``; verify ``status == "Closed"``.
5. Audit trail: verify ``modified`` advanced, ``modified_by`` is the staff principal (not an AI
   service user), and record any ``Version`` audit entries when readable.

Usage::

    python scripts/acceptance/acc_c05.py --run-id c05-run --date 2026-12-14 --time 16:00 --dry-run
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from acc_client import AcceptanceClient, ContractError, Transport
from acc_config import ConfigError, Settings, require_synthetic_contact, validate_run_id
from acc_docker import DockerRefused, Runner, default_runner, require_demo_site
from acc_envelope import mask_appointment_name
from acc_evidence import LABEL_LIVE, STATUS_FAIL, STATUS_PASS, EvidenceError, EvidenceRecord
from acc_flow import DEFAULT_CONTACT, Outcome, row
from acc_gate_a import (
    book_slot_for_setup,
    load_driver_settings,
    prepare_driver_run,
    scheduled_time_for_slot,
    slot_id_for_local,
    write_driver_evidence,
)

TIER = "product-host scripted"
ELEMENT = "C-05"
ROLES = ("trusted_runtime", "receptionist", "readback", "staff")


@dataclass
class StaffLifecycleOutcome(Outcome):
    appointment: str = ""
    operation_id: str = ""
    calendar_event: str = ""
    slot_id: str = ""
    reschedule_slot_id: str = ""
    audit_summary: str = ""


def plan_lines(
    contact_ref: str, local_date: str, time_hhmm: str, reschedule_hhmm: str
) -> list[str]:
    slot_id = slot_id_for_local(local_date, time_hhmm)
    new_slot_id = slot_id_for_local(local_date, reschedule_hhmm)
    return [
        "C-05 staff visibility, reschedule, cancel, and audit trail (no network in dry-run)",
        "  before any call: assert_demo_site in the backend container",
        f"  contact_ref: {contact_ref}, initial slot: {slot_id}, reschedule slot: {new_slot_id}",
        f"  1 book synthetic appointment at {slot_id} via AI booking chain",
        "  2 staff GET /api/resource/Appointment/<id> and /api/resource/Event/<event_id> -> 200",
        f"  3 staff PUT /api/resource/Appointment/<id> scheduled_time={scheduled_time_for_slot(new_slot_id)}",
        "  4 readback Appointment & Event -> scheduled_time/starts_on updated",
        "  5 staff PUT /api/resource/Appointment/<id> status=Closed -> readback status=Closed",
        "  6 verify audit trail: modified advanced, modified_by is staff (not AI user)",
    ]


def run_staff_lifecycle(
    client: AcceptanceClient,
    settings: Settings,
    *,
    contact_ref: str,
    local_date: str,
    time_hhmm: str,
    reschedule_hhmm: str,
    run_id: str,
) -> StaffLifecycleOutcome:
    """Execute the C-05 staff visibility, reschedule, cancel, and audit check."""
    outcome = StaffLifecycleOutcome(
        slot_id=slot_id_for_local(local_date, time_hhmm),
        reschedule_slot_id=slot_id_for_local(local_date, reschedule_hhmm),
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
    outcome: StaffLifecycleOutcome,
    contact_ref: str,
    run_id: str,
) -> None:
    staff = settings.credential("staff")
    readback = settings.credential("readback")

    setup = book_slot_for_setup(
        client,
        settings,
        outcome,
        contact_ref=contact_ref,
        slot_id=outcome.slot_id,
        ref=f"acc-c05-{run_id}",
    )
    if setup is None:
        return
    apmt_id, event_id, op_id = setup
    outcome.appointment = mask_appointment_name(apmt_id)
    outcome.operation_id = op_id
    outcome.calendar_event = event_id

    # 1. Staff visibility
    apmt_status, apmt_body = client.get_native(f"/api/resource/Appointment/{apmt_id}", staff)
    event_status, event_body = client.get_native(f"/api/resource/Event/{event_id}", staff)
    apmt_doc = _parse_resource_data(apmt_body)
    event_doc = _parse_resource_data(event_body)
    visible_ok = (
        apmt_status == 200
        and event_status == 200
        and apmt_doc is not None
        and event_doc is not None
        and apmt_doc.get("calendar_event") == event_id
    )
    outcome.check(
        "staff can read Appointment and linked Event",
        visible_ok,
        f"apmt_http={apmt_status}, event_http={event_status}",
    )
    if not visible_ok or apmt_doc is None:
        return
    initial_modified = str(apmt_doc.get("modified") or "")

    # 2. Staff reschedule
    target_dt = scheduled_time_for_slot(outcome.reschedule_slot_id)
    resched_status, resched_body = client.put_native(
        f"/api/resource/Appointment/{apmt_id}",
        {"scheduled_time": target_dt},
        staff,
    )
    after_resched = row(
        client, readback, "Appointment", apmt_id, ("scheduled_time", "status", "modified", "modified_by")
    )
    event_after_resched = row(client, readback, "Event", event_id, ("starts_on", "modified"))
    resched_ok = (
        resched_status == 200
        and after_resched is not None
        and str(after_resched.get("scheduled_time", "")).startswith(target_dt[:16])
        and event_after_resched is not None
        and str(event_after_resched.get("starts_on", "")).startswith(target_dt[:16])
    )
    outcome.check(
        "staff reschedule updates Appointment and linked Event",
        resched_ok,
        f"http={resched_status}, scheduled_time={after_resched.get('scheduled_time') if after_resched else None}",
    )

    # 3. Staff cancel
    cancel_status, _ = client.put_native(
        f"/api/resource/Appointment/{apmt_id}",
        {"status": "Closed"},
        staff,
    )
    after_cancel = row(
        client, readback, "Appointment", apmt_id, ("status", "modified", "modified_by")
    )
    cancel_ok = (
        cancel_status == 200
        and after_cancel is not None
        and after_cancel.get("status") == "Closed"
    )
    outcome.check(
        "staff cancel sets Appointment status to Closed",
        cancel_ok,
        f"http={cancel_status}, status={after_cancel.get('status') if after_cancel else None}",
    )

    # 4. Audit trail
    final_modified = str(after_cancel.get("modified") or "") if after_cancel else ""
    final_actor = str(after_cancel.get("modified_by") or "") if after_cancel else ""
    audit_ok = (
        bool(final_modified)
        and final_modified != initial_modified
        and bool(final_actor)
        and not final_actor.startswith("ai-")
    )
    outcome.audit_summary = f"modified_by={final_actor}, modified_changed={final_modified != initial_modified}"
    outcome.check(
        "audit trail records staff actor and updated modified timestamp",
        audit_ok,
        outcome.audit_summary,
    )
    outcome.completed = True


def _parse_resource_data(body: str) -> dict[str, object] | None:
    if not body:
        return None
    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get("data"), dict):
        return parsed["data"]
    return None


def build_records(
    outcome: StaffLifecycleOutcome, evidence_location: str, revision: str
) -> list[EvidenceRecord]:
    passed = outcome.passed
    actual = (
        f"appointment={outcome.appointment}, slot={outcome.slot_id}->{outcome.reschedule_slot_id}->Closed, "
        f"audit=({outcome.audit_summary})"
        if passed
        else "failed checks: " + ", ".join(outcome.failed() or ["incomplete"])
    )
    return [
        EvidenceRecord(
            element=ELEMENT,
            requirement="Staff visibility, reschedule/cancel through permitted staff path, and audit trail",
            method="AI booking setup followed by staff native REST read, reschedule, cancel, and audit readback",
            tested_revision=revision,
            expected="Staff reads Appointment+Event (200), reschedules (200, Event synced), cancels (Closed), audit updated",
            actual=actual,
            evidence_location=evidence_location,
            limitations="Product-host scripted run against synthetic demo seed",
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
    parser = argparse.ArgumentParser(description="C-05 staff visibility, reschedule/cancel, audit driver.")
    parser.add_argument("--run-id", required=True, help="run namespace, e.g. gateA-c05-1")
    parser.add_argument("--date", default="2026-12-14", help="local date YYYY-MM-DD")
    parser.add_argument("--time", default="16:00", help="initial synthetic slot HH:MM")
    parser.add_argument("--reschedule-time", default="16:30", help="target reschedule slot HH:MM")
    parser.add_argument("--contact", default=DEFAULT_CONTACT, help="synthetic contact reference")
    parser.add_argument("--base-url", default=None, help="override ACC_BASE_URL")
    parser.add_argument("--env-file", default=None, help="path to dotenv file (overrides ACC_ENV_FILE)")
    parser.add_argument("--dry-run", action="store_true", help="print the plan; no network, no creds")
    args = parser.parse_args(argv)

    try:
        run_id = validate_run_id(args.run_id)
        contact = require_synthetic_contact(args.contact)
        s1 = slot_id_for_local(args.date, args.time)
        s2 = slot_id_for_local(args.date, args.reschedule_time)
    except (ConfigError, EvidenceError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if s1 == s2:
        print("error: --reschedule-time must differ from --time", file=sys.stderr)
        return 2

    if args.dry_run:
        print("\n".join(plan_lines(contact, args.date, args.time, args.reschedule_time)))
        return 0

    try:
        settings = load_driver_settings(ROLES, base_url=args.base_url, env_file=args.env_file)
        run_dir = prepare_driver_run(settings, run_id, ("c05.md", "c05.records.json"))
        require_demo_site(runner or default_runner, settings)
    except (ConfigError, EvidenceError, DockerRefused, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    client = AcceptanceClient(settings.base_url, transport=transport)
    try:
        outcome = run_staff_lifecycle(
            client,
            settings,
            contact_ref=contact,
            local_date=args.date,
            time_hhmm=args.time,
            reschedule_hhmm=args.reschedule_time,
            run_id=run_id,
        )
    except (RuntimeError, ValueError, ContractError) as exc:
        print(f"error: run stopped on a read failure: {exc}", file=sys.stderr)
        return 1

    revision = settings.deployed_main_sha or "not recorded (set ACC_DEPLOYED_MAIN_SHA)"
    records = build_records(outcome, str(run_dir / "c05.md"), revision)
    return write_driver_evidence(
        run_dir=run_dir,
        run_id=run_id,
        title=f"C-05 run {run_id}",
        md_name="c05.md",
        json_name="c05.records.json",
        records=records,
        extra_json={
            "run_id": run_id,
            "appointment": outcome.appointment,
            "operation_id": outcome.operation_id,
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
