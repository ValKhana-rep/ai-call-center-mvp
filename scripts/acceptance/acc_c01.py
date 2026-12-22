"""C-01: booking an already occupied slot is rejected cleanly (no duplicate Appointment/Event).

Default slot: ``2026-12-14`` at ``10:00``. The seed creates no Appointment: pass a slot that is
already occupied (see *Hub slot plan* in ``README.md``).
Verifies:
0. Precondition (readback): the slot is a valid on-grid offered slot AND is occupied
   (count of Open Appointments at that slot start >= pool capacity from Appointment Booking
   Settings, 1 in ``seed/03_appointment_booking_settings.json``).
1. ``booking.find_slots`` does not offer the occupied slot, and still returns alternatives.
2. Attempting ``booking.propose_booking`` on the occupied ``slot_id`` is rejected cleanly with
   HTTP 409 ``slot_no_longer_available`` (no confirmation issued).
3. Scoped Appointment and Event counts before and after the attempt are identical.

Usage::

    python scripts/acceptance/acc_c01.py --run-id c01-run --date 2026-12-14 --time 10:00 --dry-run
"""

from __future__ import annotations

import argparse
import datetime
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from acc_booking_config import SOURCE_NONE, SettingsUnavailable, read_booking_config
from acc_client import AcceptanceClient, Transport, new_key
from acc_config import ConfigError, Settings, require_synthetic_contact, validate_run_id
from acc_docker import DockerRefused, Runner, default_runner, require_demo_site
from acc_evidence import (
    LABEL_LIVE,
    STATUS_FAIL,
    STATUS_PARTIAL,
    STATUS_PASS,
    EvidenceError,
    EvidenceRecord,
)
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
    record_crash,
    run_then_write,
    scheduled_time_for_slot,
    slot_id_for_local,
    write_driver_evidence,
)

TIER = "product-host scripted"
ELEMENT = "C-01"
ROLES = ("trusted_runtime", "receptionist", "readback", "test_inbox")


@dataclass
class OccupiedSlotOutcome(Outcome):
    slot_id: str = ""
    precondition_met: bool = False
    offerability_indeterminate: bool = False
    precondition_detail: str = ""
    alternative_count: int = 0
    rejection_summary: str = ""
    counts_summary: str = ""
    settings_source: str = SOURCE_NONE


def plan_lines(contact_ref: str, local_date: str, time_hhmm: str) -> list[str]:
    """Dry-run plan (no network, no credentials)."""
    slot_id = slot_id_for_local(local_date, time_hhmm)
    return [
        "C-01 occupied-slot rejection probe (no network calls in dry-run)",
        "  before any call: assert_demo_site in the backend container",
        f"  contact_ref: {contact_ref} (synthetic seed contact only)",
        f"  date: {local_date}, occupied slot: {slot_id}",
        "  0 readback Appointment Booking Settings + Open count at slot >= pool capacity",
        "  1 verified_session (start_session -> verify_customer -> read_code -> verify)",
        f"  2 {FIND_SLOTS} GET [receptionist, X-AI-Session] -> {slot_id} absent, alts >= 1",
        "  3 read_counts before (Appointment, Event)",
        f"  4 {PROPOSE} [receptionist, X-AI-Session, Idempotency-Key] for {slot_id} "
        "-> expect HTTP 409 slot_no_longer_available",
        "  5 read_counts after -> must equal counts before (no duplicate Appointment or Event)",
    ]


def _parse_hhmmss(raw: object) -> datetime.timedelta | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    parts = raw.strip().split(":")
    if len(parts) not in (2, 3):
        return None
    try:
        hours = int(parts[0])
        minutes = int(parts[1])
        seconds = int(float(parts[2])) if len(parts) == 3 else 0
    except ValueError:
        return None
    return datetime.timedelta(hours=hours, minutes=minutes, seconds=seconds)


def _is_on_settings_grid(
    local_date: str,
    time_hhmm: str,
    duration_minutes: int,
    availability_rows: object,
) -> tuple[bool, str]:
    if duration_minutes <= 0:
        return False, f"invalid appointment_duration={duration_minutes}"
    if not isinstance(availability_rows, list) or not availability_rows:
        return False, "availability_of_slots is empty"
    day = datetime.date.fromisoformat(local_date)
    weekday = day.strftime("%A")
    hour, minute = (int(part) for part in time_hhmm.split(":"))
    target_td = datetime.timedelta(hours=hour, minutes=minute)
    step = datetime.timedelta(minutes=duration_minutes)

    matching_rows = 0
    for avail in availability_rows:
        if not isinstance(avail, dict) or avail.get("day_of_week") != weekday:
            continue
        matching_rows += 1
        start_td = _parse_hhmmss(avail.get("from_time"))
        end_td = _parse_hhmmss(avail.get("to_time"))
        if start_td is None or end_td is None:
            continue
        cur = start_td
        while cur + step <= end_td:
            if cur == target_td:
                return True, f"on-grid {weekday} {time_hhmm} ({duration_minutes}m)"
            cur += step
    if matching_rows == 0:
        return False, f"weekday={weekday} has no availability_of_slots rows"
    return False, f"time={time_hhmm} is off-grid for {weekday} ({duration_minutes}m)"


def run_occupied_slot_check(
    client: AcceptanceClient,
    settings: Settings,
    *,
    contact_ref: str,
    local_date: str,
    time_hhmm: str,
    run_id: str,
    now_fn: Callable[[], datetime.datetime] | None = None,
    runner: Runner | None = None,
    outcome: OccupiedSlotOutcome | None = None,
) -> OccupiedSlotOutcome:
    """Execute the C-01 occupied-slot rejection check."""
    outcome = outcome or OccupiedSlotOutcome(slot_id=slot_id_for_local(local_date, time_hhmm))
    try:
        _flow(
            client,
            settings,
            outcome,
            contact_ref,
            local_date,
            time_hhmm,
            run_id,
            now_fn=now_fn,
            runner=runner,
        )
    except Exception as exc:
        record_crash(outcome, exc)
    return outcome


def _flow(
    client: AcceptanceClient,
    settings: Settings,
    outcome: OccupiedSlotOutcome,
    contact_ref: str,
    local_date: str,
    time_hhmm: str,
    run_id: str,
    *,
    now_fn: Callable[[], datetime.datetime] | None = None,
    runner: Runner | None = None,
) -> None:
    receptionist = settings.credential("receptionist")
    readback = settings.credential("readback")

    try:
        config = read_booking_config(client, readback, settings, runner, calendar=True)
    except SettingsUnavailable as exc:
        outcome.offerability_indeterminate = True
        outcome.precondition_detail = f"INDETERMINATE: {exc}"
        outcome.check(
            "precondition: Appointment Booking Settings readable",
            False,
            outcome.precondition_detail,
        )
        return

    outcome.settings_source = config.source
    booking_cfg = config.settings
    tz_name = config.time_zone
    try:
        tz = ZoneInfo(tz_name) if tz_name else None
    except ZoneInfoNotFoundError:
        tz = None

    enabled = int(booking_cfg.get("enable_scheduling") or 0) == 1
    duration = int(booking_cfg.get("appointment_duration") or 0)
    capacity = int(booking_cfg.get("number_of_agents") or 0)
    advance_days = int(booking_cfg.get("advance_booking_days") or 0)
    holiday_list_name = str(booking_cfg.get("holiday_list") or "")

    slot_dt_str = scheduled_time_for_slot(outcome.slot_id)
    slot_naive = datetime.datetime.fromisoformat(slot_dt_str)
    if tz is not None:
        now_raw = now_fn() if now_fn else datetime.datetime.now(tz)
        now_local = now_raw.astimezone(tz) if now_raw.tzinfo else now_raw.replace(tzinfo=tz)
        slot_aware = slot_naive.replace(tzinfo=tz)
        in_future = slot_aware > now_local
        days_ahead = (slot_aware.date() - now_local.date()).days
        in_window = advance_days == 0 or days_ahead <= advance_days
    else:
        in_future = False
        in_window = False
        days_ahead = -1

    is_holiday = False
    holiday_ok = bool(holiday_list_name) and config.holidays is not None
    if holiday_ok:
        is_holiday = any(
            isinstance(h, dict)
            and str(h.get("holiday_date", "")) == local_date
            and int(h.get("is_half_day") or 0) == 0
            for h in config.holidays or []
        )

    on_grid, grid_detail = _is_on_settings_grid(
        local_date, time_hhmm, duration, booking_cfg.get("availability_of_slots")
    )
    open_at_slot = client.get_count(
        "Appointment",
        {"scheduled_time": slot_dt_str, "status": "Open"},
        readback,
    )
    offerable = (
        enabled
        and capacity >= 1
        and tz is not None
        and in_future
        and in_window
        and holiday_ok
        and not is_holiday
        and on_grid
    )
    precond_ok = offerable and open_at_slot >= capacity
    detail_msg = (
        f"enabled={enabled}, tz={tz_name!r}, in_future={in_future}, in_window={in_window} "
        f"(days_ahead={days_ahead}, max={advance_days}), holiday_list={holiday_list_name!r}, "
        f"is_holiday={is_holiday}, {grid_detail}, open_at_slot={open_at_slot}, capacity={capacity}"
    )
    outcome.precondition_met = precond_ok
    outcome.offerability_indeterminate = not offerable
    outcome.precondition_detail = (
        detail_msg
        if precond_ok
        else f"INDETERMINATE: {detail_msg}"
        if not offerable
        else detail_msg
    )
    outcome.check(
        "precondition: slot is valid future on-grid offered slot and occupied (>= pool capacity)",
        precond_ok,
        outcome.precondition_detail,
    )
    if not precond_ok:
        return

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
        f"before={before.appointments_for_contact_slot}/{before.events_in_slot}/"
        f"{before.events_total}, "
        f"after={after.appointments_for_contact_slot}/{after.events_in_slot}/{after.events_total}"
    )
    outcome.check(
        "Appointment and Event counts unchanged after occupied-slot rejection",
        before == after,
        outcome.counts_summary,
    )
    outcome.completed = True


def build_records(
    outcome: OccupiedSlotOutcome, evidence_location: str, revision: str
) -> list[EvidenceRecord]:
    passed = outcome.passed
    indeterminate = (
        not outcome.completed
        and outcome.offerability_indeterminate
        and bool(outcome.precondition_detail)
    )
    if passed:
        status = STATUS_PASS
        missing: tuple[str, ...] = ()
    elif indeterminate:
        status = STATUS_PARTIAL
        missing = (outcome.precondition_detail,)
    else:
        status = STATUS_FAIL
        missing = ()
    actual = (
        f"slot={outcome.slot_id} omitted from find_slots "
        f"(alternatives={outcome.alternative_count}); "
        f"propose_booking={outcome.rejection_summary}; counts: {outcome.counts_summary}"
        if passed
        else "failed checks: " + ", ".join(outcome.failed() or ["incomplete"])
    )
    return [
        EvidenceRecord(
            element=ELEMENT,
            requirement=(
                "Occupied slot booking rejected cleanly with alternatives and no duplicates"
            ),
            method="Readback slot-precondition check + scripted API call against occupied slot",
            tested_revision=revision,
            expected=(
                "Slot on-grid & occupied; find_slots omits it & lists alternatives; "
                "propose_booking returns 409 slot_no_longer_available; counts unchanged"
            ),
            actual=actual,
            evidence_location=evidence_location,
            limitations=(
                "Product-host scripted run against synthetic demo seed; not live voice; "
                f"booking settings source: {outcome.settings_source}"
            ),
            label=LABEL_LIVE,
            tier=TIER,
            status=status,
            missing=missing,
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
    outcome = OccupiedSlotOutcome(slot_id=slot_id_for_local(args.date, args.time))

    def _write() -> int:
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
                "settings_source": outcome.settings_source,
                "precondition_met": outcome.precondition_met,
                "completed": outcome.completed,
                "status": records[0].status,
                "checks": [c.__dict__ for c in outcome.checks],
            },
            settings=settings,
            outcome=outcome,
            passed=outcome.passed,
        )

    return run_then_write(
        outcome,
        lambda: run_occupied_slot_check(
            client,
            settings,
            contact_ref=contact,
            local_date=args.date,
            time_hhmm=args.time,
            run_id=run_id,
            runner=runner or default_runner,
            outcome=outcome,
        ),
        _write,
    )


if __name__ == "__main__":
    raise SystemExit(main())
