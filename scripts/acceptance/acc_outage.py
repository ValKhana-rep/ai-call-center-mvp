"""Outage and recovery checks. Every induced fault is restored in a ``finally`` block.

Two checks, each behind the flags that make a disruptive step deliberate. Neither accepts an
arbitrary command: the only fault mechanisms are the ones in :data:`FAULTS`, each a fixed ``docker``
argument list, and every container, service and project name is validated before it is used.

``model-outage`` (docs/08 Call 5 / draft-runbook S5.2; the register row ``E2E-14 (D)`` model-outage
check, NFR-07, unconditional). OWNER-GATED. The model is reachable only from the agent worker, so
the fault is applied to ``ACC_WORKER_CONTAINER`` with one allowlisted mechanism (``--fault
stop-container`` or ``--fault pause-container``). Before any degraded behaviour is asserted the
script VERIFIES the fault took hold (``docker inspect`` of the container state), and it reads the
state again AFTER the during-outage checks; if either read does not show the fault, the row fails.
Two state reads show the fault at the start and at the end of the window; they do not show it
throughout. Verified means "the worker, the only caller of the model, is stopped or paused": it
does not exercise a provider-side failure such as an invalid key.

What the row can reach. The deterministic checks during the outage are shallow: ``ping``, a
verification challenge issue (``verify_customer`` issues a challenge even for an unknown contact,
``apps/ai_call_center/ai_call_center/api/verification.py:45``, so an issued challenge does not show
that verification can complete), a booking availability read (``find_slots``, no booking commit) and
an authorization probe. So the ``E2E-14 (D)`` model-outage row is at best ``PARTIAL`` and lists
booking commit and verification completion as not proven. With ``--include-routing`` the routing-by-
rules element (docs/08 step 18) is run: one ``ticket.create_ticket`` under a synthetic anonymous
session whose subject carries a run-specific marker, asserted to route to ``Billing`` at ``Medium``
(``ticket_rules.CATEGORY_DEFAULTS``), and a persisted audit row is read from the actual audit
doctype (``AI Operation``, by the returned operation id, with its target equal to the
ticket). Routing succeeds only with a usable ticket id AND a matching audit row. If the read
identity cannot read ``AI Operation`` the audit element is listed as NOT PROVEN (the row is then
PARTIAL), never trusted from the response; a successful response without a usable ticket id FAILS.
Without the flag routing is reported NOT RUN. The ticket id (or the
marker
when no id came back) is always recorded: AI principals cannot delete tickets, and ``reset_demo``
deletes nothing (docs/08), so the ticket stays until a baseline backup restore.

``container-restart`` (the register row ``E2E-24 (R)``, once in R-late).
The target is the container that
actually serves booking: ``--target backend`` (the Frappe backend) or ``--target frontend`` (the web
tier in front of it). Needs an IN-FLIGHT workflow: a verified synthetic session with a proposed and
confirmed booking whose ``book`` call has not been made. The container is stopped and started in the
middle of that workflow (the site must stop serving while it is down), then the held confirmation is
used, and the outcome is classified strictly:

* COMMITTED: ``book`` succeeded, exactly one Appointment carries the booking operation, it links to
  the returned Event and the Event count moved by one.
* FAILED VISIBLY: an envelope with a contract rejection code (:data:`ACCEPTED_REJECTION_CODES`, the
  codes ``docs/12`` §2.1 and ``boundary.py`` define for a booking that cannot proceed, each with its
  HTTP status), no new Appointment in the contact and slot in ANY status, no new Event, and the
  confirmation row unchanged.
* anything else (400 ``invalid_request``, 5xx ``internal_error``, a transport error, a pending or
  unparsed answer, a commit with a missing or extra Appointment) FAILS.

Safety: the container must belong to the demo Compose project (``ACC_COMPOSE_PROJECT``) AND carry
the expected Compose service, and it must be running before the disruption (see ``acc_docker``);
every disruptive command targets the container ID the identity inspection returned (never the
mutable name) and follows ``--``. The worker service may not be any other service the deployment
defines (:data:`acc_config.NON_WORKER_SERVICES`); beyond that ``ACC_WORKER_SERVICE`` is
operator-trusted. SIGTERM and SIGHUP (where the platform has them) are turned into
``KeyboardInterrupt`` so the guarded recovery runs. The restore is to the container's initial
state only, looks at its state before running anything, and runs in ``finally``: all recovery
(state inspection, ``wait_ready``, a second or third Ctrl-C) is guarded so that any failure to
confirm the restore prints ``DEMO NOT RESTORED``, writes the evidence and exits 3. Readiness uses
one monotonic deadline shared by every recovery attempt.

Usage::

    python scripts/acceptance/acc_outage.py model-outage --run-id RUN --owner-present \
        --confirm-disruption --fault stop-container [--include-routing]
    python scripts/acceptance/acc_outage.py container-restart --run-id RUN \
        --target backend --confirm-disruption
    python scripts/acceptance/acc_outage.py ... --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from acc_client import AcceptanceClient, Transport, new_key
from acc_config import (
    ENV_FILE_VAR,
    NON_WORKER_SERVICES,
    ConfigError,
    Credential,
    Settings,
    load_settings,
    require_synthetic_contact,
    validate_run_id,
)
from acc_docker import (
    COMMAND_TIMEOUT,
    SETTLED,
    STILL_RUNNING,
    STOP_SETTLE_BOUND,
    CommandHandle,
    DockerRefused,
    Runner,
    Spawner,
    container_state,
    default_runner,
    disruption_settlement,
    require_demo_site,
    restore_to_initial,
    spawn_tracked,
    stop_argv,
    validate_container,
)
from acc_envelope import Envelope, classify_refusal
from acc_evidence import (
    LABEL_LIVE,
    STATUS_FAIL,
    STATUS_PARTIAL,
    STATUS_PASS,
    EvidenceError,
    EvidenceRecord,
    prepare_run_dir,
    render_json,
    render_markdown,
    validate_records,
    write_bundle,
)
from acc_flow import (
    CONFIRM,
    CONFIRMATION_FIELDS,
    CREATE_TICKET,
    DEFAULT_CONTACT,
    FIND_SLOTS,
    PING,
    RESOURCE_ID,
    SERVICE_CODE,
    SESSION_START,
    VERIFY_CUSTOMER,
    Counts,
    Outcome,
    appointment_links,
    confirm,
    confirmation_assented,
    confirmation_consumed,
    next_weekday,
    pick_slot,
    propose,
    read_counts,
    read_record_state,
    row,
    verified_session,
)

TIER = "product-host scripted"
ROLES = ("trusted_runtime", "receptionist", "readback", "test_inbox")
BOOK = "ai_call_center.api.booking.book"
DEFAULT_READY_TIMEOUT = 120.0
READY_INTERVAL = 5.0
MAX_RECOVERY_ATTEMPTS = 3
TARGETS = ("backend", "frontend")
# The ONLY fault mechanisms. Each is a fixed docker verb; the restore is to the initial state.
FAULTS = ("stop-container", "pause-container")
EXIT_NOT_RESTORED = 3
EXIT_INTERRUPTED = 130
ROUTING_TEAM = "Billing"  # ticket_rules.CATEGORY_DEFAULTS["billing_complaint"]
ROUTING_PRIORITY = "Medium"
TICKET_KIND = "ticket.create_ticket"  # api/ticket.py KIND_CREATE: AI Operation.kind of the ticket
TICKET_DOCTYPE = "HD Ticket"
AUDIT_FIELDS = ("status", "kind", "target_doctype", "target_name")

# Contract rejection codes a booking that cannot proceed may answer with, each with its HTTP status
# (docs/12 §2.1 error mapping; apps/ai_call_center/ai_call_center/boundary.py error classes):
# 409 ``slot_no_longer_available`` and ``operation_in_progress``, 403 ``policy_refused``
# (confirmation
# refusals), 422 ``operation_failed``, 401 ``session_expired``, 503 ``unavailable``. A 400
# ``invalid_request``, 500 ``internal_error``, 401 ``unauthenticated``, 404 ``not_found`` and a
# transport error are NOT a visible, contract-specific failure of the workflow.
ACCEPTED_REJECTION_CODES: dict[str, int] = {
    "slot_no_longer_available": 409,
    "operation_in_progress": 409,
    "policy_refused": 403,
    "operation_failed": 422,
    "session_expired": 401,
    "unavailable": 503,
}

SHALLOW_BOOKING = (
    "booking during the outage: only an availability read (find_slots) is exercised; no booking "
    "is committed while the worker is down"
)
SHALLOW_VERIFICATION = (
    "verification during the outage: only a challenge issue is exercised; verify_customer issues a "
    "challenge even for an unknown contact (api/verification.py:45), so completion is not shown"
)
ROUTING_NOT_RUN = (
    "routing by rules with its audit record: NOT RUN (owner step; it writes one HD Ticket); "
    "re-run with --include-routing"
)
ROUTING_AUDIT_NOT_SHOWN = (
    "routing audit record: no matching AI Operation row was shown, because routing did not return "
    "a committed response with an operation id and a ticket id to match it against"
)
ROUTING_AUDIT_UNREAD = (
    "routing audit record: the read identity could not read AI Operation, so the persisted audit "
    "row is not shown (the response operation id is not trusted)"
)

Clock = Callable[[], float]
Sleep = Callable[[float], None]

# Kept for callers that imported it from here; the refusal type now lives in ``acc_docker``.
OutageRefused = DockerRefused


@dataclass
class OutageOutcome(Outcome):
    restore_failed: bool = False
    interrupted: bool = False
    induced: bool = False
    # ``disrupted`` is set BEFORE the disrupting command runs (it can take effect even if it is
    # interrupted); ``restore_confirmed`` only when the initial state was verified again.
    disrupted: bool = False
    restore_confirmed: bool = False
    # The disruption CLI as a tracked child (``None`` when none was tracked): recovery waits for
    # its exit before restoring, because a clean exit 0 is the evidence the stop settled.
    disruption: CommandHandle | None = None
    routing_ran: bool = False
    resolution: str = ""
    ticket: str = ""
    ticket_marker: str = ""
    missing: list[str] = field(default_factory=list)


# --- fault mechanics --------------------------------------------------------------------------


def fault_argvs(fault: str, name: str) -> tuple[list[str], list[str]]:
    """The disrupt and restore argument lists for one allowlisted mechanism."""
    if fault == "stop-container":
        return stop_argv(name), ["docker", "start", "--", name]
    if fault == "pause-container":
        return ["docker", "pause", "--", name], ["docker", "unpause", "--", name]
    raise OutageRefused(f"fault must be one of {FAULTS}")


def issue_disruption(
    outcome: OutageOutcome, runner: Runner, spawn: Spawner | None, argv: list[str]
) -> int:
    """Run the disrupting command and return its exit code (124 if it is still running).

    With a ``spawn`` the command is a tracked child (``outcome.disruption`` is set BEFORE it is
    waited for, so a Ctrl-C while waiting still leaves the handle for :func:`recover`); without
    one the runner runs it to completion and nothing is tracked.
    """
    if spawn is None:
        return runner(argv, COMMAND_TIMEOUT)[0]
    outcome.disruption = spawn(argv)
    code = outcome.disruption.wait(COMMAND_TIMEOUT)
    return 124 if code is None else code


def fault_verified(fault: str, state: tuple[bool, bool] | None) -> bool:
    """Whether the observed container state shows the fault is in force."""
    if state is None:
        return False
    running, paused = state
    return (not running) if fault == "stop-container" else (running and paused)


def worker_identity(runner: Runner, settings: Settings) -> str:
    """The validated model-calling worker container ID (what every disruptive command targets).

    The worker service may not be the backend, the frontend, the database or any other service the
    deployment defines (:data:`acc_config.NON_WORKER_SERVICES`).
    """
    if not settings.worker_container:
        raise OutageRefused("model-outage needs ACC_WORKER_CONTAINER (the model-calling worker)")
    service = settings.worker_service
    if service and (
        service in NON_WORKER_SERVICES
        or service in (settings.backend_service, settings.frontend_service)
    ):
        raise OutageRefused("ACC_WORKER_SERVICE names a service that is not the agent worker")
    return validate_container(
        runner, settings.worker_container, settings.compose_project, service
    ).container_id


# --- deterministic checks ---------------------------------------------------------------------


def deterministic_checks(
    client: AcceptanceClient,
    settings: Settings,
    outcome: Outcome,
    prefix: str,
    *,
    contact_ref: str,
    local_date: str,
) -> bool:
    """Shallow checks: ping, challenge issue, availability read, authorization probe.

    They do NOT commit a booking and do NOT complete a verification; the evidence row says so.
    """
    trusted = settings.credential("trusted_runtime")
    receptionist = settings.credential("receptionist")
    all_ok = True

    ping = client.call(PING, http_method="GET", principal=receptionist)
    all_ok &= outcome.check(
        f"{prefix}: ping answers for the receptionist", ping.succeeded, ping.summary()
    )
    started = client.call(
        SESSION_START,
        http_method="POST",
        principal=trusted,
        idempotency_key=new_key(),
        params={"channel": "simulated", "external_session_ref": f"acc-outage-{new_key()[:12]}"},
    )
    session_token = started.data.get("session_token")
    if not (started.succeeded and isinstance(session_token, str) and session_token):
        outcome.check(f"{prefix}: session starts", False, started.summary())
        return False
    outcome.hold(session_token)

    challenge = client.call(
        VERIFY_CUSTOMER,
        http_method="POST",
        principal=receptionist,
        session_token=session_token,
        params={"contact_ref": contact_ref},
    )
    all_ok &= outcome.check(
        f"{prefix}: verification issues a challenge",
        challenge.succeeded and "challenge_id" in challenge.data,
        challenge.summary(),
    )
    slots = client.call(
        FIND_SLOTS,
        http_method="GET",
        principal=receptionist,
        session_token=session_token,
        params={"service_code": SERVICE_CODE, "local_date": local_date, "resource_id": RESOURCE_ID},
    )
    all_ok &= outcome.check(
        f"{prefix}: booking availability answers",
        slots.succeeded and isinstance(slots.data.get("slots"), list),
        slots.summary(),
    )
    probe = client.call(
        CONFIRM,
        http_method="POST",
        principal=receptionist,
        session_token=session_token,
        params={"confirmation_token": "acc-outage-" + new_key(), "approved": True},
    )
    refused, cls = classify_refusal(probe)
    all_ok &= outcome.check(
        f"{prefix}: authorization boundary still refuses the receptionist explicitly",
        refused,
        f"{cls} {probe.summary()}",
    )
    return all_ok


def routing_marker(run_id: str) -> str:
    """A run-specific subject for the synthetic ticket, so the leftover record can be found."""
    return f"ACC routing probe {run_id}"[:140]


def routing_check(
    client: AcceptanceClient, settings: Settings, outcome: OutageOutcome, *, run_id: str
) -> bool:
    """Routing by rules (docs/08 step 18): one synthetic anonymous ticket, asserted team/priority,
    and a persisted audit row read from ``AI Operation``.

    Writes one HD Ticket. Its subject is the run-specific marker; the ticket id (or the marker when
    there is no id) is recorded before and after the call. No customer data is sent.
    """
    trusted = settings.credential("trusted_runtime")
    receptionist = settings.credential("receptionist")
    readback = settings.credential("readback")
    marker = routing_marker(run_id)
    outcome.ticket_marker = marker
    outcome.ticket = marker  # recorded first: even a lost response leaves a way to find the record
    token = client.call(
        SESSION_START,
        http_method="POST",
        principal=trusted,
        idempotency_key=new_key(),
        params={"channel": "simulated", "external_session_ref": f"acc-route-{run_id}"[:60]},
    ).data.get("session_token")
    if not (isinstance(token, str) and token):
        return outcome.check("routing: session starts", False, "no session credential")
    outcome.hold(token)
    tickets_before = client.get_count(TICKET_DOCTYPE, {}, readback)
    created = client.call(
        CREATE_TICKET,
        http_method="POST",
        principal=receptionist,
        session_token=token,
        idempotency_key=new_key(),
        params={
            "category": "billing_complaint",
            "summary": marker,
            "issue": "Synthetic invoice question from the acceptance script. No customer data.",
        },
    )
    outcome.routing_ran = True
    ticket_id = created.data.get("ticket_id")
    has_ticket = isinstance(ticket_id, str) and bool(ticket_id)
    if isinstance(ticket_id, str) and ticket_id:
        outcome.ticket = ticket_id
    routed = created.data.get("team") == ROUTING_TEAM and created.data.get("priority") == (
        ROUTING_PRIORITY
    )
    tickets_after = client.get_count(TICKET_DOCTYPE, {}, readback)
    ok = outcome.check(
        "during outage: ticket routed by rules (Billing, Medium) and one more HD Ticket exists",
        created.succeeded
        and routed
        and bool(created.operation_id)
        and tickets_after == tickets_before + 1,
        f"team/priority as expected: {routed}; operation id returned: {bool(created.operation_id)};"
        f" tickets {tickets_before}->{tickets_after}; {created.summary()}",
    )
    if created.succeeded:
        # Routing success needs a usable ticket id: without one the audit row cannot be matched to
        # the ticket, so an otherwise successful response FAILS rather than passing unproven.
        ok &= outcome.check(
            "during outage: the routing response carries a usable ticket id",
            has_ticket,
            "ticket id present" if has_ticket else "ticket_id is missing or empty in the response",
        )
    if created.succeeded and created.operation_id and isinstance(ticket_id, str) and ticket_id:
        ok &= _audit_check(client, readback, outcome, created.operation_id, ticket_id)
    else:
        outcome.missing.append(ROUTING_AUDIT_NOT_SHOWN)
    return ok


def _audit_check(
    client: AcceptanceClient,
    readback: Credential,
    outcome: OutageOutcome,
    operation_id: str,
    ticket_id: str,
) -> bool:
    """Read the persisted audit row (``AI Operation``) instead of trusting the response id."""
    try:
        audit = row(client, readback, "AI Operation", operation_id, AUDIT_FIELDS)
    except RuntimeError as exc:
        # The read identity cannot read AI Operation (or the read failed): not shown, not failed.
        outcome.missing.append(ROUTING_AUDIT_UNREAD)
        outcome.notes.append(f"Routing audit read failed: {exc}")
        return True
    persisted = (
        audit is not None
        and audit.get("status") == "committed"
        and audit.get("kind") == TICKET_KIND
        and audit.get("target_doctype") == TICKET_DOCTYPE
        and audit.get("target_name") == ticket_id
    )
    return outcome.check(
        "during outage: a persisted audit row (AI Operation) records the ticket creation",
        persisted,
        "audit row found and matches the ticket"
        if persisted
        else ("audit row not found" if audit is None else "audit row does not match the ticket"),
    )


# --- restoration helpers ----------------------------------------------------------------------


def _announce_not_restored(detail: str) -> None:
    print(
        f"DEMO NOT RESTORED: {detail}. Restore the container by hand before any other run.",
        file=sys.stderr,
    )


def install_termination_handlers() -> Callable[[], None]:
    """Turn SIGTERM and SIGHUP (where the platform has them) into ``KeyboardInterrupt``.

    A closed terminal (SIGHUP) or a ``kill`` (SIGTERM) then takes the same guarded path as Ctrl-C:
    the recovery runs and ``DEMO NOT RESTORED`` / exit 3 is reported if it cannot be confirmed.
    SIGKILL cannot be handled; run under ``tmux`` (README). Returns a function that puts the
    previous handlers back. A thread that may not install handlers is skipped.
    """

    def raise_interrupt(signum: int, frame: object) -> None:
        raise KeyboardInterrupt

    previous: dict[int, Any] = {}
    for name in ("SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        if number is None:
            continue
        try:
            previous[number] = signal.signal(number, raise_interrupt)
        except (ValueError, OSError):
            continue

    def restore() -> None:
        for number, handler in previous.items():
            try:
                signal.signal(number, handler)
            except (ValueError, OSError, TypeError):
                continue

    return restore


def wait_ready(
    client: AcceptanceClient,
    principal: Credential,
    timeout: float,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
) -> bool:
    """Bounded readiness wait against a monotonic deadline, including each probe's own time.

    Each probe's timeout is capped to the time left (never raised to a minimum), so the bound holds
    even if the site hangs; with no time left no probe is sent.
    """
    deadline = clock() + timeout
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            return False
        if client.call(
            PING, http_method="GET", principal=principal, timeout=min(5.0, remaining)
        ).succeeded:
            return True
        remaining = deadline - clock()
        if remaining <= 0:
            return False
        sleep(min(READY_INTERVAL, remaining))


def recover(
    outcome: OutageOutcome,
    runner: Runner,
    name: str,
    client: AcceptanceClient,
    principal: Credential,
    *,
    what: str,
    ready_timeout: float,
    sleep: Sleep,
    clock: Clock,
    disrupted_at: float | None = None,
) -> bool:
    """Restore the container to its initial state and wait for the site. Never raises.

    A tracked disruption command (``outcome.disruption``) is waited for FIRST, up to
    :data:`STOP_SETTLE_BOUND`: the ``docker stop`` CLI returns 0 only after the daemon finished the
    stop, so only a clean exit 0 is the evidence nothing is pending. If it is still running at the
    bound the stop is not known to have settled: ``DEMO NOT RESTORED``, exit 3, and the command is
    not killed. With no handle, a CLI killed by a signal, or a nonzero exit (the connection can
    drop after the daemon accepted the stop, and Moby carries on with it) the backstop applies: the
    restore is certified only :data:`acc_docker.RESTORE_WINDOW_SECONDS` after the disruption was
    issued (``disrupted_at``), or after recovery started when that is unknown.

    The restore is never certified from one read: :func:`acc_docker.restore_to_initial` re-reads
    the state after a settle wait and runs start/unpause again if the container went down. The
    readiness wait below is an additional guard, not the confirmation. A state that cannot be
    confirmed stable is a failed restore: ``DEMO NOT RESTORED``, exit 3.

    State inspection, the restore commands and ``wait_ready`` are all inside the guard: a Ctrl-C
    (a second or third one too) or any error retries the recovery, up to
    :data:`MAX_RECOVERY_ATTEMPTS`, against ONE readiness deadline. Anything that does not end in a
    confirmed restore marks the outcome ``restore_failed`` and prints ``DEMO NOT RESTORED``.
    """
    deadline = clock() + ready_timeout
    settle_deadline = clock() + STOP_SETTLE_BOUND
    restored = ready = False
    detail = "recovery was not completed"
    for _ in range(MAX_RECOVERY_ATTEMPTS):
        try:
            settlement = disruption_settlement(outcome.disruption, settle_deadline - clock())
            if settlement == STILL_RUNNING:
                detail = (
                    f"the disruption command was still running {STOP_SETTLE_BOUND} s after "
                    "recovery began, so the stop is not known to have settled (it was not killed)"
                )
                break
            restored, detail = restore_to_initial(
                runner,
                name,
                sleep=sleep,
                clock=clock,
                disrupted_at=disrupted_at,
                settled=settlement == SETTLED,
            )
            ready = restored and wait_ready(
                client, principal, max(0.0, deadline - clock()), sleep, clock
            )
            break
        except KeyboardInterrupt:
            outcome.interrupted = True
            detail = "interrupted during recovery; retried"
        except Exception as exc:
            detail = f"recovery raised {type(exc).__name__}; retried"
    ok = restored and ready
    outcome.check(
        f"{what} restored to its initial state and the site answers again",
        ok,
        f"{detail}; container back to running: {restored}; site ready: {ready}",
    )
    outcome.restore_confirmed = ok
    if not ok:
        outcome.restore_failed = True
        _announce_not_restored(what)
    return ok


# --- model outage -----------------------------------------------------------------------------


def run_model_outage(
    client: AcceptanceClient,
    settings: Settings,
    runner: Runner,
    *,
    owner_present: bool,
    confirm_disruption: bool,
    fault: str,
    contact_ref: str = DEFAULT_CONTACT,
    local_date: str | None = None,
    include_routing: bool = False,
    run_id: str = "run",
    ready_timeout: float = DEFAULT_READY_TIMEOUT,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
    outcome: OutageOutcome | None = None,
    spawn: Spawner | None = None,
) -> OutageOutcome:
    """Baseline, induce, verify the fault, check during the outage, re-verify, restore, recover."""
    if not (owner_present and confirm_disruption):
        raise OutageRefused("model-outage needs --owner-present and --confirm-disruption")
    if fault not in FAULTS:
        raise OutageRefused(f"fault must be one of {FAULTS}")
    name = worker_identity(runner, settings)
    disrupt, _restore = fault_argvs(fault, name)
    date = local_date or next_weekday()
    receptionist = settings.credential("receptionist")

    outcome = outcome if outcome is not None else OutageOutcome()
    outcome.missing.extend([SHALLOW_BOOKING, SHALLOW_VERIFICATION])
    if not deterministic_checks(
        client, settings, outcome, "baseline", contact_ref=contact_ref, local_date=date
    ):
        outcome.notes.append("Baseline failed: the outage was not induced.")
        return outcome

    disrupted_at: float | None = None
    try:
        outcome.disrupted = True  # before the command: it can take effect even if interrupted
        disrupted_at = clock()
        code = issue_disruption(outcome, runner, spawn, disrupt)
        outcome.check("fault induced by the allowlisted mechanism", code == 0, f"exit={code}")
        verified = fault_verified(fault, container_state(runner, name))
        outcome.check(
            "model unavailable: the worker (only caller of the model) is down",
            verified,
            f"mechanism={fault}; state read via docker inspect",
        )
        if verified:
            outcome.induced = True
            deterministic_checks(
                client,
                settings,
                outcome,
                "during outage",
                contact_ref=contact_ref,
                local_date=date,
            )
            if include_routing:
                routing_check(client, settings, outcome, run_id=run_id)
            else:
                outcome.missing.append(ROUTING_NOT_RUN)
                outcome.notes.append("Routing by rules NOT RUN (owner step); see the missing list.")
            held = fault_verified(fault, container_state(runner, name))
            outcome.check(
                "fault still in force after the during-outage checks (state read at the end)",
                held,
                f"mechanism={fault}; state read via docker inspect after the probes "
                "(two reads: start and end of the window, not continuous)",
            )
    except KeyboardInterrupt:
        outcome.interrupted = True
        outcome.check("run completed without interruption", False, "interrupted by the operator")
    except Exception as exc:
        outcome.check("run completed without an unexpected error", False, type(exc).__name__)
    finally:
        if outcome.disrupted:
            recover(
                outcome,
                runner,
                name,
                client,
                receptionist,
                what=f"model-outage fault {fault} on the worker container",
                ready_timeout=ready_timeout,
                sleep=sleep,
                clock=clock,
                disrupted_at=disrupted_at,
            )
    if outcome.induced and not outcome.restore_failed and not outcome.interrupted:
        try:
            deterministic_checks(
                client,
                settings,
                outcome,
                "after recovery",
                contact_ref=contact_ref,
                local_date=date,
            )
        except Exception as exc:
            outcome.check("after recovery: checks completed", False, type(exc).__name__)
    outcome.completed = outcome.induced and not outcome.restore_failed and not outcome.interrupted
    return outcome


# --- container restart ------------------------------------------------------------------------


def classify_restart_book(
    outcome: OutageOutcome,
    book: Envelope,
    *,
    before: Counts,
    after: Counts,
    confirmation_before: dict[str, Any] | None,
    confirmation_after: dict[str, Any] | None,
    appointment: dict[str, Any] | None,
) -> None:
    """Classify the post-restart ``book``: committed, failed visibly, or FAIL (nothing else).

    ``book`` is the parsed envelope. COMMITTED needs exactly one Appointment for the booking
    operation that links to the returned Event, and one new Event. FAILED VISIBLY needs a contract
    rejection code with its HTTP status (:data:`ACCEPTED_REJECTION_CODES`), no new Appointment for
    the contact and slot in ANY status (and none for the operation, when the envelope names one),
    no new Event and no change to the confirmation row.
    """
    if book.succeeded:
        appointment_id = book.data.get("appointment_id")
        event_id = book.data.get("calendar_event_id")
        ids = (
            isinstance(appointment_id, str)
            and isinstance(event_id, str)
            and bool(book.operation_id)
        )
        linked, link_detail = (
            appointment_links(
                appointment or {}, operation_id=book.operation_id or "", event_id=str(event_id)
            )
            if ids and appointment is not None
            else (False, "the Appointment could not be read back")
        )
        consumed, consumed_detail = confirmation_consumed(confirmation_after, book.operation_id)
        committed = (
            ids
            and linked
            and consumed
            and after.appointments_for_operation == 1
            and after.appointments_for_contact_slot == before.appointments_for_contact_slot + 1
            and after.events_in_slot == before.events_in_slot + 1
            and after.events_total == before.events_total + 1
            and after.open_for_resource == before.open_for_resource + 1
        )
        outcome.resolution = "resumed" if committed else "NOT consistent"
        outcome.check(
            "workflow resumed: committed with exactly one Appointment linked to the Event",
            committed,
            f"ids present: {ids}; {link_detail}; {consumed_detail}; before {before.summary()}; "
            f"after {after.summary()}",
        )
        return
    expected_http = ACCEPTED_REJECTION_CODES.get(book.code or "")
    visible = (
        expected_http is not None
        and book.http_status == expected_http
        and book.status in ("rejected", "failed")
    )
    no_new_appointment = (
        after.appointments_for_contact_slot == before.appointments_for_contact_slot
        and after.open_for_resource == before.open_for_resource
        and (not book.operation_id or after.appointments_for_operation == 0)
    )
    no_new_event = (
        after.events_in_slot == before.events_in_slot and after.events_total == before.events_total
    )
    confirmation_same = (
        confirmation_before is not None and confirmation_before == confirmation_after
    )
    outcome.resolution = "failed visibly" if visible else "NOT visible"
    outcome.check(
        "workflow failed visibly (contract rejection code), no Appointment, confirmation unchanged",
        visible and no_new_appointment and no_new_event and confirmation_same,
        f"http={book.http_status} status={book.status} code={book.code}; "
        f"accepted contract rejection: {visible}; no new Appointment in any status: "
        f"{no_new_appointment}; no new Event: {no_new_event}; "
        f"confirmation unchanged: {confirmation_same}",
    )


def run_container_restart(
    client: AcceptanceClient,
    settings: Settings,
    runner: Runner,
    *,
    target: str,
    confirm_disruption: bool,
    contact_ref: str = DEFAULT_CONTACT,
    local_date: str | None = None,
    run_id: str = "run",
    ready_timeout: float = DEFAULT_READY_TIMEOUT,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
    outcome: OutageOutcome | None = None,
    spawn: Spawner | None = None,
) -> OutageOutcome:
    """Stop the container that serves booking in the middle of a booking workflow, restart it,
    and finish the workflow."""
    if not confirm_disruption:
        raise OutageRefused("container-restart needs --confirm-disruption")
    if target not in TARGETS:
        raise OutageRefused(f"target must be one of {TARGETS}")
    if target == "backend":
        configured, service = settings.backend_container, settings.backend_service
    else:
        configured, service = settings.frontend_container, settings.frontend_service
    if not configured:
        raise OutageRefused(f"no container name configured for target {target!r}")
    name = validate_container(
        runner, configured, settings.compose_project, service
    ).container_id  # every command below targets the ID, not the mutable name
    date = local_date or next_weekday()

    trusted = settings.credential("trusted_runtime")
    receptionist = settings.credential("receptionist")
    readback = settings.credential("readback")
    outcome = outcome if outcome is not None else OutageOutcome()
    ping_before = client.call(PING, http_method="GET", principal=receptionist)
    outcome.check("baseline: ping answers", ping_before.succeeded, ping_before.summary())
    if not ping_before.succeeded:
        return outcome

    # In-flight workflow: verified session, proposal and the customer's assent; `book` not yet sent.
    session = verified_session(
        client, settings, outcome, contact_ref=contact_ref, ref=f"acc-e2e24-{run_id}"
    )
    if session is None:
        return outcome
    slot_id = pick_slot(client, receptionist, outcome, session, local_date=date, slot_index=0)
    if slot_id is None:
        return outcome
    proposal = propose(client, receptionist, outcome, session, slot_id)
    if proposal is None or not confirm(
        client, trusted, outcome, session, proposal.confirmation_token
    ):
        return outcome
    try:
        before = read_counts(
            client, readback, operation_id=None, slot_id=slot_id, contact_ref=contact_ref
        )
        confirmation_before = row(
            client,
            readback,
            "AI Confirmation",
            {"proposal_operation": proposal.operation_id},
            CONFIRMATION_FIELDS,
        )
    except RuntimeError as exc:  # before any disruption: record it and stop
        outcome.check("state before the restart can be read back", False, str(exc))
        return outcome
    outcome.check(
        "the held confirmation can be read back before the restart",
        confirmation_before is not None,
        "row read" if confirmation_before else "the read-only identity could not read it",
    )
    if confirmation_before is None:
        return outcome
    # The assent must be PERSISTED before the disruption: a later ``policy_refused`` from a
    # confirmation that never took hold would otherwise read as "failed visibly".
    assented, assent_detail = confirmation_assented(confirmation_before)
    outcome.check(
        "the customer's assent persisted before the restart (confirmation row confirmed)",
        assented,
        assent_detail,
    )
    if not assented:
        outcome.notes.append("The container was NOT stopped: the assent precondition failed.")
        return outcome

    disrupted_at: float | None = None
    try:
        outcome.disrupted = True  # before the command: it can take effect even if interrupted
        disrupted_at = clock()
        stop_code = issue_disruption(outcome, runner, spawn, stop_argv(name))
        outcome.check("container stopped mid-workflow", stop_code == 0, f"exit={stop_code}")
        outcome.induced = stop_code == 0
        if stop_code == 0:
            down = client.call(PING, http_method="GET", principal=receptionist)
            outcome.check(
                f"site does not serve the API while the {target} is down",
                not down.succeeded,
                down.summary(),
            )
    except KeyboardInterrupt:
        outcome.interrupted = True
        outcome.check("run completed without interruption", False, "interrupted by the operator")
    except Exception as exc:
        outcome.check("run completed without an unexpected error", False, type(exc).__name__)
    finally:
        if outcome.disrupted:
            recover(
                outcome,
                runner,
                name,
                client,
                receptionist,
                what=f"{target} container after the restart check",
                ready_timeout=ready_timeout,
                sleep=sleep,
                clock=clock,
                disrupted_at=disrupted_at,
            )
    if outcome.restore_failed or outcome.interrupted or not outcome.induced:
        return outcome

    book = client.call(
        BOOK,
        http_method="POST",
        principal=receptionist,
        session_token=session,
        idempotency_key=new_key(),
        params={"slot_id": slot_id, "confirmation_token": proposal.confirmation_token},
    )
    try:
        after = read_counts(
            client,
            readback,
            operation_id=book.operation_id,
            slot_id=slot_id,
            contact_ref=contact_ref,
        )
        confirmation_after = row(
            client,
            readback,
            "AI Confirmation",
            {"proposal_operation": proposal.operation_id},
            CONFIRMATION_FIELDS,
        )
        appointment: dict[str, Any] | None = None
        appointment_id = book.data.get("appointment_id")
        event_id = book.data.get("calendar_event_id")
        if book.succeeded and isinstance(appointment_id, str) and isinstance(event_id, str):
            state = read_record_state(
                client, readback, appointment_id=appointment_id, event_id=event_id
            )
            appointment = state.appointment if state is not None else None
    except RuntimeError as exc:
        outcome.resolution = "NOT visible"
        outcome.check("workflow outcome could be read back", False, str(exc))
        return outcome
    classify_restart_book(
        outcome,
        book,
        before=before,
        after=after,
        confirmation_before=confirmation_before,
        confirmation_after=confirmation_after,
        appointment=appointment,
    )
    outcome.completed = True
    return outcome


# --- evidence ---------------------------------------------------------------------------------


def build_records(
    kind: str, outcome: OutageOutcome, location: str, revision: str, target: str = ""
) -> list[EvidenceRecord]:
    """One register row for the check that was run, with the status it actually reached."""
    failed = outcome.failed()
    missing: tuple[str, ...] = ()
    if outcome.passed:
        actual = "All checks passed"
        if kind == "container-restart":
            status = STATUS_PASS
            actual += f"; in-flight workflow {outcome.resolution}"
        else:
            missing = tuple(outcome.missing)
            status = STATUS_PARTIAL if missing else STATUS_PASS
            if outcome.ticket:
                actual += f"; routing ticket {outcome.ticket} (marker {outcome.ticket_marker})"
    else:
        status = STATUS_FAIL
        # A FAIL still lists what the run did NOT prove (``ROUTING_AUDIT_NOT_SHOWN`` and the like),
        # so the Markdown and JSON carry them under NOT PROVEN.
        missing = tuple(outcome.missing)
        actual = "Failed: " + "; ".join(failed or ["flow did not complete"])
        if outcome.ticket:
            actual += f"; routing ticket {outcome.ticket} (marker {outcome.ticket_marker})"
        if outcome.restore_failed:
            actual += "; DEMO NOT RESTORED"
    if kind == "model-outage":
        element = "E2E-14 (D) model-outage check"
        requirement = (
            "Model unavailable: deterministic routing, booking, verification "
            "and authorization still correct"
        )
        expected = (
            "Fault verified in force at the start and at the end of the window; deterministic safe "
            "routing with audit record; deterministic operations unaffected; demo restored"
        )
        limitations = (
            "The fault is the worker (only caller of the model) stopped or paused, verified by "
            "docker inspect before and after the probes (two state reads, not continuous "
            "monitoring); a provider-side failure such as an invalid key is not exercised. The "
            "booking and verification checks are shallow "
            "(availability read; challenge issue), so this row is at best PARTIAL. Voice call "
            "S5.3 is supporting observation only and needs a physical device. Routing-advice "
            "case is NOT APPLICABLE while advice is disabled. Routing by rules writes one HD "
            "Ticket (id or run marker recorded) and runs only with --include-routing. "
            "reset_demo deletes nothing (docs/08); the ticket, AI Sessions and challenges stay "
            "until a baseline backup restore."
        )
    else:
        element = "E2E-24 (R) container restart" + (f" - target {target}" if target else "")
        requirement = "Service crash or restart mid workflow: persisted records consistent"
        expected = (
            "In-flight workflow resumes (one Appointment linked to the Event, confirmation "
            "consumed by the booking operation) or fails visibly (contract rejection code, no "
            "Appointment, confirmation unchanged); site recovers after restart"
        )
        limitations = (
            "One graceful container stop and start in the middle of one workflow (after the "
            "customer's assent, before book), on the container that serves booking (backend or "
            "frontend). Run once in R-late. Residue: an AI Session, a confirmation and, when it "
            "committed, one Open Appointment with its Event stay on the demo site; reset_demo "
            "deletes nothing (docs/08), only a baseline backup restore removes them."
        )
    return [
        EvidenceRecord(
            element=element,
            requirement=requirement,
            method=f"Scripted {kind} with restore in a finally block, real endpoints",
            tested_revision=revision,
            expected=expected,
            actual=actual,
            evidence_location=location,
            limitations=limitations + " " + " ".join(outcome.notes),
            label=LABEL_LIVE,
            tier=TIER,
            status=status,
            missing=missing,
        )
    ]


def plan_lines(kind: str) -> list[str]:
    """Dry-run plan for either check. Marks OWNER steps explicitly."""
    if kind == "model-outage":
        return [
            "model-outage (E2E-14 model-outage check) - OWNER-GATED, no network in dry-run",
            " requires: --owner-present --confirm-disruption --fault "
            + "|".join(FAULTS)
            + "; ACC_WORKER_CONTAINER, ACC_WORKER_SERVICE, ACC_BACKEND_CONTAINER, "
            "ACC_COMPOSE_PROJECT",
            " 0 before any call: the site must be the marked, allowlisted demo site "
            "(seeding.assert_demo_site via bench execute in the backend container); the worker "
            "must carry the expected com.docker.compose.project and com.docker.compose.service "
            "labels and be running",
            " 1 baseline: ping, session, verification challenge, find_slots, authorization probe",
            " 2 OWNER-GATED: docker stop --time 10 -- <worker> | docker pause -- <worker> "
            "(fixed argv)",
            " 3 verify the fault: docker inspect state shows the worker down; if not, FAIL and "
            "assert nothing",
            " 4 during outage: the same shallow checks; with --include-routing also "
            "ticket.create_ticket (synthetic, run-marked subject, one HD Ticket, Billing/Medium) "
            "and a read of the persisted AI Operation audit row (PENDING if unreadable)",
            " 5 read the fault state again AFTER the probes (start and end reads; not continuous)",
            " 6 restore to the initial state in a finally block (state read first; also on "
            "Ctrl-C or error); one readiness deadline; any failure prints DEMO NOT RESTORED, "
            "writes the evidence, exit 3",
            " 7 recovery: the same shallow checks again",
            " ROW STATUS: at best PARTIAL (booking commit and verification completion are not "
            "exercised). NOT SCRIPTED: S5.3 voice call (physical device); provider-side key "
            "failure. Routing by rules is an owner step unless --include-routing is given",
        ]
    return [
        "container-restart (E2E-24) - no network in dry-run",
        " requires: --confirm-disruption --target backend|frontend; the matching "
        "ACC_BACKEND_CONTAINER or ACC_FRONTEND_CONTAINER, ACC_BACKEND_CONTAINER (demo marker), "
        "ACC_COMPOSE_PROJECT",
        " 0 before any call: demo site marker check; target has the expected project and "
        "service labels and is running",
        " 1 baseline: ping; in-flight workflow: verified synthetic session, find_slots, "
        "propose_booking, confirm_booking_choice (book NOT yet sent); snapshot counts and the "
        "confirmation row",
        " 2 docker stop --time 10 -- <container>; the site must stop serving while it is down",
        " 3 restore to the initial state in a finally block; readiness deadline 120 s",
        " 4 finish the workflow with book: COMMITTED (exactly one Appointment, linked to the "
        "Event, confirmation consumed by the booking operation) or FAILED VISIBLY (contract "
        "rejection code, no Appointment in any status, "
        "confirmation unchanged); anything else FAILS",
    ]


def main(
    argv: list[str] | None = None,
    *,
    transport: Transport | None = None,
    runner: Runner | None = None,
    spawn: Spawner | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="Outage and recovery checks.")
    sub = parser.add_subparsers(dest="kind", required=True)
    for name in ("model-outage", "container-restart"):
        p = sub.add_parser(name)
        p.add_argument("--run-id", required=True)
        p.add_argument("--confirm-disruption", action="store_true")
        p.add_argument("--dry-run", action="store_true")
        p.add_argument("--contact", default=DEFAULT_CONTACT, help="synthetic contact reference")
        p.add_argument("--date", default=None, help="local date YYYY-MM-DD (default: next weekday)")
        if name == "model-outage":
            p.add_argument("--owner-present", action="store_true")
            p.add_argument("--fault", choices=FAULTS, required=True)
            p.add_argument("--include-routing", action="store_true")
        else:
            p.add_argument("--target", choices=TARGETS, required=True)
    args = parser.parse_args(argv)
    kind = str(args.kind)

    try:
        run_id = validate_run_id(args.run_id)
        contact = require_synthetic_contact(args.contact)
    except (ConfigError, EvidenceError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.dry_run:
        print("\n".join(plan_lines(kind)))
        return 0
    run = runner or default_runner
    # the real run tracks the disruption CLI as a child; an injected runner is run to completion
    # unless the caller also injects a spawner
    spawner = spawn if spawn is not None else (spawn_tracked if runner is None else None)
    try:
        env_file = os.environ.get(ENV_FILE_VAR)
        env_text = Path(env_file).read_text(encoding="utf-8") if env_file else None
        settings = load_settings(os.environ, env_file_text=env_text, roles=ROLES)
        names = (f"{kind}.md", f"{kind}.records.json")
        run_dir = prepare_run_dir(settings.evidence_root / run_id, names)  # before any disruption
        require_demo_site(run, settings)  # before any credential is sent or container touched
    except (ConfigError, EvidenceError, DockerRefused, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    client = AcceptanceClient(settings.base_url, transport=transport)
    outcome = OutageOutcome()
    escaped: BaseException | None = None
    restore_handlers = install_termination_handlers()
    try:
        if kind == "model-outage":
            run_model_outage(
                client,
                settings,
                run,
                owner_present=bool(args.owner_present),
                confirm_disruption=bool(args.confirm_disruption),
                fault=str(args.fault),
                contact_ref=contact,
                local_date=args.date,
                include_routing=bool(args.include_routing),
                run_id=run_id,
                outcome=outcome,
                spawn=spawner,
            )
        else:
            run_container_restart(
                client,
                settings,
                run,
                target=str(args.target),
                confirm_disruption=bool(args.confirm_disruption),
                contact_ref=contact,
                local_date=args.date,
                run_id=run_id,
                outcome=outcome,
                spawn=spawner,
            )
    except (OutageRefused, ConfigError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    except BaseException as exc:
        escaped = exc
    finally:
        restore_handlers()
    if escaped is not None:
        if outcome.disrupted and not outcome.restore_confirmed:
            # Something escaped the run after a disruption began and the restore was never
            # confirmed: the demo may be down. Say so, keep the evidence, exit 3.
            outcome.restore_failed = True
            outcome.interrupted = outcome.interrupted or isinstance(escaped, KeyboardInterrupt)
            outcome.check("run ended by " + type(escaped).__name__, False, "restore not confirmed")
            _announce_not_restored(f"{kind} was ended by {type(escaped).__name__}")
        elif not outcome.disrupted:
            if isinstance(escaped, KeyboardInterrupt):
                print("interrupted before any disruption; nothing to restore", file=sys.stderr)
                return EXIT_INTERRUPTED
            print(
                f"error: run stopped before any disruption: {type(escaped).__name__}: {escaped}",
                file=sys.stderr,
            )
            return 1
        else:
            outcome.interrupted = outcome.interrupted or isinstance(escaped, KeyboardInterrupt)
            outcome.check("run ended by " + type(escaped).__name__, False, "after the restore")

    revision = settings.deployed_main_sha or "not recorded (set ACC_DEPLOYED_MAIN_SHA)"
    records = build_records(
        kind,
        outcome,
        str(run_dir / f"{kind}.md"),
        revision,
        target=str(getattr(args, "target", "")),
    )
    problems = validate_records(records)
    if problems:
        print("error: " + "; ".join(problems), file=sys.stderr)
        return EXIT_NOT_RESTORED if outcome.restore_failed else 2
    files = {
        f"{kind}.md": render_markdown(records, title=f"{kind} run {run_id}"),
        f"{kind}.records.json": render_json(
            records,
            {
                "run_id": run_id,
                "completed": outcome.completed,
                "status": records[0].status,
                "checks": [check.__dict__ for check in outcome.checks],
                "restore_failed": outcome.restore_failed,
                "interrupted": outcome.interrupted,
                "routing_ticket": outcome.ticket,
                "routing_marker": outcome.ticket_marker,
            },
        ),
    }
    secrets = [v for cred in settings.credentials.values() for v in cred.secret_values()]
    evidence_ok = True
    try:
        write_bundle(run_dir, files, secret_values=[*secrets, *outcome.held])
    except EvidenceError as exc:
        evidence_ok = False
        print(f"error: {exc}", file=sys.stderr)
    print(
        json.dumps(
            {
                "run_id": run_id,
                "kind": kind,
                "passed": outcome.passed,
                "status": records[0].status,
                "missing": list(records[0].missing),
            }
        )
    )
    if outcome.restore_failed:
        return EXIT_NOT_RESTORED
    if outcome.interrupted:
        return EXIT_INTERRUPTED
    if not evidence_ok:
        return 2
    return 0 if outcome.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
