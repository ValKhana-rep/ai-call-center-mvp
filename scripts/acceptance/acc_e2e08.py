"""E2E-08: scripted booking plus identical replay against the real endpoints (no mocks).

Covers docs/08 step 11 and the scripted replay section of the draft runbook (decided 2026-12-03):
the register row ``E2E-08 (C)`` is ``LIVE - product-host scripted``.
The run is not live-voice evidence.

Flow (each call is a real published method on the host site; keyed calls carry a fresh uuid4
``Idempotency-Key``, see ``acc_client.METHOD_RULES``):
  1. ``session.start_session`` (trusted runtime, keyed) opens an anonymous session.
  2. ``verification.verify_customer`` (receptionist, bound session) starts a challenge for a
     synthetic seed contact (``@example.test`` only; anything else is refused before any call).
  3. ``verification.list_test_messages`` (test inbox user) reads the simulated code.
  4. ``verification.complete_verification`` (trusted runtime, keyed) verifies and rotates the
     session.
  5. ``booking.find_slots`` (receptionist) lists free slots on the chosen date; one slot is taken.
  6. ``booking.propose_booking`` (receptionist, keyed) records a pending confirmation.
  7. ``booking.confirm_booking_choice`` (trusted runtime) records the customer's assent.
  8. ``booking.book`` (receptionist, keyed) commits the Appointment and its Event.
  9. The identical ``booking.book`` request, same Idempotency-Key, same session and token: the
     replay.

Assertions (a failed or missing one is recorded as a failure, never an early exit 0):
* the original commits and returns ``appointment_id`` and ``calendar_event_id``;
* the replay returns the same committed result (operation id and the whole result body);
* counts, taken with the filters main uses (Appointment by ``ai_operation``; Event by subject and
  slot start time and in total; open Appointments for the resource) plus a scoped count across ALL
  Appointment statuses for the synthetic contact and the slot: one Appointment and one new Event
  after the original, and NO change at all after the replay, so a second Event with any other name,
  or an extra Appointment in any status, is caught;
* the persisted Appointment links to the returned Event (``calendar_event``) and to the booking
  operation (``ai_operation`` equals the envelope ``operation_id``, as
  ``booking.insert_appointment``
  writes it);
* a snapshot of ``modified`` and the booking fields of the Appointment and its Event is identical
  before and after the replay, so an edit to an existing record is caught;
* a snapshot of the booking confirmation record (status, consumed and revoked timestamps, the
  consuming operation, ``modified``) is identical before and after the replay, so a replay that
  touches or re-consumes the confirmation is caught.

Residue: the run leaves one ``Open`` Appointment and its Event (and an AI Session) on the demo site.
``reset_demo`` deletes nothing (docs/08); only a baseline backup restore removes them.

The operation id (docs/08 step 11) goes in the evidence. The confirmation token, session
credential, verification code and Idempotency-Key live in memory only; they are never written, and
the evidence writer scans for them. Appointment names are masked ``APMT-<redacted>-NNNN``.

Usage::

    python scripts/acceptance/acc_e2e08.py --run-id RUN --date 2026-12-14 --dry-run
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from acc_client import AcceptanceClient, ContractError, Transport, new_key
from acc_config import (
    ENV_FILE_VAR,
    ConfigError,
    Settings,
    load_settings,
    require_synthetic_contact,
    validate_run_id,
)
from acc_docker import DockerRefused, Runner, default_runner, require_demo_site
from acc_envelope import mask_appointment_name
from acc_evidence import (
    LABEL_LIVE,
    STATUS_FAIL,
    STATUS_PASS,
    EvidenceError,
    EvidenceRecord,
    digest,
    prepare_run_dir,
    render_json,
    render_markdown,
    validate_records,
    write_bundle,
)
from acc_flow import (
    BOOK,
    COMPLETE_VERIFICATION,
    CONFIRM,
    CONFIRMATION_FIELDS,
    DEFAULT_CONTACT,
    FIND_SLOTS,
    PROPOSE,
    READ_CODE,
    RESOURCE_ID,
    SERVICE_CODE,
    SESSION_START,
    VERIFY_CUSTOMER,
    Outcome,
    appointment_links,
    confirm,
    confirmation_consumed,
    pick_slot,
    propose,
    read_counts,
    read_record_state,
    row,
    verified_session,
)

TIER = "product-host scripted"
ELEMENT = "E2E-08 (C)"
ROLES = ("trusted_runtime", "receptionist", "readback", "test_inbox")


@dataclass
class ReplayOutcome(Outcome):
    """What the run observed. Holds no secrets in its evidence fields."""

    appointment: str = ""
    operation_id: str = ""
    calendar_event: str = ""
    state_fingerprint: str = ""
    counts: str = ""


def plan_lines(contact_ref: str, local_date: str, slot_index: int) -> list[str]:
    """Human-readable plan for ``--dry-run``. Names the calls and the assertions, not any values."""
    return [
        "E2E-08 scripted booking plus identical replay (no network calls in dry-run)",
        "  before any call: the site must be the marked, allowlisted demo site "
        "(seeding.assert_demo_site via bench execute in the backend container)",
        f"  contact_ref: {contact_ref} (synthetic seed contact, @example.test only)",
        f"  date: {local_date}, service_code: {SERVICE_CODE}, resource: {RESOURCE_ID}",
        f"  slot choice: index {slot_index} of the free slots returned",
        f"  1 {SESSION_START} [trusted_runtime, Idempotency-Key]",
        f"  2 {VERIFY_CUSTOMER} [receptionist, X-AI-Session]",
        f"  3 {READ_CODE} [test_inbox]",
        f"  4 {COMPLETE_VERIFICATION} [trusted_runtime, Idempotency-Key]",
        f"  5 {FIND_SLOTS} GET [receptionist, X-AI-Session]",
        f"  6 {PROPOSE} [receptionist, X-AI-Session, Idempotency-Key]",
        f"  7 {CONFIRM} [trusted_runtime, X-AI-Session]",
        f"  8 {BOOK} [receptionist, X-AI-Session, Idempotency-Key] -> original",
        f"  9 {BOOK} identical body, same key, same session -> replay",
        "  assert: original committed with appointment_id and calendar_event_id",
        "  assert: replay returns the same operation id and result body",
        "  assert: Appointment (ai_operation; contact+slot across all statuses) and Event "
        "(subject, start, total) counts: +1/+1 after the original, unchanged after the replay",
        "  assert: the persisted Appointment links to the returned Event and to the operation id",
        "  assert: modified timestamps and booking fields of the Appointment and Event unchanged "
        "by the replay",
        "  assert: the booking confirmation record (status, consumed, modified) unchanged by the "
        "replay",
        "  evidence records: operation id, masked Appointment, counts, record fingerprints",
    ]


def run_booking_replay(
    client: AcceptanceClient,
    settings: Settings,
    *,
    contact_ref: str,
    local_date: str,
    slot_index: int,
    run_id: str,
) -> ReplayOutcome:
    """Execute the flow against the real endpoints and return the assertions it made."""
    outcome = ReplayOutcome()
    try:
        _flow(client, settings, outcome, contact_ref, local_date, slot_index, run_id)
    except (RuntimeError, ValueError) as exc:
        # A read failed (``RuntimeError``) or answered something that is not JSON (``ValueError``,
        # including ``JSONDecodeError``): record it and keep the outcome, so the evidence, with any
        # committed operation id, is still written before exit 1.
        detail = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        outcome.check("run completed without a read failure", False, detail)
    return outcome


def _flow(
    client: AcceptanceClient,
    settings: Settings,
    outcome: ReplayOutcome,
    contact_ref: str,
    local_date: str,
    slot_index: int,
    run_id: str,
) -> ReplayOutcome:
    trusted = settings.credential("trusted_runtime")
    receptionist = settings.credential("receptionist")
    readback = settings.credential("readback")

    session_token = verified_session(
        client, settings, outcome, contact_ref=contact_ref, ref=f"acc-e2e08-{run_id}"
    )
    if session_token is None:
        return outcome
    slot_id = pick_slot(
        client, receptionist, outcome, session_token, local_date=local_date, slot_index=slot_index
    )
    if slot_id is None:
        return outcome
    proposal = propose(client, receptionist, outcome, session_token, slot_id)
    if proposal is None:
        return outcome
    if not confirm(client, trusted, outcome, session_token, proposal.confirmation_token):
        return outcome

    before = read_counts(
        client, readback, operation_id=None, slot_id=slot_id, contact_ref=contact_ref
    )
    book_key = new_key()
    outcome.hold(book_key)
    book_params = {"slot_id": slot_id, "confirmation_token": proposal.confirmation_token}
    original = client.call(
        BOOK,
        http_method="POST",
        principal=receptionist,
        session_token=session_token,
        idempotency_key=book_key,
        params=book_params,
    )
    outcome.check("original booking commits", original.succeeded, original.summary())
    appointment_id = original.data.get("appointment_id")
    event_id = original.data.get("calendar_event_id")
    has_ids = (
        isinstance(appointment_id, str)
        and bool(appointment_id)
        and isinstance(event_id, str)
        and bool(event_id)
    )
    if not original.succeeded:
        return outcome  # already recorded as "original booking commits"
    outcome.check(
        "book response carries appointment_id and calendar_event_id",
        has_ids,
        "ids present" if has_ids else "an id is missing from the book response",
    )
    if original.succeeded and not original.operation_id:
        outcome.check("book response carries operation_id", False, "operation_id is missing")
    if not (has_ids and original.operation_id):
        return outcome
    if not (isinstance(appointment_id, str) and isinstance(event_id, str)):
        return outcome  # unreachable: has_ids guarantees both are non-empty strings
    outcome.appointment = mask_appointment_name(appointment_id)
    outcome.operation_id = original.operation_id
    outcome.calendar_event = event_id

    after_original = read_counts(
        client,
        readback,
        operation_id=original.operation_id,
        slot_id=slot_id,
        contact_ref=contact_ref,
    )
    outcome.check(
        "original creates exactly one Appointment (any status, contact and slot) and one new Event",
        after_original.appointments_for_operation == 1
        and after_original.appointments_for_contact_slot == before.appointments_for_contact_slot + 1
        and after_original.events_in_slot == before.events_in_slot + 1
        and after_original.events_total == before.events_total + 1,
        f"before {before.summary()}; after {after_original.summary()}",
    )
    outcome.check(
        "original raises open Appointments for the resource by one",
        after_original.open_for_resource == before.open_for_resource + 1,
        f"before={before.open_for_resource} after={after_original.open_for_resource}",
    )
    state_before = read_record_state(
        client, readback, appointment_id=appointment_id, event_id=event_id
    )
    outcome.check(
        "Appointment and Event records can be read back",
        state_before is not None,
        "snapshot taken" if state_before else "read-only identity could not read the records",
    )
    if state_before is None:
        return outcome
    linked, link_detail = appointment_links(
        state_before.appointment, operation_id=original.operation_id, event_id=event_id
    )
    outcome.check(
        "persisted Appointment links to the returned Event and to the booking operation",
        linked,
        link_detail,
    )
    confirmation_scope = {"proposal_operation": proposal.operation_id}
    confirmation_before = (
        row(client, readback, "AI Confirmation", confirmation_scope, CONFIRMATION_FIELDS)
        if proposal.operation_id
        else None
    )
    outcome.check(
        "the booking confirmation record can be read back before the replay",
        confirmation_before is not None,
        "snapshot taken"
        if confirmation_before
        else "the proposal operation id is missing or the read-only identity could not read it",
    )
    if confirmation_before is None:
        return outcome
    # The replay is only meaningful if the ORIGINAL booking consumed the confirmation, the way the
    # product does (same rules as E2E-24); otherwise "unchanged by the replay" proves nothing.
    consumed, consumed_detail = confirmation_consumed(confirmation_before, original.operation_id)
    outcome.check(
        "the original booking consumed the confirmation (consumed by the booking operation)",
        consumed,
        consumed_detail,
    )
    if not consumed:
        outcome.notes.append(
            "The replay was NOT sent: the consumed-confirmation precondition failed."
        )
        return outcome

    replay = client.call(
        BOOK,
        http_method="POST",
        principal=receptionist,
        session_token=session_token,
        idempotency_key=book_key,
        params=book_params,
    )
    outcome.check("replay returns a committed result", replay.succeeded, replay.summary())
    outcome.check(
        "replay returns the same operation id and result",
        replay.succeeded
        and replay.operation_id == original.operation_id
        and replay.data == original.data,
        "compared operation id and result body",
    )

    after_replay = read_counts(
        client,
        readback,
        operation_id=original.operation_id,
        slot_id=slot_id,
        contact_ref=contact_ref,
    )
    outcome.counts = f"before {before.summary()}; original {after_original.summary()}; " + (
        f"replay {after_replay.summary()}"
    )
    outcome.check(
        "replay changes no count (Appointment by operation and by contact+slot, Event, capacity)",
        after_replay == after_original,
        f"original {after_original.summary()}; replay {after_replay.summary()}",
    )
    state_after = read_record_state(
        client, readback, appointment_id=appointment_id, event_id=event_id
    )
    unchanged = state_after is not None and state_after == state_before
    outcome.check(
        "replay edits neither the Appointment nor the Event (modified and fields identical)",
        unchanged,
        f"fingerprint before={state_before.fingerprint} after="
        f"{state_after.fingerprint if state_after else 'unreadable'}",
    )
    confirmation_after = row(
        client, readback, "AI Confirmation", confirmation_scope, CONFIRMATION_FIELDS
    )
    outcome.check(
        "replay leaves the booking confirmation record unchanged (status, consumed, modified)",
        confirmation_after == confirmation_before,
        f"fingerprint before={digest({'v': confirmation_before})} after="
        f"{digest({'v': confirmation_after}) if confirmation_after else 'unreadable'}",
    )
    outcome.state_fingerprint = state_before.fingerprint
    outcome.completed = True
    return outcome


def build_records(outcome: ReplayOutcome, run_location: str, revision: str) -> list[EvidenceRecord]:
    """One register row for E2E-08 with the observed checks."""
    failed = outcome.failed()
    if outcome.passed:
        status = STATUS_PASS
        actual = (
            f"All {len(outcome.checks)} checks passed; operation {outcome.operation_id}; "
            f"appointment {outcome.appointment}; record fingerprint {outcome.state_fingerprint}; "
            f"{outcome.counts}"
        )
    else:
        status = STATUS_FAIL
        reason = "; ".join(failed) if failed else "flow did not complete"
        actual = "Failed: " + reason
        if outcome.operation_id:
            actual += f" (operation {outcome.operation_id})"
    return [
        EvidenceRecord(
            element=ELEMENT,
            requirement="Retried booking with same request ID: same result, no duplicate",
            method="Scripted booking, then identical replay under the original key, real endpoints",
            tested_revision=revision,
            expected=(
                "Original succeeds; replay gives the contract-specified outcome; "
                "no duplicate or extra mutation; persisted records support the result"
            ),
            actual=actual,
            evidence_location=run_location,
            limitations=(
                "Scripted product-host evidence; not live-voice replay. "
                "Confirmation token, session credential and key are held in memory only and are "
                "not recorded. Counts are site-wide for Event, so a concurrent unrelated Event "
                "during the replay window would be reported as a failure. Residue: one Open "
                "Appointment with its Event and an AI Session stay on the demo site; reset_demo "
                "deletes nothing (docs/08), only a baseline backup restore removes them."
            ),
            label=LABEL_LIVE,
            tier=TIER,
            status=status,
        )
    ]


def main(
    argv: list[str] | None = None,
    *,
    transport: Transport | None = None,
    runner: Runner | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="E2E-08 scripted booking plus replay.")
    parser.add_argument("--run-id", required=True, help="run namespace, e.g. e2e08-20261214a")
    parser.add_argument(
        "--date", required=True, help="local date YYYY-MM-DD inside the booking window"
    )
    parser.add_argument("--contact", default=DEFAULT_CONTACT, help="synthetic contact reference")
    parser.add_argument("--slot-index", type=int, default=0, help="which free slot to book")
    parser.add_argument(
        "--dry-run", action="store_true", help="print the plan; no network, no creds"
    )
    args = parser.parse_args(argv)

    try:
        run_id = validate_run_id(args.run_id)
        datetime.date.fromisoformat(args.date)
        contact = require_synthetic_contact(args.contact)
    except (ConfigError, EvidenceError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.slot_index < 0:
        print("error: --slot-index must be >= 0", file=sys.stderr)
        return 2

    if args.dry_run:
        print("\n".join(plan_lines(contact, args.date, args.slot_index)))
        return 0

    try:
        env_file = os.environ.get(ENV_FILE_VAR)
        env_text = Path(env_file).read_text(encoding="utf-8") if env_file else None
        settings = load_settings(os.environ, env_file_text=env_text, roles=ROLES)
        names = ("e2e08.md", "e2e08.records.json")
        run_dir = prepare_run_dir(settings.evidence_root / run_id, names)  # before any call
        require_demo_site(runner or default_runner, settings)  # before any credential is sent
    except (ConfigError, EvidenceError, DockerRefused, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    client = AcceptanceClient(settings.base_url, transport=transport)
    try:
        outcome = run_booking_replay(
            client,
            settings,
            contact_ref=contact,
            local_date=args.date,
            slot_index=args.slot_index,
            run_id=run_id,
        )
    except (RuntimeError, ValueError, ContractError) as exc:
        print(f"error: run stopped on a read failure: {exc}", file=sys.stderr)
        return 1
    revision = settings.deployed_main_sha or "not recorded (set ACC_DEPLOYED_MAIN_SHA)"
    records = build_records(outcome, str(run_dir / "e2e08.md"), revision)
    problems = validate_records(records)
    if problems:
        print("error: " + "; ".join(problems), file=sys.stderr)
        return 2
    files = {
        "e2e08.md": render_markdown(records, title=f"E2E-08 run {run_id}"),
        "e2e08.records.json": render_json(
            records,
            {
                "run_id": run_id,
                "operation_id": outcome.operation_id,
                "completed": outcome.completed,
                "status": records[0].status,
                "checks": [check.__dict__ for check in outcome.checks],
            },
        ),
    }
    secrets = [v for cred in settings.credentials.values() for v in cred.secret_values()]
    try:
        write_bundle(run_dir, files, secret_values=[*secrets, *outcome.held])
    except EvidenceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "run_id": run_id,
                "passed": outcome.passed,
                "status": records[0].status,
                "checks": len(outcome.checks),
                "operation_id": outcome.operation_id,
            }
        )
    )
    return 0 if outcome.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
