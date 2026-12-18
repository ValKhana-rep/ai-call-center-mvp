"""Tagged round reset for the Azure Haven protocol rounds (S3-6). Non-destructive by default.

A round writes rows tagged with its run id (``acc-ah-protocol-r<N>-<YYYYMMDD>``). This tool puts the
site back to the baseline for the next round: it neutralises the round's bookings, appointments and
tickets (so capacity is free again), cancels their open assignments and tags every touched row
``ah-protocol-superseded``. It deletes nothing in default mode. Rows that carry no exact run tag,
rows that carry the baseline tag or are named in the baseline, and every RETAINED doctype (AI
Operation Event and other C-09 evidence, call logs, transcripts in default mode) are never written.

Subcommands (host side; each runs one fixed inner step inside the backend container):
  plan     --run R --site S --baseline P07.json --calls-manifest M.json --out DIR
           [--hard-delete --backup-marker F]
           Dry run. Writes pre-reset.json and reset-plan.json. Writes nothing to the site.
  apply    --run R --site S --baseline P07.json --calls-manifest M.json --confirm-plan HASH
           --operator ROLE --out DIR [--hard-delete --backup-marker F]
           Recomputes the plan, refuses a hash mismatch, then applies, writes post-reset.json and
           reset-result.json, and compares with the baseline.
  tag      --run R --site S --baseline P07.json --calls-manifest M.json --out DIR
           [--confirm-plan HASH --operator ROLE]
           The only attribution path: tags the business records a call touched (Appointment, Event,
           HD Ticket, and the verified Contact of the session) with the run tag. The protected and
           append-only rows (AI Session, AI Operation, AI Action Log call.lifecycle rows, TP Call
           Log, CRM Call Log) are evidence: found by the call key, named in the output and the
           snapshots, never written. Dry run first, then confirm.
  compare  --baseline P07.json --post post-reset.json --run R
           Host-only, reads files. Writes nothing.

ROUND CALL MANIFEST: the trusted round evidence. The acceptance harness writes it (one JSON file
per round, the run's calls only):
  {"run": "acc-ah-protocol-r<N>-<YYYYMMDD>", "site": "<site>", "call_keys": ["acc-call-<ULID>"]}
Exactly these three keys; call_keys are distinct. A manifest for another run or site is refused
(manifest_mismatch). plan, apply and tag all use one ownership resolver (RoundOwnership):
- A call key belongs to the round when exactly one AI Session has it as external_session_ref and
  that session was created on the run date (UTC). Two sessions with one ref fail closed
  (ambiguous_session). A tag on a call's records is never evidence of the call.
- A record is the round's when it carries the synthetic marker, or when a round session CREATED
  it: the ai_session of an HD Ticket, else the session of the first create or book AI Operation on
  it (booking.book, ticket.create_ticket). A later operation (a reschedule) grants nothing.
- Any run tag of another round refuses the row (other_round_tag).
- A requested call with no round session fails the tag apply (call_evidence_missing).

HARD DELETE NEEDS OWNER OK. ``--hard-delete`` deletes run-tagged rows of HARD_DELETABLE (never a
Contact: its on_trash hook writes protected rows), needs a fresh backup marker, and is refused for
rows that carry the baseline tag, that are in the baseline, or that are Contacts created before the
run date. Every apply, default or hard, needs a fresh marker for the site. The engine refuses
unless the site is the allowlisted demo site, and it refuses an Appointment action whose linked
Event is out of this run's scope. Deletes are normal Frappe deletes
(never ``force``): a row that Frappe refuses because it is still linked is reported as blocked and
left in place. A round that has any run-tagged CRM Lead is refused (owner ruling O2: no Leads).
This tool does not grant that approval.

Exit codes: 0 PASS (or a dry run), 1 FAIL or refused, 2 usage.

Residuals (see the README): Frappe's delete_doc rewinds the series counter of the newest HD Ticket
or Event; default mode keeps created Contacts, so the next round's CRM de-duplication will match
them. Output prints counts, names of doctypes and error classes only, never values.

Inside the container this file is piped on stdin (``python -I - inner <op> ...``), so only the
standard library is imported at top level. acc_docker and acc_config are imported on the host only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, cast

SNAPSHOT_SCHEMA = "acc-round-reset-snapshot/1"
PLAN_SCHEMA = "acc-round-reset-plan/1"
TAG_PLAN_SCHEMA = "acc-round-tag-plan/1"
RESULT_SCHEMA = "acc-round-reset-result/1"
PRINCIPAL = "Administrator"
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_USAGE = 2

# RUN_RE: the protocol run id; T0-2 campaign-admission.claims.schema.json "run".
RUN_RE = re.compile(r"^acc-ah-protocol-r[1-4]-[0-9]{8}$")
CALL_KEY_RE = re.compile(r"^acc-call-[0-9a-hjkmnp-tv-z]{26}$")
_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,140}$")
# A site or container name passed to bench or docker: never starts with '-'.
_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,139}$")

SUPERSEDED_TAG = "ah-protocol-superseded"
BASELINE_TAG = "azure-haven-synthetic"
# Record-level synthetic provenance: a row is tagged or reset only if it carries one of these (the
# data loader writes BASELINE_TAG; round records carry SYNTHETIC_TAG).
SYNTHETIC_TAG = "synthetic"
SYNTHETIC_MARKERS = frozenset({SYNTHETIC_TAG, BASELINE_TAG})
# The demo-site allowlist, checked inside the backend (mirrors seeding.assert_demo_site).
DEMO_MARKER_KEY = "ai_call_center_site_marker"
DEMO_MARKER_VALUE = "demo"
DEMO_RESET_SITES_KEY = "ai_call_center_reset_allowed_sites"
# doctype -> (state field, neutral value). Rows already in the neutral state are skipped.
NEUTRAL: dict[str, tuple[str, str]] = {
    "Appointment": ("status", "Closed"),
    "Event": ("status", "Cancelled"),
    "HD Ticket": ("status", "Closed"),
}
# Owner ruling O2 (2026-12-18): no CRM Lead is created. A round-tagged Lead is a FAIL, not a row
# to neutralise: build_plan refuses and compare reports it.
LEAD_DOCTYPE = "CRM Lead"
TAG_ONLY = ("Contact", "CRM Deal")  # tagged superseded, never edited
RETAINED = (
    "AI Operation Event",
    "AI Operation",
    "AI Action Log",
    "AI Session",
    "AI Event Delivery",
    "AI Confirmation",
    "AI Handoff Grant",
    "AI Verification Challenge",
    "TP Call Log",
    "CRM Call Log",
    "AI Call Transcript",
)  # never written in default mode
HARD_DELETABLE = (
    "Appointment",
    "Event",
    "HD Ticket",
    "AI Call Transcript",
    "FCRM Note",
)  # delete order, dependants first. Contact is not here: its on_trash hook writes protected rows
# (profile.py), so a Contact is only tagged superseded or left alone, in every mode.
NEVER_DELETE = (
    "AI Operation Event",
    "AI Operation",
    "AI Action Log",
    "TP Call Log",
    "CRM Call Log",
    "Deleted Document",
    "Version",
)  # C-09 evidence. Version rows of a transcript are removed by the transcript step only.
TRANSCRIPT_DOCTYPE = "AI Call Transcript"  # S1-8; may not exist yet: reported as absent
BACKUP_MAX_AGE_H = 6
TAG_DOCTYPES = (
    "Appointment",
    "Event",
    "HD Ticket",
    "Contact",  # only a verified caller created on or after the run date (see tag_plan)
)
# Call logs are evidence (RETAINED): attribution names them in the output and never tags them.
CALL_LOG_DOCTYPES = ("TP Call Log", "CRM Call Log")
# Protected and append-only audit doctypes: the tag step never writes a Tag Link row, or any other
# change, onto them. A round's rows in these doctypes are identified by the keys the contracts
# record (call key = AI Session.external_session_ref; AI Operation.session_id; AI Action Log rows
# with action call.lifecycle and details.call_key; call logs by name) and only named as evidence.
# Mirrors boundary.PROTECTED_DOCTYPES (a test checks the mirror) plus the append-only audit rows.
PROTECTED_NO_WRITE = frozenset(
    {
        "AI Operation",
        "AI Operation Event",
        "AI Action Log",
        "AI Settings",
        "AI Session",
        "AI Verification Challenge",
        "AI Management Proposal",
        "AI Event Delivery",
        "AI Automation Settings",
        "AI Confirmation",
        "AI Handoff Grant",
        "TP Call Log",
        "CRM Call Log",
    }
)
LIFECYCLE_ACTION = "call.lifecycle"
# Operation kinds that CREATE a business record (apps/ai_call_center BOOK_KIND, CREATE_TICKET_KIND).
# The creator of an unmarked record is the session of the first of these on it.
CREATE_KINDS = frozenset({"booking.book", "ticket.create_ticket"})
MANIFEST_KEYS = frozenset({"run", "site", "call_keys"})
# Evidence doctypes that the tag step names (never tags): protected rows identified by key.
EVIDENCE_DOCTYPES = ("AI Session", "AI Operation", "AI Action Log", *CALL_LOG_DOCTYPES)
# A refused delete (Frappe LinkExistsError) is reported as a blocked row, never forced.
LINK_BLOCK_CODES = frozenset({"link_exists", "LinkExistsError"})
SNAPSHOT_DOCTYPES = tuple(
    dict.fromkeys((*NEUTRAL, *TAG_ONLY, *RETAINED, *HARD_DELETABLE, LEAD_DOCTYPE))
)
ORDER = tuple(dict.fromkeys((*HARD_DELETABLE, *NEUTRAL, *TAG_ONLY)))
OPS = ("neutralise", "close_assignments", "tag_superseded", "delete")
USAGE_CODES = frozenset({"run_malformed", "operator", "manifest_malformed"})
BENCH_SITES_DIR = "/home/frappe/frappe-bench/sites"
BENCH_PYTHON = "../env/bin/python"
MAX_ARG_CHARS = 20000
COMMAND_TIMEOUT = 600.0


class RoundResetRefused(ValueError):
    """A refusal carrying a fixed code (never a value) and an optional fixed hint."""

    def __init__(self, code: str, hint: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.hint = hint


# A call key must be the exact external_session_ref the S2-7 voice harness persists (the LiveKit
# room name the worker stores). Printed on a refusal; it names a format, never a value.
KEY_FORMAT_HINT = (
    "expected call key acc-call-<26-character ULID>: the exact AI Session external_session_ref "
    "that the S2-7 voice harness persists (its room name)"
)


class Backend(Protocol):
    """Everything the engine reads or writes. The Frappe backend and the test fake implement it."""

    def user(self) -> str: ...
    def site_name(self) -> str: ...
    def site_config(self) -> Mapping[str, Any]: ...
    def has_table(self, doctype: str) -> bool: ...
    def rows(self, doctype: str, field: str | None) -> list[tuple[str, str | None, str]]: ...
    def tag_map(self, doctype: str) -> dict[str, set[str]]: ...
    def tag_links_for_run(self, run: str) -> list[tuple[str, str]]: ...
    def exists(self, doctype: str, name: str) -> bool: ...
    def creation_of(self, doctype: str, name: str) -> str: ...
    def open_assignments(self, doctype: str, name: str) -> int: ...
    def sessions_by_ref(self, call_key: str) -> list[str]: ...
    def session_creation(self, session: str) -> str: ...
    def operations_for_session(self, session: str) -> list[tuple[str, str, str]]: ...
    def operations_on(self, doctype: str, name: str) -> list[tuple[str, str, str, str]]: ...
    def ticket_ai_session(self, name: str) -> str | None: ...
    def appointment_event(self, appointment: str) -> str | None: ...
    def appointments_for_event(self, event: str) -> list[str]: ...
    def handoff_tickets(self, session: str) -> list[str]: ...
    def session_contact(self, session: str) -> str | None: ...
    def call_logs_for_session(self, session: str) -> list[tuple[str, str]]: ...
    def lifecycle_rows(self, call_key: str) -> list[str]: ...
    def tickets_for_session(self, session: str) -> list[str]: ...
    def add_tag(self, doctype: str, name: str, tag: str) -> None: ...
    def set_field(self, doctype: str, name: str, field: str, value: str) -> None: ...
    def close_assignments(self, doctype: str, name: str) -> None: ...
    def delete(self, doctype: str, name: str, *, permanently: bool) -> None: ...
    def delete_versions(self, doctype: str, name: str) -> None: ...
    def deleted_document_count(self, doctype: str, name: str) -> int: ...
    def savepoint(self, name: str) -> None: ...
    def rollback(self, name: str) -> None: ...
    def commit(self) -> None: ...


# --- pure helpers -----------------------------------------------------------------------------


def validate_run(run: object) -> str:
    if not isinstance(run, str) or not RUN_RE.fullmatch(run):
        raise RoundResetRefused("run_malformed")
    try:
        datetime.strptime(run[-8:], "%Y%m%d")
    except ValueError:
        raise RoundResetRefused("run_malformed") from None
    return run


def run_day(run: str) -> str:
    """The run date as ISO text, from the run id's YYYYMMDD suffix."""
    return f"{run[-8:-4]}-{run[-4:-2]}-{run[-2:]}"


def utc_text(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def check_marker(marker: object, site: str, now: datetime) -> str | None:
    """None when the backup marker is fresh and for this site; otherwise a refusal code."""
    if marker is None:
        return "marker_missing"
    if not isinstance(marker, dict):
        return "marker_format"
    if marker.get("site") != site:
        return "marker_site"
    taken = marker.get("taken_at")
    if not isinstance(taken, str) or not _UTC_RE.fullmatch(taken):
        return "marker_format"
    try:
        moment = datetime.strptime(taken, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return "marker_format"
    age = now - moment
    if age < timedelta(0):
        return "marker_future"
    if age > timedelta(hours=BACKUP_MAX_AGE_H):
        return "marker_stale"
    return None


def validate_call_keys(keys: object) -> list[str]:
    """The call keys of a manifest: a list of distinct ``acc-call-<ULID>`` strings."""
    if not isinstance(keys, list):
        raise RoundResetRefused("manifest_malformed")
    seen: set[str] = set()
    for key in keys:
        if not isinstance(key, str) or key in seen:
            raise RoundResetRefused("manifest_malformed")
        if not CALL_KEY_RE.fullmatch(key):
            raise RoundResetRefused("manifest_malformed", KEY_FORMAT_HINT)
        seen.add(key)
    return list(keys)


def validate_manifest(data: object, *, run: str, site: str) -> list[str]:
    """The call keys of a round call manifest {run, site, call_keys}. A manifest for another run
    or site is refused (manifest_mismatch); any other shape problem is manifest_malformed."""
    if not isinstance(data, dict) or set(data) != MANIFEST_KEYS:
        raise RoundResetRefused("manifest_malformed")
    if not isinstance(data["run"], str) or not isinstance(data["site"], str):
        raise RoundResetRefused("manifest_malformed")
    keys = validate_call_keys(data["call_keys"])
    if data["run"] != run or data["site"] != site:
        raise RoundResetRefused("manifest_mismatch")
    return keys


def require_demo_site(backend: Backend, site: str) -> None:
    """Refuse before any planning or write unless the backend IS this site and the site config
    marks it as the allowlisted demo site. Runs inside the backend, not only on the host."""
    if not isinstance(site, str) or not _TARGET_RE.fullmatch(site):
        raise RoundResetRefused("site_name")
    if backend.site_name() != site:
        raise RoundResetRefused("site_mismatch")
    conf = backend.site_config()
    if conf.get(DEMO_MARKER_KEY) != DEMO_MARKER_VALUE:
        raise RoundResetRefused("demo_marker")
    allowed = conf.get(DEMO_RESET_SITES_KEY)
    if not isinstance(allowed, list) or site not in allowed:
        raise RoundResetRefused("demo_site_not_allowed")


def plan_hash(run: str, site: str, mode: str, actions: Sequence[Mapping[str, str]]) -> str:
    """Binds the confirmation to the validated site as well as the run, mode and actions."""
    body = json.dumps(
        {"run": run, "site": site, "mode": mode, "actions": list(actions)},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def has_synthetic_provenance(tags: Iterable[str]) -> bool:
    return bool(SYNTHETIC_MARKERS & set(tags))


def other_round_tagged(tags: Iterable[str], run: str) -> bool:
    """True when the row carries the run tag of a different round."""
    return any(RUN_RE.fullmatch(tag) and tag != run for tag in tags)


def in_round_window(creation: str, run: str) -> bool:
    """A session is the round's only if it was created on the run date (UTC day of the run id)."""
    return creation[:10] == run_day(run)


def resolve_call_sessions(
    backend: Backend, call_keys: Sequence[str], run: str
) -> dict[str, str | None]:
    """Trusted call-to-round evidence: each manifest call key maps to its round session, or to None
    when no AI Session created in the round window carries it. Reads only. Two sessions with one
    ref are ambiguous: that fails closed (ambiguous_session)."""
    out: dict[str, str | None] = {}
    for key in call_keys:
        sessions = backend.sessions_by_ref(key)
        if len(sessions) > 1:
            raise RoundResetRefused("ambiguous_session")
        session = sessions[0] if sessions else None
        if session is not None and not in_round_window(backend.session_creation(session), run):
            session = None
        out[key] = session
    return out


class RoundOwnership:
    """The one trusted ownership resolver. Tagging and reset both ask it whether a record is this
    round's. A record is the round's when it carries the synthetic marker, or when a round session
    CREATED it: the ``ai_session`` of an HD Ticket, else the session of the first create or book AI
    Operation on the record (oldest first). A later operation, such as a reschedule, never grants
    ownership. An Event is owned only through exactly one parent Appointment, and that parent must
    pass every check itself (not baseline, no other-round tag, owned by this round). The Event's
    own synthetic tag does not bypass the parent rule. Reads only."""

    def __init__(
        self, backend: Backend, own_sessions: set[str], run: str, baseline_set: set[tuple[str, str]]
    ) -> None:
        self._backend = backend
        self._own = own_sessions
        self._run = run
        self._baseline = baseline_set
        self._tags: dict[str, dict[str, set[str]]] = {}

    def tags(self, doctype: str, name: str) -> set[str]:
        if doctype not in self._tags:
            self._tags[doctype] = self._backend.tag_map(doctype)
        return self._tags[doctype].get(name, set())

    def creator(self, doctype: str, name: str) -> tuple[str | None, bool]:
        """The creating session, and whether the creation records conflict (an HD Ticket whose
        ai_session and first create operation name different sessions)."""
        first: str | None = None
        for _op, session, kind, _created in self._backend.operations_on(doctype, name):
            if kind in CREATE_KINDS:
                first = session
                break
        if doctype == "HD Ticket":
            field = self._backend.ticket_ai_session(name)
            if field and first and field != first:
                return None, True
            if field:
                return field, False
        return first, False

    def provenance(self, doctype: str, name: str) -> str | None:
        """None when the record is this round's; otherwise a refusal reason (a fixed code)."""
        if doctype == "Event":
            return self._event_problem(name)
        if has_synthetic_provenance(self.tags(doctype, name)):
            return None
        session, conflict = self.creator(doctype, name)
        if conflict:
            return "creator_conflict"
        if session is None:
            return "creator_unknown"
        if session not in self._own:
            return "creator_not_round"
        return None

    def _event_problem(self, event: str) -> str | None:
        """An Event is owned only through exactly one parent Appointment, whatever its own tags,
        and that parent must pass the checks itself: not baseline (marker or P-07 membership), no
        other round's tag, and owned by this round through its creation."""
        parents = self._backend.appointments_for_event(event)
        if len(parents) != 1:
            return "event_parent_ambiguous"
        parent = parents[0]
        tags = self.tags("Appointment", parent)
        if BASELINE_TAG in tags or ("Appointment", parent) in self._baseline:
            return "parent_baseline"
        if other_round_tagged(tags, self._run):
            return "parent_other_round_tag"
        return self.provenance("Appointment", parent)


def snapshot_problem(snap: object) -> str | None:
    if not isinstance(snap, dict) or snap.get("schema") != SNAPSHOT_SCHEMA:
        return "snapshot_schema"
    rows = snap.get("rows")
    if not isinstance(rows, dict):
        return "snapshot_rows"
    for items in rows.values():
        if not isinstance(items, list):
            return "snapshot_rows"
        for row in items:
            if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                return "snapshot_rows"
    return None


def baseline_pairs(snap: Mapping[str, Any]) -> set[tuple[str, str]]:
    """Baseline (doctype, name) pairs for the doctypes a reset can touch, so baseline rows are
    never touched. RETAINED-only doctypes are left out: build_plan never reads them, and an
    unbounded evidence list would overflow the inner step's argument limit."""
    touchable = set(reset_doctypes(hard=True))
    return {
        (dt, row["name"]) for dt, items in snap["rows"].items() if dt in touchable for row in items
    }


def pairs_to_json(pairs: Iterable[tuple[str, str]]) -> str:
    return json.dumps(sorted([dt, name] for dt, name in pairs))


def pairs_from_json(text: str) -> set[tuple[str, str]]:
    data = json.loads(text)
    if not isinstance(data, list):
        raise RoundResetRefused("baseline_malformed")
    return {(str(item[0]), str(item[1])) for item in data}


def reset_doctypes(hard: bool) -> tuple[str, ...]:
    base = (*NEUTRAL, *TAG_ONLY)
    if hard:
        base = (*base, *HARD_DELETABLE)
    return tuple(dict.fromkeys(base))


def take_snapshot(backend: Backend, *, label: str, run: str, taken_at: str) -> dict[str, Any]:
    """Names, states and tag names only. Never a personal field or a Deleted Document body."""
    rows: dict[str, list[dict[str, Any]]] = {}
    counts: dict[str, int] = {}
    absent: list[str] = []
    for dt in SNAPSHOT_DOCTYPES:
        if not backend.has_table(dt):
            absent.append(dt)
            continue
        field = NEUTRAL[dt][0] if dt in NEUTRAL else None
        tags = backend.tag_map(dt)
        items = [
            {"name": name, "state": state, "tags": sorted(tags.get(name, set()))}
            for name, state, _creation in backend.rows(dt, field)
        ]
        items.sort(key=lambda row: str(row["name"]))
        rows[dt] = items
        counts[dt] = len(items)
    return {
        "schema": SNAPSHOT_SCHEMA,
        "label": label,
        "run": run,
        "taken_at": taken_at,
        "principal": backend.user(),
        "rows": rows,
        "counts": counts,
        "absent": absent,
    }


def _row_ops(
    backend: Backend, dt: str, name: str, row: Mapping[str, Any], *, hard: bool, day: str
) -> tuple[list[str], str | None]:
    """The operations for one tagged row, or a skip reason."""
    if dt == "Contact" and str(row["creation"])[:10] < day:
        return [], "created_before_run"
    if hard and dt in HARD_DELETABLE:
        return ["delete"], None
    ops: list[str] = []
    if dt in NEUTRAL:
        if row["state"] != NEUTRAL[dt][1]:
            ops.append("neutralise")
        if backend.open_assignments(dt, name) > 0:
            ops.append("close_assignments")
    if SUPERSEDED_TAG not in row["tags"]:
        ops.append("tag_superseded")
    return ops, None


def _linked_event_problem(
    backend: Backend,
    owner: RoundOwnership,
    appointment: str,
    state: Mapping[tuple[str, str], Mapping[str, Any]],
    run: str,
    baseline_set: set[tuple[str, str]],
) -> str | None:
    """None when the Appointment's linked Event is in this run's scope; otherwise the refusal.
    The Event must carry no other round's tag, must be run-tagged and neither baseline nor
    baseline-named, and must be owned by this round through its one Appointment. Its own row then
    goes into the plan (and is revalidated on apply)."""
    event = backend.appointment_event(appointment)
    if not event:
        return None
    row = state.get(("Event", event))
    if row is None:
        return "linked_event_out_of_scope"
    if other_round_tagged(row["tags"], run):
        return "other_round_tag"
    if (
        run not in row["tags"]
        or BASELINE_TAG in row["tags"]
        or ("Event", event) in baseline_set
        or owner.provenance("Event", event) is not None
    ):
        return "linked_event_out_of_scope"
    return None


def build_plan(
    backend: Backend,
    *,
    run: str,
    hard: bool,
    baseline_set: set[tuple[str, str]],
    marker: object,
    site: str,
    now: datetime,
    call_keys: Sequence[str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Dry run: returns (plan, pre-snapshot). Reads only; the write methods are never called."""
    require_demo_site(backend, site)
    run = validate_run(run)
    if hard:
        problem = check_marker(marker, site, now)
        if problem is not None:
            raise RoundResetRefused(problem)
    round_links = backend.tag_links_for_run(run)
    if any(dt == LEAD_DOCTYPE for dt, _name in round_links):
        raise RoundResetRefused("round_lead_present")  # O2: no Leads; a FAIL, nothing is planned
    resolved = resolve_call_sessions(backend, call_keys, run)
    owner = RoundOwnership(
        backend, {s for s in resolved.values() if s is not None}, run, baseline_set
    )
    taken = utc_text(now)
    pre = take_snapshot(backend, label="pre-reset", run=run, taken_at=taken)
    doctypes = reset_doctypes(hard)
    absent = sorted({dt for dt in doctypes if not backend.has_table(dt)})
    state: dict[tuple[str, str], dict[str, Any]] = {}
    for dt in doctypes:
        if dt in absent:
            continue
        field = NEUTRAL[dt][0] if dt in NEUTRAL else None
        for name, value, creation in backend.rows(dt, field):
            state[(dt, name)] = {
                "state": value,
                "creation": creation,
                "tags": owner.tags(dt, name),
            }
    actions: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    for dt, name in sorted(set(round_links)):
        if dt not in doctypes:
            reason: str | None = "retained" if dt in RETAINED else "not_a_reset_doctype"
            skipped.append({"doctype": dt, "name": name, "reason": reason})
            continue
        row = state.get((dt, name))
        if row is None:
            skipped.append({"doctype": dt, "name": name, "reason": "row_missing"})
            continue
        if run not in row["tags"]:
            skipped.append({"doctype": dt, "name": name, "reason": "run_tag_missing"})
            continue
        if other_round_tagged(row["tags"], run):
            skipped.append({"doctype": dt, "name": name, "reason": "other_round_tag"})
            continue
        if BASELINE_TAG in row["tags"] or (dt, name) in baseline_set:
            skipped.append({"doctype": dt, "name": name, "reason": "baseline_row"})
            continue
        # The run tag is not enough on its own: the row needs synthetic provenance, or a round
        # session that created it (the ownership resolver decides).
        provenance = owner.provenance(dt, name)
        if provenance is not None:
            skipped.append({"doctype": dt, "name": name, "reason": provenance})
            continue
        ops, reason = _row_ops(backend, dt, name, row, hard=hard, day=run_day(run))
        if reason is None and dt == "Appointment" and any(op != "tag_superseded" for op in ops):
            # Closing or deleting an Appointment fires ERPNext hooks on its linked Event. The Event
            # is planned through its own run-tagged row, so it is in this plan too.
            reason = _linked_event_problem(backend, owner, name, state, run, baseline_set)
        if reason is not None:
            skipped.append({"doctype": dt, "name": name, "reason": reason})
            continue
        actions.extend({"doctype": dt, "name": name, "op": op} for op in ops)
    rank = {dt: index for index, dt in enumerate(ORDER)}
    actions.sort(key=lambda a: (rank[a["doctype"]], a["name"], OPS.index(a["op"])))
    skipped.sort(key=lambda s: (s["reason"], s["doctype"], s["name"]))
    mode = "hard-delete" if hard else "default"
    plan = {
        "schema": PLAN_SCHEMA,
        "run": run,
        "mode": mode,
        "principal": backend.user(),
        "actions": actions,
        "skipped": skipped,
        "absent": absent,
        "calls_without_session": sum(1 for s in resolved.values() if s is None),
        "plan_hash": plan_hash(run, site, mode, actions),
    }
    return plan, pre


def _execute(backend: Backend, actions: Sequence[Mapping[str, str]]) -> dict[str, Any]:
    applied: Counter[str] = Counter()
    gone = 0
    errors: list[dict[str, str]] = []
    blocked: list[dict[str, str]] = []
    for index, action in enumerate(actions):
        dt, name, op = action["doctype"], action["name"], action["op"]
        savepoint = f"rr_{index}"
        if op == "delete" and (dt in NEVER_DELETE or dt not in HARD_DELETABLE):
            errors.append({"doctype": dt, "op": op, "error_class": "delete_refused"})
            continue
        backend.savepoint(savepoint)
        try:
            if op == "delete":
                if not backend.exists(dt, name):
                    gone += 1  # e.g. an Event removed with its Appointment
                    continue
                permanent = dt == TRANSCRIPT_DOCTYPE
                backend.delete(dt, name, permanently=permanent)
                if permanent:
                    backend.delete_versions(dt, name)
                    if backend.deleted_document_count(dt, name) != 0:
                        raise RoundResetRefused("deleted_document_left")
            elif op == "neutralise":
                field, value = NEUTRAL[dt]
                backend.set_field(dt, name, field, value)
            elif op == "close_assignments":
                backend.close_assignments(dt, name)
            elif op == "tag_superseded":
                backend.add_tag(dt, name, SUPERSEDED_TAG)
            else:
                raise RoundResetRefused("unknown_op")
            applied[op] += 1
        except Exception as exc:
            backend.rollback(savepoint)
            error_class = exc.code if isinstance(exc, RoundResetRefused) else type(exc).__name__
            if error_class in LINK_BLOCK_CODES:
                blocked.append({"doctype": dt, "op": op, "error_class": error_class})
            else:
                errors.append({"doctype": dt, "op": op, "error_class": error_class})
    return {
        "applied": {op: applied.get(op, 0) for op in OPS},
        "already_gone": gone,
        "errors": errors,
        "blocked": blocked,
    }


def apply_reset(
    backend: Backend,
    *,
    run: str,
    hard: bool,
    baseline_set: set[tuple[str, str]],
    marker: object,
    site: str,
    now: datetime,
    confirm_hash: str,
    operator: str,
    call_keys: Sequence[str],
) -> dict[str, Any]:
    """Confirmed run: recompute the plan, refuse a mismatch, apply, commit, post-snapshot.
    Both modes need a fresh backup marker for this site, checked here before any write."""
    require_demo_site(backend, site)
    run = validate_run(run)
    if not isinstance(operator, str) or not _NAME_RE.fullmatch(operator):
        raise RoundResetRefused("operator")
    if backend.user() != PRINCIPAL:
        raise RoundResetRefused("principal")
    problem = check_marker(marker, site, now)
    if problem is not None:
        raise RoundResetRefused(problem)
    plan, _pre = build_plan(
        backend,
        run=run,
        hard=hard,
        baseline_set=baseline_set,
        marker=marker,
        site=site,
        now=now,
        call_keys=call_keys,
    )
    if plan["calls_without_session"]:
        # A manifest call with no round session: refused before any action, as tag apply does.
        raise RoundResetRefused("call_evidence_missing", KEY_FORMAT_HINT)
    if plan["plan_hash"] != confirm_hash:
        raise RoundResetRefused("hash_mismatch")
    executed = _execute(backend, plan["actions"])
    backend.commit()
    post = take_snapshot(backend, label="post-reset", run=run, taken_at=utc_text(now))
    status = "PASS" if not executed["errors"] and not executed["blocked"] else "FAIL"
    result = {
        "schema": RESULT_SCHEMA,
        "status": status,
        "run": run,
        "mode": plan["mode"],
        "principal": backend.user(),
        "operator": operator,
        "plan_hash": plan["plan_hash"],
        **executed,
    }
    return {"result": result, "post": post}


def tag_plan(
    backend: Backend,
    *,
    run: str,
    calls: Sequence[str],
    site: str,
    baseline_set: set[tuple[str, str]],
) -> dict[str, Any]:
    """Attribution: which records each manifest call's session touched. Reads only. ``calls`` are
    the call keys of the round manifest; ``baseline_set`` is the P-07 snapshot membership."""
    require_demo_site(backend, site)
    run = validate_run(run)
    day = run_day(run)
    resolved = resolve_call_sessions(backend, calls, run)
    owner = RoundOwnership(
        backend, {s for s in resolved.values() if s is not None}, run, baseline_set
    )
    found: list[tuple[str, str]] = []
    evidence: set[tuple[str, str]] = set()
    skipped: list[dict[str, Any]] = []
    for index, key in enumerate(calls):
        session = resolved[key]
        if session is None:
            # No round session carries this call key: the tag apply refuses (call_evidence_missing).
            skipped.append({"index": index, "reason": "call_evidence_missing"})
            continue
        # Protected rows of the call are identified by their key and named as evidence only.
        evidence.add(("AI Session", session))
        contact = backend.session_contact(session)  # the verified caller, if any
        if contact:
            found.append(("Contact", contact))
        for op_name, target_dt, target_name in backend.operations_for_session(session):
            evidence.add(("AI Operation", op_name))
            if target_dt == "Appointment":
                found.append(("Appointment", target_name))
                event = backend.appointment_event(target_name)
                if event:
                    found.append(("Event", event))
            elif target_dt == "HD Ticket":
                found.append(("HD Ticket", target_name))
        found.extend(("HD Ticket", ticket) for ticket in backend.handoff_tickets(session))
        # A ticket the AI created names its session in ai_session: found by that field as well.
        found.extend(("HD Ticket", ticket) for ticket in backend.tickets_for_session(session))
        for dt, name in backend.call_logs_for_session(session):
            if dt in CALL_LOG_DOCTYPES:
                evidence.add((dt, name))
        for name in backend.lifecycle_rows(key):
            evidence.add(("AI Action Log", name))
    actions: list[dict[str, str]] = []
    for dt, name in sorted(set(found)):
        if dt in PROTECTED_NO_WRITE or dt not in TAG_DOCTYPES:
            skipped.append({"doctype": dt, "name": name, "reason": "not_a_tag_doctype"})
            continue
        # Never a baseline row, by snapshot membership or by its marker.
        if (dt, name) in baseline_set:
            skipped.append({"doctype": dt, "name": name, "reason": "baseline_row"})
            continue
        if not backend.exists(dt, name):
            skipped.append({"doctype": dt, "name": name, "reason": "row_missing"})
            continue
        if dt == "Contact" and backend.creation_of(dt, name)[:10] < day:
            # A verified caller created before the run is not the round's row: never tagged.
            skipped.append({"doctype": dt, "name": name, "reason": "created_before_run"})
            continue
        tags = owner.tags(dt, name)
        if BASELINE_TAG in tags:
            skipped.append({"doctype": dt, "name": name, "reason": "baseline_row"})
            continue
        # A row that carries another round's run tag is never tagged, even with this run's tag.
        if other_round_tagged(tags, run):
            skipped.append({"doctype": dt, "name": name, "reason": "other_round_tag"})
            continue
        if run in tags:
            continue
        provenance = owner.provenance(dt, name)
        if provenance is not None:
            skipped.append({"doctype": dt, "name": name, "reason": provenance})
            continue
        actions.append({"doctype": dt, "name": name, "op": "tag"})
    return {
        "schema": TAG_PLAN_SCHEMA,
        "run": run,
        "mode": "tag",
        "actions": actions,
        "skipped": skipped,
        "evidence": [{"doctype": dt, "name": name} for dt, name in sorted(evidence)],
        "calls_without_session": sum(1 for s in resolved.values() if s is None),
        "plan_hash": plan_hash(run, site, "tag", actions),
    }


def tag_apply(
    backend: Backend,
    *,
    run: str,
    calls: Sequence[str],
    confirm_hash: str,
    operator: str,
    site: str,
    baseline_set: set[tuple[str, str]],
) -> dict[str, Any]:
    require_demo_site(backend, site)
    run = validate_run(run)
    if not isinstance(operator, str) or not _NAME_RE.fullmatch(operator):
        raise RoundResetRefused("operator")
    if backend.user() != PRINCIPAL:
        raise RoundResetRefused("principal")
    plan = tag_plan(backend, run=run, calls=calls, site=site, baseline_set=baseline_set)
    if plan["calls_without_session"]:
        # A requested call with no round session is a FAIL, never a PASS with zero writes.
        raise RoundResetRefused("call_evidence_missing", KEY_FORMAT_HINT)
    if plan["plan_hash"] != confirm_hash:
        raise RoundResetRefused("hash_mismatch")
    if any(action["doctype"] in PROTECTED_NO_WRITE for action in plan["actions"]):
        raise RoundResetRefused("protected_no_write")  # before the first write, not per row
    if any((action["doctype"], action["name"]) in baseline_set for action in plan["actions"]):
        raise RoundResetRefused("baseline_row")  # never a write to a baseline row, by snapshot
    applied = 0
    errors: list[dict[str, str]] = []
    for index, action in enumerate(plan["actions"]):
        savepoint = f"tag_{index}"
        backend.savepoint(savepoint)
        try:
            backend.add_tag(action["doctype"], action["name"], run)
            applied += 1
        except Exception as exc:
            backend.rollback(savepoint)
            errors.append({"doctype": action["doctype"], "error_class": type(exc).__name__})
    backend.commit()
    return {
        "schema": RESULT_SCHEMA,
        "status": "PASS" if not errors else "FAIL",
        "run": run,
        "operator": operator,
        "plan_hash": plan["plan_hash"],
        "applied": applied,
        "errors": errors,
        "skipped": plan["skipped"],
        "evidence": plan["evidence"],
    }


def compare(baseline: Mapping[str, Any], post: Mapping[str, Any], run: str) -> dict[str, Any]:
    """PASS iff the post-reset state matches the baseline on the rules in the plan (section 8)."""
    reasons: list[dict[str, Any]] = []
    for which, snap in (("baseline", baseline), ("post", post)):
        if snapshot_problem(snap) is not None:
            return {"status": "FAIL", "reasons": [{"rule": "snapshot_unusable", "which": which}]}
    base_rows: Mapping[str, list[dict[str, Any]]] = baseline["rows"]
    post_rows: Mapping[str, list[dict[str, Any]]] = post["rows"]
    if post.get("run") != run:
        reasons.append({"rule": "run_mismatch"})
    leads = sum(1 for row in post_rows.get(LEAD_DOCTYPE, []) if run in row.get("tags", []))
    if leads:
        reasons.append({"rule": "round_lead_present", "count": leads})

    def open_names(rows: Mapping[str, list[dict[str, Any]]], dt: str) -> set[str]:
        return {r["name"] for r in rows.get(dt, []) if r.get("state") != "Closed"}

    base_appt = open_names(base_rows, "Appointment")
    post_appt = open_names(post_rows, "Appointment")
    if base_appt != post_appt:
        reasons.append(
            {"rule": "open_appointments_differ", "baseline": len(base_appt), "post": len(post_appt)}
        )
    base_tix = open_names(base_rows, "HD Ticket")
    post_tix = open_names(post_rows, "HD Ticket")
    if base_tix != post_tix:
        reasons.append(
            {"rule": "open_tickets_differ", "baseline": len(base_tix), "post": len(post_tix)}
        )
    untagged = 0
    for dt in reset_doctypes(hard=False):
        known = {r["name"] for r in base_rows.get(dt, [])}
        for row in post_rows.get(dt, []):
            if row["name"] in known:
                continue
            tags = set(row.get("tags", []))
            if run not in tags or SUPERSEDED_TAG not in tags:
                untagged += 1
    if untagged:
        reasons.append({"rule": "untagged_extra_rows", "count": untagged})
    for dt in RETAINED:
        base_names = {r["name"] for r in base_rows.get(dt, [])}
        post_names = {r["name"] for r in post_rows.get(dt, [])}
        missing = len(base_names - post_names)
        if missing:
            reasons.append({"rule": "retained_rows_missing", "doctype": dt, "count": missing})
    return {"status": "FAIL" if reasons else "PASS", "reasons": reasons}


def summary(plan: Mapping[str, Any]) -> dict[str, Any]:
    """Counts and doctype names only. Never names of records or values."""
    by_op = Counter(a["op"] for a in plan["actions"])
    by_reason = Counter(s["reason"] for s in plan["skipped"])
    return {
        "run": plan["run"],
        "mode": plan["mode"],
        "principal": plan["principal"],
        "plan_hash": plan["plan_hash"],
        "actions": dict(sorted(by_op.items())),
        "skipped": dict(sorted(by_reason.items())),
        "absent": list(plan["absent"]),
        "calls_without_session": plan["calls_without_session"],
    }


# --- Frappe backend (runs inside the backend container, on the Hub) ---------------------------


class FrappeBackend:  # pragma: no cover - needs a Frappe bench; exercised on the Hub only
    """Reads and writes through Frappe as Administrator. Writes refuse in read-only mode."""

    def __init__(self, site: str, *, read_only: bool) -> None:
        import frappe  # type: ignore[import-not-found]

        frappe.init(site=site)
        frappe.connect()
        if frappe.local.site != site:
            frappe.destroy()
            raise RoundResetRefused("site_mismatch")
        frappe.flags.mute_emails = True
        self._f = frappe
        self._read_only = read_only

    def close(self) -> None:
        self._f.destroy()

    def _write(self) -> None:
        if self._read_only:
            raise RoundResetRefused("read_only")

    def user(self) -> str:
        return str(self._f.session.user)

    def site_name(self) -> str:
        return str(self._f.local.site)

    def site_config(self) -> Mapping[str, Any]:
        return dict(self._f.local.conf or {})

    def has_table(self, doctype: str) -> bool:
        return bool(self._f.db.has_table(doctype))

    def rows(self, doctype: str, field: str | None) -> list[tuple[str, str | None, str]]:
        cols = ["name", "creation", *([field] if field else [])]
        items = self._f.get_all(doctype, fields=cols, limit_page_length=0, ignore_permissions=True)
        return [(r["name"], r.get(field) if field else None, str(r["creation"])) for r in items]

    def tag_map(self, doctype: str) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        links = self._f.get_all(
            "Tag Link",
            filters={"document_type": doctype},
            fields=["document_name", "tag"],
            limit_page_length=0,
            ignore_permissions=True,
        )
        for link in links:
            out.setdefault(link["document_name"], set()).add(link["tag"])
        return out

    def tag_links_for_run(self, run: str) -> list[tuple[str, str]]:
        links = self._f.get_all(
            "Tag Link",
            filters={"tag": run},
            fields=["document_type", "document_name"],
            limit_page_length=0,
            ignore_permissions=True,
        )
        return [(link["document_type"], link["document_name"]) for link in links]

    def exists(self, doctype: str, name: str) -> bool:
        return bool(self._f.db.exists(doctype, name))

    def creation_of(self, doctype: str, name: str) -> str:
        value = self._f.db.get_value(doctype, name, "creation")
        return str(value) if value else ""

    def open_assignments(self, doctype: str, name: str) -> int:
        return int(
            self._f.db.count(
                "ToDo",
                {"reference_type": doctype, "reference_name": name, "status": "Open"},
            )
        )

    def sessions_by_ref(self, call_key: str) -> list[str]:
        rows = self._f.get_all(
            "AI Session",
            filters={"external_session_ref": call_key},
            fields=["name"],
            limit_page_length=0,
            ignore_permissions=True,
        )
        return [r["name"] for r in rows]

    def operations_for_session(self, session: str) -> list[tuple[str, str, str]]:
        rows = self._f.get_all(
            "AI Operation",
            filters={"session_id": session},
            fields=["name", "target_doctype", "target_name"],
            limit_page_length=0,
            ignore_permissions=True,
        )
        return [(r["name"], r["target_doctype"] or "", r["target_name"] or "") for r in rows]

    def appointment_event(self, appointment: str) -> str | None:
        value = self._f.db.get_value("Appointment", appointment, "calendar_event")
        return str(value) if value else None

    def handoff_tickets(self, session: str) -> list[str]:
        rows = self._f.get_all(
            "AI Handoff Grant",
            filters={"session": session},
            fields=["ticket"],
            limit_page_length=0,
            ignore_permissions=True,
        )
        return [r["ticket"] for r in rows if r["ticket"]]

    def session_contact(self, session: str) -> str | None:
        value = self._f.db.get_value("AI Session", session, "verified_contact")
        return str(value) if value else None

    def call_logs_for_session(self, session: str) -> list[tuple[str, str]]:
        # Names per docs/receptionist/contracts/call-logs.md section 2.
        names = (("TP Call Log", f"AI-CALL-{session}"), ("CRM Call Log", f"AI-CRM-CALL-{session}"))
        return [(dt, name) for dt, name in names if self._f.db.exists(dt, name)]

    def lifecycle_rows(self, call_key: str) -> list[str]:
        # Contract events.md: call.lifecycle rows carry details.call_key. Read-only.
        rows = self._f.get_all(
            "AI Action Log",
            filters={"action": LIFECYCLE_ACTION},
            fields=["name", "details"],
            limit_page_length=0,
            ignore_permissions=True,
        )
        out: list[str] = []
        for row in rows:
            raw = row.get("details")
            try:
                details = raw if isinstance(raw, dict) else json.loads(raw or "{}")
            except ValueError:
                continue
            if isinstance(details, dict) and details.get("call_key") == call_key:
                out.append(str(row["name"]))
        return out

    def session_creation(self, session: str) -> str:
        value = self._f.db.get_value("AI Session", session, "creation")
        return str(value) if value else ""

    def operations_on(self, doctype: str, name: str) -> list[tuple[str, str, str, str]]:
        # The AI Operations that targeted the row, oldest first. Read-only.
        rows = self._f.get_all(
            "AI Operation",
            filters={"target_doctype": doctype, "target_name": name},
            fields=["name", "session_id", "kind", "creation"],
            order_by="creation asc, name asc",
            limit_page_length=0,
            ignore_permissions=True,
        )
        return [
            (str(r["name"]), str(r["session_id"] or ""), str(r["kind"] or ""), str(r["creation"]))
            for r in rows
        ]

    def ticket_ai_session(self, name: str) -> str | None:
        # The session that created an HD Ticket (written by the AI at insert). Read-only.
        value = self._f.db.get_value("HD Ticket", name, "ai_session")
        return str(value) if value else None

    def appointments_for_event(self, event: str) -> list[str]:
        rows = self._f.get_all(
            "Appointment",
            filters={"calendar_event": event},
            pluck="name",
            limit_page_length=0,
            ignore_permissions=True,
        )
        return [str(r) for r in rows]

    def tickets_for_session(self, session: str) -> list[str]:
        # HD Tickets the AI created in this session (ai_session is written at insert). Read-only.
        rows = self._f.get_all(
            "HD Ticket",
            filters={"ai_session": session},
            fields=["name"],
            limit_page_length=0,
            ignore_permissions=True,
        )
        return [str(r["name"]) for r in rows]

    def add_tag(self, doctype: str, name: str, tag: str) -> None:
        self._write()
        if doctype in PROTECTED_NO_WRITE:
            raise RoundResetRefused("protected_no_write")
        from frappe.desk.doctype.tag.tag import add_tag  # type: ignore[import-not-found]

        add_tag(tag, doctype, name)

    def set_field(self, doctype: str, name: str, field: str, value: str) -> None:
        self._write()
        if doctype in PROTECTED_NO_WRITE:
            raise RoundResetRefused("protected_no_write")
        doc = self._f.get_doc(doctype, name)
        setattr(doc, field, value)
        doc.save(ignore_permissions=True)

    def close_assignments(self, doctype: str, name: str) -> None:
        self._write()
        if doctype in PROTECTED_NO_WRITE:
            raise RoundResetRefused("protected_no_write")
        from frappe.desk.form.assign_to import (  # type: ignore[import-not-found]
            close_all_assignments,
        )

        close_all_assignments(doctype, name, ignore_permissions=True)

    def delete(self, doctype: str, name: str, *, permanently: bool) -> None:
        self._write()
        if doctype in PROTECTED_NO_WRITE:
            raise RoundResetRefused("protected_no_write")
        try:
            # Normal delete: Frappe checks links and refuses a linked row (never force).
            self._f.delete_doc(
                doctype,
                name,
                force=False,
                ignore_permissions=True,
                delete_permanently=permanently,
            )
        except self._f.LinkExistsError:
            raise RoundResetRefused("link_exists") from None

    def delete_versions(self, doctype: str, name: str) -> None:
        self._write()
        self._f.db.delete("Version", {"ref_doctype": doctype, "docname": name})

    def deleted_document_count(self, doctype: str, name: str) -> int:
        return int(
            self._f.db.count("Deleted Document", {"deleted_doctype": doctype, "deleted_name": name})
        )

    def savepoint(self, name: str) -> None:
        self._write()
        self._f.db.savepoint(name)

    def rollback(self, name: str) -> None:
        self._f.db.rollback(save_point=name)

    def commit(self) -> None:
        self._write()
        self._f.db.commit()


# --- host side: transport, files and the command line -----------------------------------------


def load_snapshot(path: str) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise RoundResetRefused("snapshot_unreadable") from None
    if snapshot_problem(data) is not None:
        raise RoundResetRefused("snapshot_unusable")
    return cast(dict[str, Any], data)


def _settings(site: str) -> Any:  # pragma: no cover - reads the host environment
    import os

    import acc_config

    if not _TARGET_RE.fullmatch(site):
        raise RoundResetRefused("site_name")
    env_path = os.environ.get("ACC_ENV_FILE")
    env_text = Path(env_path).read_text(encoding="utf-8") if env_path else None
    settings = acc_config.load_settings(dict(os.environ), env_file_text=env_text, roles=())
    if settings.site != site:
        raise RoundResetRefused("site_mismatch")
    return settings


def _read_marker(path: str | None, site: str, now: datetime) -> dict[str, Any] | None:
    if not path:
        return None
    marker_path = Path(path)
    if not marker_path.is_file():
        raise RoundResetRefused("marker_missing")
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise RoundResetRefused("marker_format") from None
    problem = check_marker(marker, site, now)
    if problem is not None:
        raise RoundResetRefused(problem)
    return cast(dict[str, Any], marker)


def _inner_call(  # pragma: no cover - needs docker and the Hub
    site: str,
    op: str,
    *,
    run: str,
    hard: bool = False,
    marker: Mapping[str, Any] | None = None,
    pairs: set[tuple[str, str]] | None = None,
    call_keys: Sequence[str] | None = None,
    confirm: str = "",
    operator: str = "",
) -> dict[str, Any]:
    import acc_docker

    settings = _settings(site)
    container_id, _site = acc_docker.require_demo_site(acc_docker.default_runner, settings)
    argv = [
        "docker",
        "exec",
        "-i",
        "-w",
        BENCH_SITES_DIR,
        "--",
        container_id,
        BENCH_PYTHON,
        "-I",
        "-",
        "inner",
        op,
        "--site",
        site,
        "--run",
        run,
        "--baseline-pairs-json",
        pairs_to_json(pairs or set()),
        "--call-keys-json",
        json.dumps(list(call_keys or [])),
    ]
    if hard:
        argv += ["--hard-delete"]
    if marker is not None:
        # Both apply modes need the marker; the inner engine checks it, not only the host.
        argv += ["--marker-json", json.dumps(dict(marker))]
    if confirm:
        argv += ["--confirm-plan", confirm, "--operator", operator]
    if len(" ".join(argv)) > MAX_ARG_CHARS:
        raise RoundResetRefused("transport_too_large")
    script = Path(__file__).read_bytes()
    proc = subprocess.run(  # noqa: S603 - fixed argv list, no shell; the script goes on stdin
        argv, input=script, capture_output=True, timeout=COMMAND_TIMEOUT, check=False
    )
    lines = proc.stdout.decode("utf-8", "replace").strip().splitlines()
    try:
        payload = json.loads(lines[-1]) if lines else {}
    except ValueError:
        payload = {}
    if proc.returncode != 0 or not payload.get("ok"):
        raise RoundResetRefused(
            str(payload.get("code") or "backend_error"), str(payload.get("hint") or "")
        )
    return dict(payload["result"])


def _out_dir(path: str) -> Path:
    out = Path(path)
    out.mkdir(parents=True, exist_ok=True)
    return out


def _write_json(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _load_json_file(path: str) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise RoundResetRefused("manifest_unreadable") from None


def load_manifest(path: str, *, run: str, site: str) -> list[str]:
    """The call keys of a round call manifest, checked against this run and this site."""
    return validate_manifest(_load_json_file(path), run=run, site=site)


def cmd_plan(args: argparse.Namespace) -> int:  # pragma: no cover - host transport
    now = datetime.now(UTC)
    baseline = load_snapshot(args.baseline)
    call_keys = load_manifest(args.calls_manifest, run=args.run, site=args.site)
    marker = _read_marker(args.backup_marker, args.site, now) if args.hard_delete else None
    res = _inner_call(
        args.site,
        "plan",
        run=args.run,
        hard=args.hard_delete,
        marker=marker,
        pairs=baseline_pairs(baseline),
        call_keys=call_keys,
    )
    out = _out_dir(args.out)
    _write_json(out / "pre-reset.json", res["pre"])
    _write_json(out / "reset-plan.json", res["plan"])
    print(json.dumps({"status": "PLAN", **summary(res["plan"])}, sort_keys=True))
    return EXIT_PASS


def cmd_apply(args: argparse.Namespace) -> int:  # pragma: no cover - host transport
    now = datetime.now(UTC)
    baseline = load_snapshot(args.baseline)
    call_keys = load_manifest(args.calls_manifest, run=args.run, site=args.site)
    # Default and hard apply both need a fresh marker (the inner engine refuses without one).
    marker = _read_marker(args.backup_marker, args.site, now)
    res = _inner_call(
        args.site,
        "apply",
        run=args.run,
        hard=args.hard_delete,
        marker=marker,
        pairs=baseline_pairs(baseline),
        call_keys=call_keys,
        confirm=args.confirm_plan,
        operator=args.operator,
    )
    comparison = compare(baseline, res["post"], args.run)
    result = res["result"]
    status = "PASS" if result["status"] == "PASS" and comparison["status"] == "PASS" else "FAIL"
    out = _out_dir(args.out)
    _write_json(out / "post-reset.json", res["post"])
    report = {"status": status, "result": result, "compare": comparison}
    _write_json(out / "reset-result.json", report)
    print(
        json.dumps(
            {
                "status": status,
                "run": args.run,
                "applied": result["applied"],
                "already_gone": result["already_gone"],
                "blocked": len(result["blocked"]),
                "blocked_classes": sorted({b["error_class"] for b in result["blocked"]}),
                "error_classes": sorted({e["error_class"] for e in result["errors"]}),
                "compare": comparison["status"],
                "compare_rules": sorted({r["rule"] for r in comparison["reasons"]}),
            },
            sort_keys=True,
        )
    )
    return EXIT_PASS if status == "PASS" else EXIT_FAIL


def cmd_tag(args: argparse.Namespace) -> int:  # pragma: no cover - host transport
    baseline = load_snapshot(args.baseline)
    call_keys = load_manifest(args.calls_manifest, run=args.run, site=args.site)
    pairs = baseline_pairs(baseline)
    out = _out_dir(args.out)
    if not args.confirm_plan:
        res = _inner_call(args.site, "tag-plan", run=args.run, pairs=pairs, call_keys=call_keys)
        _write_json(out / "tag-plan.json", res["plan"])
        print(
            json.dumps(
                {
                    "status": "TAG-PLAN",
                    "actions": len(res["plan"]["actions"]),
                    "calls_without_session": res["plan"]["calls_without_session"],
                },
                sort_keys=True,
            )
        )
        return EXIT_PASS
    res = _inner_call(
        args.site,
        "tag-apply",
        run=args.run,
        pairs=pairs,
        call_keys=call_keys,
        confirm=args.confirm_plan,
        operator=args.operator,
    )
    _write_json(out / "tag-result.json", res["result"])
    print(json.dumps({"status": res["result"]["status"], "applied": res["result"]["applied"]}))
    return EXIT_PASS if res["result"]["status"] == "PASS" else EXIT_FAIL


def cmd_compare(args: argparse.Namespace) -> int:
    baseline = load_snapshot(args.baseline)
    post = load_snapshot(args.post)
    result = compare(baseline, post, validate_run(args.run))
    print(json.dumps(result, sort_keys=True))
    return EXIT_PASS if result["status"] == "PASS" else EXIT_FAIL


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Tagged round reset (S3-6). Default deletes nothing.")
    sub = ap.add_subparsers(dest="command", required=True)

    def hard_args(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--hard-delete",
            action="store_true",
            help="DELETE run-tagged rows. NEEDS OWNER OK; this flag does not grant it. "
            "Also needs a fresh --backup-marker.",
        )
        p.add_argument(
            "--backup-marker",
            help="JSON {site, taken_at} from a backup, <= 6 h old; apply needs it in both modes",
        )

    manifest_help = "round call manifest JSON {run, site, call_keys} written by the harness"
    plan = sub.add_parser("plan", help="dry run: snapshot and plan, writes nothing to the site")
    plan.add_argument("--run", required=True)
    plan.add_argument("--site", required=True)
    plan.add_argument("--baseline", required=True, help="baseline snapshot (P-07)")
    plan.add_argument("--calls-manifest", required=True, help=manifest_help)
    plan.add_argument("--out", required=True)
    hard_args(plan)
    plan.set_defaults(func=cmd_plan)

    apply = sub.add_parser("apply", help="confirmed run: needs the plan hash from the dry run")
    apply.add_argument("--run", required=True)
    apply.add_argument("--site", required=True)
    apply.add_argument("--baseline", required=True)
    apply.add_argument("--calls-manifest", required=True, help=manifest_help)
    apply.add_argument("--confirm-plan", required=True, help="plan_hash from the dry run")
    apply.add_argument("--operator", required=True, help="role label, never a personal name")
    apply.add_argument("--out", required=True)
    hard_args(apply)
    apply.set_defaults(func=cmd_apply)

    tag = sub.add_parser("tag", help="attribute a run to the records its calls touched")
    tag.add_argument("--run", required=True)
    tag.add_argument("--site", required=True)
    tag.add_argument("--baseline", required=True, help="baseline snapshot (P-07)")
    tag.add_argument("--calls-manifest", required=True, help=manifest_help)
    tag.add_argument("--out", required=True)
    tag.add_argument("--confirm-plan")
    tag.add_argument("--operator", default="")
    tag.set_defaults(func=cmd_tag)

    comp = sub.add_parser("compare", help="compare a post snapshot with the baseline (no site)")
    comp.add_argument("--baseline", required=True)
    comp.add_argument("--post", required=True)
    comp.add_argument("--run", required=True)
    comp.set_defaults(func=cmd_compare)
    return ap


def _inner_main(argv: Sequence[str]) -> int:  # pragma: no cover - runs inside the container
    ap = argparse.ArgumentParser(prog="acc_round_reset inner")
    ap.add_argument("op", choices=("plan", "apply", "tag-plan", "tag-apply"))
    ap.add_argument("--site", required=True)
    ap.add_argument("--run", required=True)
    ap.add_argument("--hard-delete", action="store_true")
    ap.add_argument("--marker-json", default="")
    ap.add_argument("--baseline-pairs-json", default="[]")
    ap.add_argument("--call-keys-json", default="[]")
    ap.add_argument("--confirm-plan", default="")
    ap.add_argument("--operator", default="")
    args = ap.parse_args(list(argv))
    backend = None
    try:
        if not _TARGET_RE.fullmatch(args.site):
            raise RoundResetRefused("site_name")
        now = datetime.now(UTC)
        marker = json.loads(args.marker_json) if args.marker_json else None
        pairs = pairs_from_json(args.baseline_pairs_json)
        call_keys = validate_call_keys(json.loads(args.call_keys_json))
        # Opens only the site named here; the demo marker and allowlist are checked in the engine
        # (require_demo_site) before any planning or write, and the confirmation binds this site.
        backend = FrappeBackend(args.site, read_only=args.op in ("plan", "tag-plan"))
        if args.op == "plan":
            plan, pre = build_plan(
                backend,
                run=args.run,
                hard=args.hard_delete,
                baseline_set=pairs,
                marker=marker,
                site=args.site,
                now=now,
                call_keys=call_keys,
            )
            payload: dict[str, Any] = {"plan": plan, "pre": pre}
        elif args.op == "apply":
            payload = apply_reset(
                backend,
                run=args.run,
                hard=args.hard_delete,
                baseline_set=pairs,
                marker=marker,
                site=args.site,
                now=now,
                confirm_hash=args.confirm_plan,
                operator=args.operator,
                call_keys=call_keys,
            )
        elif args.op == "tag-plan":
            plan = tag_plan(
                backend, run=args.run, calls=call_keys, site=args.site, baseline_set=pairs
            )
            payload = {"plan": plan}
        else:
            payload = {
                "result": tag_apply(
                    backend,
                    run=args.run,
                    calls=call_keys,
                    confirm_hash=args.confirm_plan,
                    operator=args.operator,
                    site=args.site,
                    baseline_set=pairs,
                )
            }
        print(json.dumps({"ok": True, "result": payload}, sort_keys=True))
        return EXIT_PASS
    except RoundResetRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "hint": exc.hint}, sort_keys=True))
        return EXIT_FAIL
    except Exception as exc:
        print(json.dumps({"ok": False, "code": type(exc).__name__}, sort_keys=True))
        return EXIT_FAIL
    finally:
        if backend is not None:
            backend.close()


def main(argv: Sequence[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list[:1] == ["inner"]:
        return _inner_main(args_list[1:])
    args = _parser().parse_args(args_list)
    try:
        return int(args.func(args))
    except RoundResetRefused as exc:
        out = {"status": "REFUSED", "code": exc.code, "hint": exc.hint}
        print(json.dumps(out, sort_keys=True))
        return EXIT_USAGE if exc.code in USAGE_CODES else EXIT_FAIL
    except Exception as exc:
        print(json.dumps({"status": "FAIL", "error_class": type(exc).__name__}, sort_keys=True))
        return EXIT_FAIL


if __name__ == "__main__":
    raise SystemExit(main())
