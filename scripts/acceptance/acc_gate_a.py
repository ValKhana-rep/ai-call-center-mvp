"""Shared helpers for Gate A acceptance drivers (C-01, C-02/C-07, C-05, C-12, Frappe boundary)."""

from __future__ import annotations

import datetime
import json
import os
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from acc_client import AcceptanceClient, ReadRefused, new_key
from acc_config import (
    BASE_URL_VAR,
    ENV_FILE_VAR,
    ConfigError,
    Settings,
    load_settings,
)
from acc_evidence import (
    NON_PASSING_LABELS,
    STATUS_FAIL,
    STATUS_PARTIAL,
    STATUS_PASS,
    STATUS_PENDING,
    EvidenceError,
    EvidenceRecord,
    prepare_run_dir,
    render_json,
    render_markdown,
    validate_records,
    write_bundle,
)
from acc_flow import BOOK, Outcome, confirm, propose, verified_session

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
DEFAULT_SERVICE_CODE = "sunrise-sound-bath"  # S3-1 catalogue (service_catalogue.SPA_SERVICES)
_SLOT_RE = re.compile(r"^slot-(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})-([a-z0-9]+(?:-[a-z0-9]+)*)$")


def slot_id_for_local(local_date: str, hhmm: str, service: str = DEFAULT_SERVICE_CODE) -> str:
    """Build ``slot-YYYYMMDD-HHMM-<service>`` from a validated ISO date, ``HH:MM`` and a catalogue code."""
    day = datetime.date.fromisoformat(local_date)
    match = _HHMM_RE.fullmatch(hhmm.strip())
    if not match:
        raise ValueError("time must be HH:MM (24-hour)")
    hour, minute = match.groups()
    return f"slot-{day:%Y%m%d}-{hour}{minute}-{service}"


def scheduled_time_for_slot(slot_id: str) -> str:
    """Convert ``slot-YYYYMMDD-HHMM-<service>`` into Frappe's naive ``YYYY-MM-DD HH:MM:00`` string."""
    match = _SLOT_RE.fullmatch(slot_id)
    if not match:
        raise ValueError("slot_id must match slot-YYYYMMDD-HHMM-<service_code>")
    year, month, day, hour, minute = match.groups()[:5]
    return f"{year}-{month}-{day} {hour}:{minute}:00"


def load_driver_settings(
    roles: tuple[str, ...],
    *,
    base_url: str | None = None,
    env_file: str | None = None,
) -> Settings:
    """Load Settings from ``--env-file`` / ``ACC_ENV_FILE`` and ``os.environ``."""
    env_path = env_file or os.environ.get(ENV_FILE_VAR)
    env_text = Path(env_path).read_text(encoding="utf-8") if env_path else None
    environ: dict[str, str] = dict(os.environ)
    if base_url:
        environ[BASE_URL_VAR] = base_url
    return load_settings(environ, env_file_text=env_text, roles=roles)


def book_slot_for_setup(
    client: AcceptanceClient,
    settings: Settings,
    outcome: Outcome,
    *,
    contact_ref: str,
    slot_id: str,
    ref: str,
) -> tuple[str, str, str] | None:
    """Run verified_session -> propose -> confirm -> book for a specific ``slot_id``.

    Returns ``(appointment_id, calendar_event_id, operation_id)`` or ``None`` if a step failed.
    """
    trusted = settings.credential("trusted_runtime")
    receptionist = settings.credential("receptionist")
    session_token = verified_session(client, settings, outcome, contact_ref=contact_ref, ref=ref)
    if session_token is None:
        return None
    proposal = propose(client, receptionist, outcome, session_token, slot_id)
    if proposal is None:
        return None
    if not confirm(client, trusted, outcome, session_token, proposal.confirmation_token):
        return None
    book_key = new_key()
    outcome.hold(book_key)
    booked = client.call(
        BOOK,
        http_method="POST",
        principal=receptionist,
        session_token=session_token,
        idempotency_key=book_key,
        params={"slot_id": slot_id, "confirmation_token": proposal.confirmation_token},
    )
    appointment_id = booked.data.get("appointment_id")
    event_id = booked.data.get("calendar_event_id")
    outcome.note_created(appointment_id, event_id, slot_id)
    op_id = booked.operation_id
    ok = (
        booked.succeeded
        and isinstance(appointment_id, str)
        and bool(appointment_id)
        and isinstance(event_id, str)
        and bool(event_id)
        and isinstance(op_id, str)
        and bool(op_id)
    )
    outcome.check(f"setup booking commits for {slot_id}", ok, booked.summary())
    if not ok:
        return None
    return str(appointment_id), str(event_id), str(op_id)


def record_crash(outcome: Outcome, exc: BaseException) -> None:
    """Turn an escaped exception into a failed check. The exception message is never recorded:
    it can echo a URL or a record name."""
    outcome.crash = type(exc).__name__
    detail = f"{outcome.crash} raised; message withheld from evidence"
    if isinstance(exc, ReadRefused):
        detail += f" (http={int(exc.http_status)})"
    outcome.check("run completed without a read failure", False, detail)


def run_then_write(outcome: Outcome, run: Callable[[], object], write: Callable[[], int]) -> int:
    """Run the flow, then write its evidence bundle even if the run is interrupted."""
    try:
        run()
    except BaseException as exc:
        record_crash(outcome, exc)
        try:
            write()
        except Exception as write_error:
            # The run's own exception is the one to keep.
            print(f"error: evidence write failed ({type(write_error).__name__})", file=sys.stderr)
        raise
    return write()


def aggregate_status(records: Sequence[EvidenceRecord]) -> tuple[bool, str]:
    """Derive aggregate (passed, status) across all evidence records."""
    if not records:
        return False, STATUS_FAIL
    statuses = [r.status for r in records]
    if any(s == STATUS_FAIL for s in statuses):
        return False, STATUS_FAIL
    if all(r.status == STATUS_PASS and r.label not in NON_PASSING_LABELS for r in records):
        return True, STATUS_PASS
    if any(s == STATUS_PARTIAL for s in statuses) or (
        any(s == STATUS_PASS for s in statuses) and any(s == STATUS_PENDING for s in statuses)
    ):
        return False, STATUS_PARTIAL
    return False, STATUS_PENDING


def windows_overlap(windows: Sequence[tuple[float, float]]) -> bool:
    """True when at least two send/receive intervals all overlapped simultaneously."""
    if len(windows) < 2:
        return False
    return max(start for start, _ in windows) < min(end for _, end in windows)


def write_driver_evidence(
    *,
    run_dir: Path,
    run_id: str,
    title: str,
    md_name: str,
    json_name: str,
    records: list[EvidenceRecord],
    extra_json: dict[str, Any],
    settings: Settings,
    outcome: Outcome,
    passed: bool,
) -> int:
    """Validate records, write the leak-scanned evidence bundle, and return the exit code."""
    if outcome.crash:
        note = f"; exception={outcome.crash}; records created: " + (
            ", ".join(outcome.created) or "none recorded"
        )
        records = [replace(r, actual=r.actual + note) for r in records]
    extra_json = {
        **extra_json,
        "exception_type": outcome.crash,
        "records_created": list(outcome.created),
    }
    problems = validate_records(records)
    if problems:
        print("error: " + "; ".join(problems), file=sys.stderr)
        return 2
    agg_passed, agg_status = aggregate_status(records)
    final_passed = bool(passed and agg_passed)
    if not final_passed and agg_status == STATUS_PASS:
        agg_status = STATUS_FAIL
    files = {
        md_name: render_markdown(records, title=title),
        json_name: render_json(records, extra_json),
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
                "passed": final_passed,
                "status": agg_status,
                "checks": len(outcome.checks),
                **{k: v for k, v in extra_json.items() if k in ("operation_id", "winner")},
            }
        )
    )
    return 0 if final_passed else 1


def prepare_driver_run(settings: Settings, run_id: str, filenames: tuple[str, ...]) -> Path:
    """Create the run directory before any live call."""
    return prepare_run_dir(settings.evidence_root / run_id, filenames)


__all__ = [
    "ConfigError",
    "EvidenceError",
    "aggregate_status",
    "book_slot_for_setup",
    "load_driver_settings",
    "prepare_driver_run",
    "record_crash",
    "run_then_write",
    "scheduled_time_for_slot",
    "slot_id_for_local",
    "windows_overlap",
    "write_driver_evidence",
]
