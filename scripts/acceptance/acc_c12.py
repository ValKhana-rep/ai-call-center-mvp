"""C-12: staff-leg race (staff reschedule racing an AI confirmation on the same slot).

Flow:
1. Book a synthetic appointment A1 at ``--source-time`` (default ``11:00``) so staff has an open
   appointment to reschedule.
2. Prepare an AI booking proposal + confirmation for ``--target-time`` (default ``11:30``).
3. Snapshot Appointment and Event counts for ``target_slot``.
4. Release both legs simultaneously at a ``threading.Barrier(2)`` and capture send/recv timestamps:
   - Staff leg: ``PUT /api/resource/Appointment/<A1>`` with ``scheduled_time`` = ``target_slot``.
   - AI leg: ``POST /api/method/ai_call_center.api.booking.book`` with ``target_slot`` and
     ``confirmation_token``.
5. Assert:
   - Client request windows overlapped (otherwise INDETERMINATE, never PASS);
   - Exactly one leg wins (``staff_won ^ ai_won``);
   - Losing AI leg gets 409 ``slot_no_longer_available``; losing staff leg gets native capacity
     refusal (HTTP 417 ``ValidationError`` with ``Time slot is not available``);
   - Winner's Appointment and linked Event match ``target_slot``; source appointment stays at
     ``source_slot`` (``Open``) when staff loses; ``events_in_slot`` delta == +1.

Usage::

    python scripts/acceptance/acc_c12.py --run-id c12-run --date 2026-12-14 --dry-run
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from acc_client import AcceptanceClient, Transport, new_key, resource_path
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
    book_slot_for_setup,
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
ELEMENT = "C-12"
ROLES = ("trusted_runtime", "receptionist", "readback", "test_inbox", "staff")
NATIVE_CAPACITY_ERROR = "Time slot is not available"


@dataclass
class StaffRaceOutcome(Outcome):
    source_slot_id: str = ""
    target_slot_id: str = ""
    winner: str = ""
    staff_http: int = 0
    ai_summary: str = ""
    counts_summary: str = ""
    overlap_observed: bool = False
    request_windows: list[dict[str, object]] = field(default_factory=list)


def plan_lines(contact_ref: str, local_date: str, source_hhmm: str, target_hhmm: str) -> list[str]:
    s_slot = slot_id_for_local(local_date, source_hhmm)
    t_slot = slot_id_for_local(local_date, target_hhmm)
    return [
        "C-12 staff-leg vs AI-leg race on the same slot (no network in dry-run)",
        "  before any call: assert_demo_site in the backend container",
        f"  contact_ref: {contact_ref}, source slot: {s_slot}, contended target slot: {t_slot}",
        f"  1 setup: book synthetic Appointment A1 at {s_slot}",
        f"  2 setup: verified session + propose_booking + confirm_booking_choice for {t_slot}",
        "  3 read_counts before for target slot",
        f"  4 barrier-sync 2 legs: staff PUT Appointment/<A1> -> {t_slot} vs AI booking.book",
        "  5 assert: overlapping windows, 1 winner, native 417 / 409 loser, Event synced, +1",
    ]


def _extract_frappe_messages(parsed: dict[str, object]) -> list[str]:
    messages: list[str] = []
    exc_msg = parsed.get("exception")
    if isinstance(exc_msg, str) and exc_msg:
        messages.append(exc_msg)
    raw_server = parsed.get("_server_messages")
    server_list: list[object] = []
    if isinstance(raw_server, str) and raw_server:
        try:
            decoded = json.loads(raw_server)
            if isinstance(decoded, list):
                server_list = decoded
        except ValueError:
            pass
    elif isinstance(raw_server, list):
        server_list = raw_server
    for entry in server_list:
        if isinstance(entry, dict):
            msg = entry.get("message")
            if isinstance(msg, str):
                messages.append(msg)
        elif isinstance(entry, str):
            try:
                inner = json.loads(entry)
                if isinstance(inner, dict) and isinstance(inner.get("message"), str):
                    messages.append(inner["message"])
                    continue
            except ValueError:
                pass
            messages.append(entry)
    return messages


_HTML_TAG_RE = re.compile(r"<[^>]+>")
_EXC_PREFIX_RE = re.compile(r"^(?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*(?:Error|Exception):\s*")


def _normalize_frappe_message(raw: str) -> str:
    text = html.unescape(_HTML_TAG_RE.sub("", raw)).strip()
    return _EXC_PREFIX_RE.sub("", text).strip()


def _is_native_capacity_refusal(http_status: int, body: str) -> bool:
    if http_status != 417:
        return False
    try:
        parsed = json.loads(body)
    except ValueError:
        return False
    # Frappe may omit exc_type when traceback access is not allowed; if present it must match.
    if not isinstance(parsed, dict) or parsed.get("exc_type", "ValidationError") != (
        "ValidationError"
    ):
        return False
    return any(
        _normalize_frappe_message(msg) == NATIVE_CAPACITY_ERROR
        for msg in _extract_frappe_messages(parsed)
    )


def run_staff_race(
    client: AcceptanceClient,
    settings: Settings,
    *,
    contact_ref: str,
    local_date: str,
    source_hhmm: str,
    target_hhmm: str,
    run_id: str,
    outcome: StaffRaceOutcome | None = None,
) -> StaffRaceOutcome:
    """Execute the C-12 staff reschedule vs AI booking race."""
    outcome = outcome or StaffRaceOutcome(
        source_slot_id=slot_id_for_local(local_date, source_hhmm),
        target_slot_id=slot_id_for_local(local_date, target_hhmm),
    )
    try:
        _flow(client, settings, outcome, contact_ref, run_id)
    except Exception as exc:
        record_crash(outcome, exc)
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
    staff_apmt_id, staff_event_id, _ = setup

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

    source_dt = scheduled_time_for_slot(outcome.source_slot_id)
    target_dt = scheduled_time_for_slot(outcome.target_slot_id)
    barrier = threading.Barrier(2)

    def _staff_leg() -> tuple[int, str, float, float]:
        barrier.wait(timeout=30.0)
        t_send = time.perf_counter()
        status, body = client.put_native(
            resource_path("Appointment", staff_apmt_id),
            {"scheduled_time": target_dt},
            staff,
        )
        t_recv = time.perf_counter()
        return status, body, t_send, t_recv

    def _ai_leg() -> tuple[Envelope, float, float]:
        barrier.wait(timeout=30.0)
        t_send = time.perf_counter()
        env = client.call(
            BOOK,
            http_method="POST",
            principal=receptionist,
            session_token=ai_session,
            idempotency_key=book_key,
            params={
                "slot_id": outcome.target_slot_id,
                "confirmation_token": proposal.confirmation_token,
            },
        )
        t_recv = time.perf_counter()
        outcome.note_created(
            env.data.get("appointment_id"),
            env.data.get("calendar_event_id"),
            outcome.target_slot_id,
        )
        return env, t_send, t_recv

    with ThreadPoolExecutor(max_workers=2) as pool:
        staff_fut = pool.submit(_staff_leg)
        ai_fut = pool.submit(_ai_leg)
        staff_http, staff_body, staff_send, staff_recv = staff_fut.result()
        ai_env, ai_send, ai_recv = ai_fut.result()

    outcome.request_windows = [
        {"leg": "staff", "send": staff_send, "recv": staff_recv},
        {"leg": "ai", "send": ai_send, "recv": ai_recv},
    ]
    outcome.overlap_observed = windows_overlap([(staff_send, staff_recv), (ai_send, ai_recv)])
    outcome.check(
        "client request windows overlapped",
        outcome.overlap_observed,
        f"overlap={outcome.overlap_observed}",
    )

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
        ai_clean_conflict = ai_env.http_status == 409 and ai_env.code == "slot_no_longer_available"
        outcome.check(
            "losing AI leg received 409 slot_no_longer_available",
            ai_clean_conflict,
            outcome.ai_summary,
        )
        moved_apmt = row(
            client,
            readback,
            "Appointment",
            staff_apmt_id,
            ("calendar_event", "status", "scheduled_time"),
        )
        moved_event = row(client, readback, "Event", staff_event_id, ("starts_on", "status"))
        winner_ok = (
            moved_apmt is not None
            and moved_apmt.get("status") == "Open"
            and str(moved_apmt.get("scheduled_time", "")).startswith(target_dt[:16])
            and moved_apmt.get("calendar_event") == staff_event_id
            and moved_event is not None
            and moved_event.get("status") == "Open"
            and str(moved_event.get("starts_on", "")).startswith(target_dt[:16])
        )
        outcome.check(
            "staff winner Appointment and linked Event moved to target slot",
            winner_ok,
            f"apmt={moved_apmt}, event={moved_event}",
        )
    elif ai_won and not staff_won:
        apmt = ai_env.data.get("appointment_id")
        ev_id = ai_env.data.get("calendar_event_id")
        op_id = ai_env.operation_id
        outcome.winner = f"ai ({mask_appointment_name(str(apmt or ''))})"
        staff_native_refusal = _is_native_capacity_refusal(staff_http, staff_body)
        outcome.check(
            "losing staff leg received native capacity refusal (417 Time slot is not available)",
            staff_native_refusal,
            f"staff_http={staff_http}, body={staff_body[:160]}",
        )
        ai_apmt = (
            row(
                client,
                readback,
                "Appointment",
                str(apmt),
                ("ai_operation", "calendar_event", "status", "scheduled_time"),
            )
            if isinstance(apmt, str) and apmt
            else None
        )
        ai_event = (
            row(client, readback, "Event", str(ev_id), ("starts_on", "status"))
            if isinstance(ev_id, str) and ev_id
            else None
        )
        linked, link_detail = (
            appointment_links(ai_apmt, operation_id=str(op_id or ""), event_id=str(ev_id or ""))
            if ai_apmt is not None
            else (False, "winner appointment missing")
        )
        winner_ok = (
            linked
            and ai_apmt is not None
            and ai_apmt.get("status") == "Open"
            and str(ai_apmt.get("scheduled_time", "")).startswith(target_dt[:16])
            and ai_event is not None
            and ai_event.get("status") == "Open"
            and str(ai_event.get("starts_on", "")).startswith(target_dt[:16])
        )
        outcome.check(
            "AI winner Appointment and linked Event persisted at target slot",
            winner_ok,
            f"{link_detail}, event={ai_event}",
        )
        src_apmt = row(
            client,
            readback,
            "Appointment",
            staff_apmt_id,
            ("calendar_event", "status", "scheduled_time"),
        )
        src_event = row(client, readback, "Event", staff_event_id, ("starts_on", "status"))
        src_ok = (
            src_apmt is not None
            and src_apmt.get("status") == "Open"
            and src_apmt.get("calendar_event") == staff_event_id
            and str(src_apmt.get("scheduled_time", "")).startswith(source_dt[:16])
            and src_event is not None
            and src_event.get("status") == "Open"
            and str(src_event.get("starts_on", "")).startswith(source_dt[:16])
        )
        outcome.check(
            "source appointment and Event remained Open at source slot when staff lost",
            src_ok,
            f"src_apmt={src_apmt}, src_event={src_event}",
        )

    after = read_counts(
        client, readback, operation_id=None, slot_id=outcome.target_slot_id, contact_ref=contact_ref
    )
    target_delta = after.appointments_for_contact_slot - before.appointments_for_contact_slot
    events_delta = after.events_in_slot - before.events_in_slot
    outcome.counts_summary = (
        f"target_contact_slot={before.appointments_for_contact_slot}->"
        f"{after.appointments_for_contact_slot}, "
        f"events_slot={before.events_in_slot}->{after.events_in_slot}"
    )
    outcome.check(
        "no double booking on contended target slot (apmt delta == 1, events delta == 1)",
        target_delta == 1 and events_delta == 1,
        outcome.counts_summary,
    )
    outcome.completed = True


def build_records(
    outcome: StaffRaceOutcome, evidence_location: str, revision: str
) -> list[EvidenceRecord]:
    passed = outcome.passed
    non_overlap_only = (
        outcome.completed
        and not outcome.overlap_observed
        and outcome.failed() == ["client request windows overlapped"]
    )
    if passed:
        status = STATUS_PASS
        missing: tuple[str, ...] = ()
    elif non_overlap_only:
        status = STATUS_PARTIAL
        missing = ("INDETERMINATE: client request windows did not overlap",)
    else:
        status = STATUS_FAIL
        missing = ()

    actual = (
        f"winner={outcome.winner}, slot={outcome.target_slot_id}, "
        f"staff_http={outcome.staff_http}, ai={outcome.ai_summary}, "
        f"overlap={outcome.overlap_observed}, counts=({outcome.counts_summary})"
        if passed
        else "failed checks: " + ", ".join(outcome.failed() or ["incomplete"])
    )
    limitations = (
        "Product-host scripted race against synthetic demo seed; client barriers and "
        "send/receive timestamps show client-side request window overlap only and cannot prove "
        "server-side execution overlap"
    )
    return [
        EvidenceRecord(
            element=ELEMENT,
            requirement="Staff reschedule racing AI booking on same slot yields 1 winner, +1 Event",
            method="Barrier-synchronized 2-way race: staff native PUT vs AI booking.book",
            tested_revision=revision,
            expected=(
                "Overlapping client windows; 1 winner, native 417 / 409 loser, Event synced, "
                "+1 Appointment and +1 Event in slot"
            ),
            actual=actual,
            evidence_location=evidence_location,
            limitations=limitations,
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
    parser = argparse.ArgumentParser(description="C-12 staff-leg vs AI-leg race driver.")
    parser.add_argument("--run-id", required=True, help="run namespace, e.g. gateA-c12-1")
    parser.add_argument("--date", default="2026-12-14", help="local date YYYY-MM-DD")
    parser.add_argument("--source-time", default="11:00", help="initial staff appointment HH:MM")
    parser.add_argument("--target-time", default="11:30", help="contended target slot HH:MM")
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
    outcome = StaffRaceOutcome(source_slot_id=s1, target_slot_id=s2)

    def _write() -> int:
        revision = settings.deployed_main_sha or "not recorded (set ACC_DEPLOYED_MAIN_SHA)"
        records = build_records(outcome, str(run_dir / "c12.md"), revision)
        agg_passed, agg_status = aggregate_status(records)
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
                "overlap_observed": outcome.overlap_observed,
                "request_windows": outcome.request_windows,
                "winner": outcome.winner,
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
        lambda: run_staff_race(
            client,
            settings,
            contact_ref=contact,
            local_date=args.date,
            source_hhmm=args.source_time,
            target_hhmm=args.target_time,
            run_id=run_id,
            outcome=outcome,
        ),
        _write,
    )


if __name__ == "__main__":
    raise SystemExit(main())
