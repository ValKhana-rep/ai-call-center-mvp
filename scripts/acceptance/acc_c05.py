"""C-05: AI reschedule/cancel (E2E-29) plus separate staff visibility, reschedule, and cancel.

Flow:
Precondition: pool capacity ``number_of_agents == 1`` (REST read-back, ``bench execute`` on 403);
otherwise nothing is booked and both rows are ``PARTIAL`` (INDETERMINATE).

Sub-check 1 (AI E2E-29):
1. Book synthetic appointment A1 at ``--time`` (default ``16:00``) via the AI booking chain.
2. Call ``booking.get_my_appointments`` (ownership) and verify stale version is refused.
3. ``propose_booking`` (``reschedule`` to ``--reschedule-time``, default ``16:30``) -> confirm ->
   ``booking.reschedule``; verify old slot released, Appointment & Event moved atomically.
4. ``propose_booking`` (``cancel``) -> ``confirm`` -> ``booking.cancel``; verify Appointment &
   linked Event are ``Closed`` and target slot released.

Sub-check 2 (Staff native path on its own synthetic appointment A2):
5. Book synthetic appointment A2 at ``--time`` (now free).
6. Staff visibility: ``staff`` reads ``/api/resource/Appointment/<A2>`` and ``Event/<E2>`` (200).
7. Staff reschedule: ``staff`` PUT ``scheduled_time`` -> ``16:30``; verify Event moved and
   ``modified_by == settings.staff_user`` exactly.
8. Staff cancel: ``staff`` PUT ``status = "Closed"``; verify ``Appointment`` and linked ``Event``
   are ``Closed``, ``modified_by == settings.staff_user`` exactly, and records are retained.

Usage::

    python scripts/acceptance/acc_c05.py --run-id c05-run --date 2026-12-14 --time 16:00 --dry-run
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field, replace

from acc_booking_config import SOURCE_NONE, SettingsUnavailable, read_booking_config
from acc_client import AcceptanceClient, Transport, new_key, resource_path
from acc_config import ConfigError, Settings, require_synthetic_contact, validate_run_id
from acc_docker import DockerRefused, Runner, default_runner, require_demo_site
from acc_envelope import mask_appointment_name
from acc_evidence import (
    LABEL_LIVE,
    STATUS_FAIL,
    STATUS_PARTIAL,
    STATUS_PASS,
    EvidenceError,
    EvidenceRecord,
)
from acc_flow import (
    API,
    CONFIRM,
    DEFAULT_CONTACT,
    FIND_SLOTS,
    PROPOSE,
    RESOURCE_ID,
    SERVICE_CODE,
    Check,
    Outcome,
    row,
    verified_session,
)
from acc_gate_a import (
    aggregate_status,
    book_slot_for_setup,
    load_driver_settings,
    prepare_driver_run,
    record_crash,
    run_then_write,
    scheduled_time_for_slot,
    slot_id_for_local,
    write_driver_evidence,
)

GET_MY_APPOINTMENTS = API + "booking.get_my_appointments"
RESCHEDULE = API + "booking.reschedule"
CANCEL = API + "booking.cancel"

TIER = "product-host scripted"
ROLES = ("trusted_runtime", "receptionist", "readback", "test_inbox", "staff")


@dataclass
class LifecycleOutcome(Outcome):
    slot_id: str = ""
    reschedule_slot_id: str = ""
    ai_appointment: str = ""
    ai_resched_op: str = ""
    ai_cancel_op: str = ""
    staff_appointment: str = ""
    staff_setup_op: str = ""
    audit_summary: str = ""
    settings_source: str = SOURCE_NONE
    indeterminate_reason: str = ""
    ai_completed: bool = False
    ai_checks: list[Check] = field(default_factory=list)
    staff_checks: list[Check] = field(default_factory=list)

    def check_ai(self, name: str, passed: bool, detail: str) -> bool:
        self.ai_checks.append(Check(name=name, passed=bool(passed), detail=detail))
        return self.check(f"AI: {name}", passed, detail)

    def check_staff(self, name: str, passed: bool, detail: str) -> bool:
        self.staff_checks.append(Check(name=name, passed=bool(passed), detail=detail))
        return self.check(f"Staff: {name}", passed, detail)


def plan_lines(
    contact_ref: str, local_date: str, time_hhmm: str, reschedule_hhmm: str
) -> list[str]:
    slot_id = slot_id_for_local(local_date, time_hhmm)
    new_slot_id = slot_id_for_local(local_date, reschedule_hhmm)
    return [
        "C-05 AI reschedule/cancel (E2E-29) + staff native lifecycle (no network in dry-run)",
        "  before any call: assert_demo_site in the backend container",
        f"  contact_ref: {contact_ref}, initial slot: {slot_id}, reschedule slot: {new_slot_id}",
        f"  [AI leg] 1 book A1 at {slot_id}, get_my_appointments, stale version refused",
        f"  [AI leg] 2 propose reschedule -> confirm -> booking.reschedule to {new_slot_id}",
        "  [AI leg] 3 verify old slot released, A1 & Event moved, propose cancel -> confirm -> "
        "booking.cancel -> A1 & Event Closed, slot released",
        f"  [Staff leg] 4 book A2 at {slot_id}, staff GET A2 & Event -> 200",
        f"  [Staff leg] 5 staff PUT A2 scheduled_time -> {new_slot_id}; verify Event & modified_by",
        "  [Staff leg] 6 staff PUT A2 status=Closed; verify Event Closed, modified_by, retained",
    ]


def run_lifecycle(
    client: AcceptanceClient,
    settings: Settings,
    *,
    contact_ref: str,
    local_date: str,
    time_hhmm: str,
    reschedule_hhmm: str,
    run_id: str,
    runner: Runner | None = None,
    outcome: LifecycleOutcome | None = None,
) -> LifecycleOutcome:
    """Execute C-05 AI E2E-29 leg and separate staff native leg."""
    outcome = outcome or LifecycleOutcome(
        slot_id=slot_id_for_local(local_date, time_hhmm),
        reschedule_slot_id=slot_id_for_local(local_date, reschedule_hhmm),
    )
    try:
        if not _capacity_is_one(client, settings, outcome, runner):
            return outcome
        if _run_ai_leg(client, settings, outcome, contact_ref, local_date, run_id):
            outcome.ai_completed = True
            _run_staff_leg(client, settings, outcome, contact_ref, run_id)
            outcome.completed = True
    except Exception as exc:
        record_crash(outcome, exc)
    return outcome


def _capacity_is_one(
    client: AcceptanceClient,
    settings: Settings,
    outcome: LifecycleOutcome,
    runner: Runner | None,
) -> bool:
    """The post-reschedule ``find_slots`` expectation holds only at pool capacity 1."""
    try:
        config = read_booking_config(client, settings.credential("readback"), settings, runner)
    except SettingsUnavailable as exc:
        reason = f"INDETERMINATE: {exc}"
    else:
        outcome.settings_source = config.source
        capacity = config.settings.get("number_of_agents")
        reason = (
            ""
            if str(capacity) == "1"
            else f"INDETERMINATE: pool capacity number_of_agents={capacity!r} != 1"
        )
    outcome.indeterminate_reason = reason
    return outcome.check(
        "pool capacity (number_of_agents) == 1",
        not reason,
        reason or f"number_of_agents=1 (source={outcome.settings_source})",
    )


def _run_ai_leg(
    client: AcceptanceClient,
    settings: Settings,
    outcome: LifecycleOutcome,
    contact_ref: str,
    local_date: str,
    run_id: str,
) -> bool:
    trusted = settings.credential("trusted_runtime")
    receptionist = settings.credential("receptionist")
    readback = settings.credential("readback")

    setup = book_slot_for_setup(
        client,
        settings,
        outcome,
        contact_ref=contact_ref,
        slot_id=outcome.slot_id,
        ref=f"acc-c05-ai-book-{run_id}",
    )
    if setup is None:
        outcome.check_ai("setup synthetic appointment A1", False, "setup failed")
        return False
    apmt_id, event_id, _ = setup
    outcome.ai_appointment = mask_appointment_name(apmt_id)

    sess = verified_session(
        client, settings, outcome, contact_ref=contact_ref, ref=f"acc-c05-ai-ops-{run_id}"
    )
    if sess is None:
        outcome.check_ai("verified session for AI reschedule/cancel", False, "session failed")
        return False

    mine = client.call(
        GET_MY_APPOINTMENTS,
        http_method="GET",
        principal=receptionist,
        session_token=sess,
        params={"date": local_date},
    )
    appts = mine.data.get("appointments")
    matched = [
        a
        for a in (appts if isinstance(appts, list) else [])
        if isinstance(a, dict) and a.get("appointment_id") == apmt_id
    ]
    version = str(matched[0].get("version") or "") if matched else ""
    if not outcome.check_ai(
        "get_my_appointments returns owned appointment with version",
        mine.succeeded and bool(version),
        mine.summary(),
    ):
        return False

    stale_key = new_key()
    outcome.hold(stale_key)
    stale_prop = client.call(
        PROPOSE,
        http_method="POST",
        principal=receptionist,
        session_token=sess,
        idempotency_key=stale_key,
        params={
            "action": "reschedule",
            "slot_id": outcome.reschedule_slot_id,
            "appointment_id": apmt_id,
            "expected_version": "1999-01-01 00:00:00",
        },
    )
    outcome.check_ai(
        "propose_booking rejects stale expected_version with 409 version_conflict",
        not stale_prop.succeeded
        and stale_prop.http_status == 409
        and stale_prop.code == "version_conflict",
        stale_prop.summary(),
    )

    prop_key = new_key()
    outcome.hold(prop_key)
    prop_resched = client.call(
        PROPOSE,
        http_method="POST",
        principal=receptionist,
        session_token=sess,
        idempotency_key=prop_key,
        params={
            "action": "reschedule",
            "slot_id": outcome.reschedule_slot_id,
            "appointment_id": apmt_id,
            "expected_version": version,
        },
    )
    resched_tok = prop_resched.data.get("confirmation_token")
    outcome.hold(resched_tok if isinstance(resched_tok, str) else None)
    if not outcome.check_ai(
        "propose_booking reschedule returns pending confirmation",
        prop_resched.succeeded and isinstance(resched_tok, str) and bool(resched_tok),
        prop_resched.summary(),
    ):
        return False

    assent_resched = client.call(
        CONFIRM,
        http_method="POST",
        principal=trusted,
        session_token=sess,
        params={"confirmation_token": resched_tok, "approved": True},
    )
    if not outcome.check_ai(
        "confirm_booking_choice for reschedule succeeds",
        assent_resched.succeeded,
        assent_resched.summary(),
    ):
        return False

    resched_key = new_key()
    outcome.hold(resched_key)
    resched = client.call(
        RESCHEDULE,
        http_method="POST",
        principal=receptionist,
        session_token=sess,
        idempotency_key=resched_key,
        params={
            "appointment_id": apmt_id,
            "new_slot_id": outcome.reschedule_slot_id,
            "expected_version": version,
            "confirmation_token": resched_tok,
        },
    )
    new_version = str(resched.data.get("version") or "")
    outcome.ai_resched_op = str(resched.operation_id or "")
    old_dt = scheduled_time_for_slot(outcome.slot_id)
    new_dt = scheduled_time_for_slot(outcome.reschedule_slot_id)

    after_apmt = row(
        client,
        readback,
        "Appointment",
        apmt_id,
        ("scheduled_time", "status", "ai_last_operation", "calendar_event"),
    )
    after_ev = row(client, readback, "Event", event_id, ("starts_on", "status"))
    old_open = client.get_count(
        "Appointment", {"scheduled_time": old_dt, "status": "Open"}, readback
    )
    new_open = client.get_count(
        "Appointment", {"scheduled_time": new_dt, "status": "Open"}, readback
    )
    resched_ok = (
        resched.succeeded
        and bool(new_version)
        and after_apmt is not None
        and after_apmt.get("status") == "Open"
        and str(after_apmt.get("scheduled_time", "")).startswith(new_dt[:16])
        and after_apmt.get("calendar_event") == event_id
        and after_ev is not None
        and after_ev.get("status") == "Open"
        and str(after_ev.get("starts_on", "")).startswith(new_dt[:16])
        and old_open == 0
        and new_open == 1
    )
    if not outcome.check_ai(
        "booking.reschedule atomic: old slot released, Appointment & Event moved",
        resched_ok,
        f"resched={resched.summary()}, old_open={old_open}, new_open={new_open}",
    ):
        return False

    slots_after = client.call(
        FIND_SLOTS,
        http_method="GET",
        principal=receptionist,
        session_token=sess,
        params={"service_code": SERVICE_CODE, "local_date": local_date, "resource_id": RESOURCE_ID},
    )
    offers_after = slots_after.data.get("slots")
    offered_ids_after = [
        str(s.get("slot_id"))
        for s in (offers_after if isinstance(offers_after, list) else [])
        if isinstance(s, dict) and isinstance(s.get("slot_id"), str)
    ]
    slots_ok = (
        slots_after.succeeded
        and outcome.slot_id in offered_ids_after
        and outcome.reschedule_slot_id not in offered_ids_after
    )
    if not outcome.check_ai(
        "find_slots after reschedule offers original slot again and omits new slot",
        slots_ok,
        f"original_offered={outcome.slot_id in offered_ids_after}, "
        f"new_omitted={outcome.reschedule_slot_id not in offered_ids_after}",
    ):
        return False

    cancel_prop_key = new_key()
    outcome.hold(cancel_prop_key)
    prop_cancel = client.call(
        PROPOSE,
        http_method="POST",
        principal=receptionist,
        session_token=sess,
        idempotency_key=cancel_prop_key,
        params={
            "action": "cancel",
            "appointment_id": apmt_id,
            "expected_version": new_version,
            "reason": "synthetic C-05 cancel",
        },
    )
    cancel_tok = prop_cancel.data.get("confirmation_token")
    outcome.hold(cancel_tok if isinstance(cancel_tok, str) else None)
    if not outcome.check_ai(
        "propose_booking cancel returns pending confirmation",
        prop_cancel.succeeded and isinstance(cancel_tok, str) and bool(cancel_tok),
        prop_cancel.summary(),
    ):
        return False

    assent_cancel = client.call(
        CONFIRM,
        http_method="POST",
        principal=trusted,
        session_token=sess,
        params={"confirmation_token": cancel_tok, "approved": True},
    )
    if not outcome.check_ai(
        "confirm_booking_choice for cancel succeeds",
        assent_cancel.succeeded,
        assent_cancel.summary(),
    ):
        return False

    cancel_key = new_key()
    outcome.hold(cancel_key)
    cancelled = client.call(
        CANCEL,
        http_method="POST",
        principal=receptionist,
        session_token=sess,
        idempotency_key=cancel_key,
        params={
            "appointment_id": apmt_id,
            "expected_version": new_version,
            "confirmation_token": cancel_tok,
            "reason": "synthetic C-05 cancel",
        },
    )
    outcome.ai_cancel_op = str(cancelled.operation_id or "")
    closed_apmt = row(client, readback, "Appointment", apmt_id, ("status", "ai_last_operation"))
    closed_ev = row(client, readback, "Event", event_id, ("status",))
    new_open_after = client.get_count(
        "Appointment", {"scheduled_time": new_dt, "status": "Open"}, readback
    )
    cancel_ok = (
        cancelled.succeeded
        and closed_apmt is not None
        and closed_apmt.get("status") == "Closed"
        and closed_ev is not None
        and closed_ev.get("status") == "Closed"
        and new_open_after == 0
    )
    outcome.check_ai(
        "booking.cancel closes Appointment & Event and releases slot",
        cancel_ok,
        f"cancel={cancelled.summary()}, apmt={closed_apmt}, ev={closed_ev}, open={new_open_after}",
    )
    return True


def _run_staff_leg(
    client: AcceptanceClient,
    settings: Settings,
    outcome: LifecycleOutcome,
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
        ref=f"acc-c05-staff-{run_id}",
    )
    if setup is None:
        outcome.check_staff("setup synthetic appointment A2", False, "setup failed")
        return
    apmt_id, event_id, op_id = setup
    outcome.staff_appointment = mask_appointment_name(apmt_id)
    outcome.staff_setup_op = op_id

    # 1. Staff visibility
    appointment_path = resource_path("Appointment", apmt_id)
    apmt_status, apmt_body = client.get_native(appointment_path, staff)
    event_status, event_body = client.get_native(resource_path("Event", event_id), staff)
    apmt_doc = _parse_resource_data(apmt_body)
    event_doc = _parse_resource_data(event_body)
    visible_ok = (
        apmt_status == 200
        and event_status == 200
        and apmt_doc is not None
        and event_doc is not None
        and apmt_doc.get("calendar_event") == event_id
    )
    outcome.check_staff(
        "staff can read Appointment and linked Event",
        visible_ok,
        f"apmt_http={apmt_status}, event_http={event_status}",
    )
    if not visible_ok or apmt_doc is None:
        return
    initial_modified = str(apmt_doc.get("modified") or "")

    # 2. Staff reschedule
    target_dt = scheduled_time_for_slot(outcome.reschedule_slot_id)
    resched_status, _ = client.put_native(
        appointment_path,
        {"scheduled_time": target_dt},
        staff,
    )
    after_resched = row(
        client,
        readback,
        "Appointment",
        apmt_id,
        ("scheduled_time", "status", "modified", "modified_by"),
    )
    event_after_resched = row(client, readback, "Event", event_id, ("starts_on", "status"))
    resched_modified = str(after_resched.get("modified") or "") if after_resched else ""
    resched_actor = str(after_resched.get("modified_by") or "") if after_resched else ""
    resched_ok = (
        resched_status == 200
        and after_resched is not None
        and str(after_resched.get("scheduled_time", "")).startswith(target_dt[:16])
        and event_after_resched is not None
        and str(event_after_resched.get("starts_on", "")).startswith(target_dt[:16])
        and bool(resched_modified)
        and resched_modified != initial_modified
        and resched_actor == settings.staff_user
    )
    outcome.check_staff(
        "staff reschedule moves Appointment & Event and sets exact modified_by",
        resched_ok,
        f"http={resched_status}, modified_by={resched_actor!r}, expected={settings.staff_user!r}",
    )

    # 3. Staff cancel (native status=Closed; Event Closed; records retained)
    slot_total_before = client.get_count("Appointment", {"scheduled_time": target_dt}, readback)
    cancel_status, _ = client.put_native(
        appointment_path,
        {"status": "Closed"},
        staff,
    )
    after_cancel = row(
        client, readback, "Appointment", apmt_id, ("status", "modified", "modified_by")
    )
    event_after_cancel = row(client, readback, "Event", event_id, ("status",))
    slot_total_after = client.get_count("Appointment", {"scheduled_time": target_dt}, readback)
    cancel_modified = str(after_cancel.get("modified") or "") if after_cancel else ""
    cancel_actor = str(after_cancel.get("modified_by") or "") if after_cancel else ""
    cancel_ok = (
        cancel_status == 200
        and after_cancel is not None
        and after_cancel.get("status") == "Closed"
        and event_after_cancel is not None
        and event_after_cancel.get("status") == "Closed"
        and bool(cancel_modified)
        and cancel_modified != resched_modified
        and cancel_actor == settings.staff_user
        and slot_total_after == slot_total_before
    )
    outcome.audit_summary = (
        f"resched_by={resched_actor}, cancel_by={cancel_actor}, "
        f"event_status={event_after_cancel.get('status') if event_after_cancel else None}, "
        f"retained={slot_total_after == slot_total_before}"
    )
    outcome.check_staff(
        "staff cancel closes Appointment & Event, sets exact modified_by, retains records",
        cancel_ok,
        f"http={cancel_status}, {outcome.audit_summary}",
    )


def _parse_resource_data(body: str) -> dict[str, object] | None:
    if not body:
        return None
    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get("data"), dict):
        data = parsed["data"]
        return {str(k): v for k, v in data.items()}
    return None


def build_records(
    outcome: LifecycleOutcome, evidence_location: str, revision: str
) -> list[EvidenceRecord]:
    ai_ok = (
        outcome.ai_completed
        and bool(outcome.ai_checks)
        and all(c.passed for c in outcome.ai_checks)
    )
    staff_ok = (
        outcome.completed
        and bool(outcome.staff_checks)
        and all(c.passed for c in outcome.staff_checks)
    )
    ai_failed = [c.name for c in outcome.ai_checks if not c.passed]
    staff_failed = [c.name for c in outcome.staff_checks if not c.passed]

    ai_actual = (
        f"appointment={outcome.ai_appointment}, slot={outcome.slot_id}->"
        f"{outcome.reschedule_slot_id}->Closed (resched_op={outcome.ai_resched_op}, "
        f"cancel_op={outcome.ai_cancel_op})"
        if ai_ok
        else "failed checks: " + ", ".join(ai_failed or ["incomplete"])
    )
    staff_actual = (
        f"appointment={outcome.staff_appointment}, slot={outcome.slot_id}->"
        f"{outcome.reschedule_slot_id}->Closed, audit=({outcome.audit_summary})"
        if staff_ok
        else "failed checks: " + ", ".join(staff_failed or ["incomplete"])
    )
    if outcome.crash and outcome.ai_completed and not outcome.completed:
        ai_actual += "; the staff leg was interrupted, so the run did not complete"
    source_note = f"; booking settings source: {outcome.settings_source}"
    records = [
        EvidenceRecord(
            element="C-05 (AI E2E-29)",
            requirement="AI reschedule then cancel releases old slot, moves/closes Event",
            method=(
                "propose_booking -> confirm_booking_choice -> booking.reschedule & booking.cancel"
            ),
            tested_revision=revision,
            expected="Version/ownership enforced; old slot released; Event moved then Closed",
            actual=ai_actual,
            evidence_location=evidence_location,
            limitations=(
                "Product-host scripted run against synthetic demo seed; not live voice; "
                "post-reschedule find_slots expectation assumes pool capacity 1" + source_note
            ),
            label=LABEL_LIVE,
            tier=TIER,
            status=STATUS_PASS if ai_ok else STATUS_FAIL,
        ),
        EvidenceRecord(
            element="C-05 (Staff native)",
            requirement=(
                "Staff visibility, native PUT reschedule/cancel, exact modified_by & retention"
            ),
            method="Staff native REST GET/PUT on separate synthetic Appointment and Event",
            tested_revision=revision,
            expected=(
                "GET 200, PUT reschedule & Closed, Event Closed, modified_by==staff_user, retained"
            ),
            actual=staff_actual,
            evidence_location=evidence_location,
            limitations="Product-host scripted run against synthetic demo seed" + source_note,
            label=LABEL_LIVE,
            tier=TIER,
            status=STATUS_PASS if staff_ok else STATUS_FAIL,
        ),
    ]
    if outcome.indeterminate_reason:
        missing = (outcome.indeterminate_reason,)
        records = [replace(r, status=STATUS_PARTIAL, missing=missing) for r in records]
    return records


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: Transport | None = None,
    runner: Runner | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        description="C-05 AI reschedule/cancel (E2E-29) and staff native lifecycle driver."
    )
    parser.add_argument("--run-id", required=True, help="run namespace, e.g. gateA-c05-1")
    parser.add_argument("--date", default="2026-12-14", help="local date YYYY-MM-DD")
    parser.add_argument("--time", default="16:00", help="initial synthetic slot HH:MM")
    parser.add_argument("--reschedule-time", default="16:30", help="target reschedule slot HH:MM")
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
    outcome = LifecycleOutcome(slot_id=s1, reschedule_slot_id=s2)

    def _write() -> int:
        revision = settings.deployed_main_sha or "not recorded (set ACC_DEPLOYED_MAIN_SHA)"
        records = build_records(outcome, str(run_dir / "c05.md"), revision)
        agg_passed, agg_status = aggregate_status(records)
        return write_driver_evidence(
            run_dir=run_dir,
            run_id=run_id,
            title=f"C-05 run {run_id}",
            md_name="c05.md",
            json_name="c05.records.json",
            records=records,
            extra_json={
                "run_id": run_id,
                "settings_source": outcome.settings_source,
                "ai_appointment": outcome.ai_appointment,
                "staff_appointment": outcome.staff_appointment,
                "operation_id": outcome.ai_resched_op,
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
        lambda: run_lifecycle(
            client,
            settings,
            contact_ref=contact,
            local_date=args.date,
            time_hhmm=args.time,
            reschedule_hhmm=args.reschedule_time,
            run_id=run_id,
            runner=runner or default_runner,
            outcome=outcome,
        ),
        _write,
    )


if __name__ == "__main__":
    raise SystemExit(main())
