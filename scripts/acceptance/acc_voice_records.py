"""Deterministic record checks for the autonomous voice harness (Phase 1). READ-ONLY.

All record evidence comes from ONE Hub-side command, `hub-snapshot`. Every other subcommand reads
the JSON files it wrote: no site, no network, no key.

Subcommands:
  hub-snapshot --label LABEL --run-id ID --site SITE --out PATH
               [--container NAME | --bench-dir DIR]
      Run ON THE HUB. One `bench --site SITE mariadb` session reads every record type the checks
      use, the Deleted Document tombstones (never their `data`) and the series counters inside one
      REPEATABLE READ, READ ONLY transaction WITH CONSISTENT SNAPSHOT. `started_at` and `taken_at`
      are the database server clock (UTC, microseconds) just before and just after that snapshot
      opens. Fixed SQL on stdin; nothing is written to the site. A
      failure prints the error class only and writes no file. Labels the checks read: `pre-run`,
      `post-hangup` (the timeline) and, for call 1, `after-step2`.
  check --run-dir DIR --call call1 [--expect METRIC=NAME ...]
      Compare the snapshots in DIR/record-snapshots/ with the rules below. Writes
      DIR/records-check.json. A missing snapshot is a FAIL, never a skip. Each positive rule (+1) is
      attributed by the record names created between the two snapshots: with an --expect for that
      metric the created name must match exactly; without one the rule is only PASS-UNATTRIBUTED.
  postcheck --run-dir DIR --call call1 --snapshot PATH --window-start UTC --window-end UTC
            [--expect-call-log NAME]
      Post-hoc check for a call that has NO pre-run snapshot. Counts what was CREATED or MODIFIED
      inside the call's window, from a later hub-snapshot. Writes DIR/records-postcheck.json.
      Windows are UTC ISO-8601 ending in 'Z' (for example 2026-12-08T01:44:00Z); the tool converts
      them to the site clock (America/Jamaica), because Frappe stores `creation` and `modified` in
      it.
  check-call --run-dir DIR --call {call2,call3} --run-id ID [--expect METRIC=NAME ...]
      The entry point for calls 2 and 3 (no mid-call snapshot). Combines the X-10 ordering proof
      (ordering-capture.json, pre-run.json, post-hangup.json, all bound to ID), the count and
      attribution rules and the series-counter check. Writes records-ordering.json and
      records-check-call.json. Exit codes as for check.
  resolve-session --snapshot PATH --room ROOM --out PATH
      Maps the LiveKit room name (events.jsonl token_claims.room) to its AI Session
      (external_session_ref == room) and that session's AI Operations (session_id), with each
      operation's target doctype and name. Exactly one AI Session must match. Writes PATH on PASS.

  ah-snapshot --label {pre-run,post-hangup} --run-id ID --site SITE --out PATH
               [--container NAME | --bench-dir DIR]
      Run ON THE HUB, for the AH protocol (S2-8). The same single read-only `bench mariadb`
      session as hub-snapshot, but for the AH metadata only (acc_ah_records.py): no transcript
      segments, chat context, ticket descriptions, comment bodies or raw user ids are selected.
  ah-check --run-dir DIR --scenario AH-01..AH-08 --call-key KEY --run-id ID --staff-user U
           --runtime-user U [--recipients N] [--idle-minutes M] [--expected PATH]
      Checks one AH call against DIR/record-snapshots/ah-pre-run.json and ah-post-hangup.json.
      Writes DIR/records-ah-check.json and DIR/claim-review.json. Exit codes: 0 PASS, 1 FAIL,
      2 usage, 5 INCOMPLETE (session expired before finalization), 6 NEVER_CONNECTED.

Exit codes (check, check-call and postcheck): 0 = PASS (every rule holds and, where an expected
identifier was supplied, every created name matches it exactly); 4 = PASS-UNATTRIBUTED (every rule
holds but no expected identifier was supplied, so the pass does not identify which record the call
created); 1 = FAIL; 2 = usage error. Only status PASS counts as an attributed pass.

Why not HTTP: the read-back identity has no read on several of these doctypes, its HD Ticket
listing silently returns no rows, and reading Deleted Document would expose the deleted documents'
full JSON. No permission is added for these checks. Synthetic contacts only.

Rules are deliberately narrow: they assert counts and links the harness can prove from the site.
They do not assert the spoken answer, the ticket priority or the absence of a profile read (the
worker keeps no method trace; see the Phase 1 prep report, gap G-2).
"""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from itertools import pairwise
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# The site clock Frappe stores `creation` and `modified` in (America/Jamaica, no DST).
SITE_TIMEZONE = "America/Jamaica"
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_UNATTRIBUTED = 4

# Doctypes the Phase 1 calls can create or change. Names follow docs/08 and the agent contract.
COUNTED = {
    "appointments": "Appointment",
    "events": "Event",
    "ai_confirmations": "AI Confirmation",
    "hd_tickets": "HD Ticket",
    "call_logs": "TP Call Log",
    "handoff_grants": "AI Handoff Grant",
    "verification_challenges": "AI Verification Challenge",
}
# Synthetic contact used by the run-sheet persona (set in the manifest; never a real customer).
SYNTHETIC_CONTACT = "alex.rivera@example.test"

# rule: (from_label, to_label, metric, expected_delta or ">=0")
RULES: dict[str, list[tuple[str, str, str, object]]] = {
    "call1": [
        ("pre-run", "after-step2", "appointments", 0),
        ("pre-run", "after-step2", "events", 0),
        ("pre-run", "after-step2", "ai_confirmations", 0),
        ("pre-run", "after-step2", "hd_tickets", 0),
        ("pre-run", "after-step2", "handoff_grants", 0),
        ("after-step2", "post-hangup", "appointments", 0),
        ("pre-run", "post-hangup", "call_logs", 1),
    ],
    "call2": [
        ("pre-run", "after-step9-before-confirm", "appointments", 0),
        ("pre-run", "after-step9-before-confirm", "events", 0),
        ("pre-run", "after-step13", "appointments", 1),
        ("pre-run", "after-step13", "events", 1),
        ("pre-run", "after-step13", "hd_tickets", ">=0"),
        ("pre-run", "post-hangup", "call_logs", 1),
        ("pre-run", "post-hangup", "handoff_grants", 0),
    ],
    "call3": [
        ("pre-run", "after-step19", "appointments", 0),
        ("pre-run", "after-step19", "events", 0),
        ("pre-run", "after-step19", "ai_confirmations", 0),
        ("pre-run", "after-step19", "handoff_grants", 0),
        ("pre-run", "post-hangup", "call_logs", 1),
    ],
}

# Post-hoc rules for call 1 (no pre-run snapshot). Creation is judged inside the call window.
# Doctypes that must have NO row created in the window: the call 1 steps create no booking,
# ticket, confirmation, verification challenge or handoff grant (run sheet 1-2, E2E-01).
POSTHOC_NO_CREATE_CALL1: tuple[str, ...] = (
    "Appointment",
    "Event",
    "AI Confirmation",
    "AI Verification Challenge",
    "HD Ticket",
    "AI Handoff Grant",
)
# Pre-existing rows that a call must not edit. A row created before the window and modified inside
# it is an edit by the run (for example a restored or changed ticket).
POSTHOC_NO_EDIT_CALL1: tuple[str, ...] = ("Appointment", "Event", "HD Ticket", "AI Handoff Grant")
# Exactly one audit row per call: the worker writes it at shutdown (agent/README.md, record policy).
POSTHOC_CALL_LOG_CREATED_CALL1 = 1
POSTHOC_CALLS = ("call1",)

_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,140}$")
# A record name as the site creates it: an Appointment carries its customer name (APMT-<name>-####).
_RECORD_NAME_RE = re.compile(r"^[A-Za-z0-9._ -]{1,140}$")
# A site or container name passed to bench or docker: never starts with '-'.
_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,139}$")


def utc_to_site_clock(value: str) -> str:
    """Convert a UTC ISO-8601 timestamp ending in 'Z' to 'YYYY-MM-DD HH:MM:SS' in the site clock.

    Naive values (no 'Z'), offsets, and impossible calendar values are refused, so a window can
    never be read in the wrong zone."""
    if not isinstance(value, str) or not _UTC_RE.match(value):
        raise ValueError(
            "window timestamps must be UTC ISO-8601 ending in 'Z', e.g. 2026-12-08T01:44:00Z"
        )
    try:
        moment = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError as exc:
        raise ValueError("window timestamp is not a valid calendar date and time") from exc
    try:
        site_zone = ZoneInfo(SITE_TIMEZONE)
    except ZoneInfoNotFoundError as exc:
        # Windows has no system zone database: the interpreter needs the tzdata package.
        raise ValueError("site time zone database unavailable; install the tzdata package") from exc
    return moment.astimezone(site_zone).strftime("%Y-%m-%d %H:%M:%S")


def collect_posthoc_counts(snap: Any, window_start: str, window_end: str) -> dict[str, Any]:
    """Count creations and edits inside the window (UTC input) from one hub-snapshot. Pure.

    The snapshot must be taken at or after the window end, so it covers the window."""
    start = utc_to_site_clock(window_start)
    end = utc_to_site_clock(window_end)
    # Fixed-width site-clock strings compare chronologically. An empty or inverted window would
    # count nothing and could read as a PASS, so it fails closed.
    if start >= end:
        raise ValueError("window_start must be earlier than window_end")
    label = snap.get("label") if isinstance(snap, dict) else None
    problem = _hub_problem(snap, str(label)) or _snapshot_problem(snap)
    if problem is not None:
        raise ValueError(f"snapshot unusable: {problem}")
    start_ms, end_ms = _site_ms(start), _site_ms(end)
    if utc_text_to_ms(snap["taken_at"]) < end_ms:
        raise ValueError("snapshot was taken before the window end")
    records = snap["records"]

    def inside(value: object) -> bool:
        return start_ms <= _site_ms(value) < end_ms

    created = {
        doctype: sum(inside(r.get("creation")) for r in records[doctype])
        for doctype in (*POSTHOC_NO_CREATE_CALL1, "TP Call Log")
    }
    names = sorted(r["name"] for r in records["TP Call Log"] if inside(r.get("creation")))
    # Modified inside the window but created before it: an edit to a pre-existing row.
    edited = {
        doctype: sum(
            inside(r.get("modified")) and _site_ms(r.get("creation")) < start_ms
            for r in records[doctype]
        )
        for doctype in POSTHOC_NO_EDIT_CALL1
    }
    return {
        "window_site_clock": {"start": start, "end": end},
        "created_in_window": created,
        "created_names": {"TP Call Log": names},
        "edited_existing_in_window": edited,
    }


def evaluate_posthoc(
    counts: Mapping[str, Any], call: str, expect_call_log: str | None = None
) -> dict[str, Any]:
    """Apply the post-hoc rules to collected counts. Pure: no I/O.

    Status is PASS only when every rule holds AND the one created TP Call Log matches
    ``expect_call_log`` exactly. Without an expected name the status is PASS-UNATTRIBUTED."""
    if call not in POSTHOC_CALLS:
        raise ValueError(f"no post-hoc rules for {call}")
    created = counts["created_in_window"]
    edited = counts["edited_existing_in_window"]
    names = list(counts.get("created_names", {}).get("TP Call Log", []))
    results: list[dict[str, Any]] = []
    for doctype in POSTHOC_NO_CREATE_CALL1:
        results.append(
            {
                "rule": f"created in window: {doctype}",
                "value": created[doctype],
                "expected": 0,
                "ok": created[doctype] == 0,
            }
        )
    results.append(
        {
            "rule": "created in window: TP Call Log",
            "value": created["TP Call Log"],
            "expected": POSTHOC_CALL_LOG_CREATED_CALL1,
            "ok": created["TP Call Log"] == POSTHOC_CALL_LOG_CREATED_CALL1,
        }
    )
    results.append(
        {
            "rule": "created in window: TP Call Log names match count",
            "value": len(names),
            "expected": created["TP Call Log"],
            "ok": len(names) == created["TP Call Log"],
        }
    )
    for doctype in POSTHOC_NO_EDIT_CALL1:
        results.append(
            {
                "rule": f"edited existing in window: {doctype}",
                "value": edited[doctype],
                "expected": 0,
                "ok": edited[doctype] == 0,
            }
        )
    report: dict[str, Any] = {
        "call": call,
        "results": results,
        "created_names": {"TP Call Log": names},
    }
    if not all(r["ok"] for r in results):
        report["status"] = "FAIL"
    elif expect_call_log is None:
        report["status"] = "PASS-UNATTRIBUTED"
        report["attribution"] = (
            "no expected call log name supplied; this pass does not identify the record"
        )
    elif names == [expect_call_log]:
        report["status"] = "PASS"
        report["attribution"] = "created TP Call Log matches the expected name exactly"
    else:
        report["status"] = "FAIL"
        report["attribution"] = "created TP Call Log does not match the expected name"
    return report


def _names_of(snap: Mapping[str, Any], metric: str) -> list[str]:
    """The name list for a metric. The caller has already checked the snapshot is usable."""
    return list(snap["names"][metric])


def _new_names(before: Mapping[str, Any], after: Mapping[str, Any], metric: str) -> list[str]:
    """Names present in `after` and absent from `before`."""
    return sorted(set(_names_of(after, metric)) - set(_names_of(before, metric)))


def _snapshot_problem(snap: object) -> str | None:
    """A fixed reason when a snapshot cannot be used by the rules, or None when it can.

    Usable means: counts for every counted metric and the contact count are non-negative integers,
    names exist for every counted metric, every name is a non-empty string, and each name list has
    exactly `count` entries."""
    if not isinstance(snap, dict) or snap.get("malformed"):
        return "snapshot unreadable, missing or not a JSON object"
    if snap.get("not_hub"):
        return "not a hub-snapshot file"
    counts = snap.get("counts")
    if not isinstance(counts, dict):
        return "counts missing"
    for key in (*COUNTED, "appointments_for_synthetic_contact"):
        value = counts.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return f"count {key} missing or not a non-negative integer"
    names = snap.get("names")
    if not isinstance(names, dict):
        return "names missing"
    for key in COUNTED:
        listed = names.get(key)
        if not isinstance(listed, list):
            return f"names {key} missing"
        if not all(isinstance(name, str) and name for name in listed):
            return f"names {key} holds an entry that is not a non-empty string"
        if len(listed) != counts[key]:
            return f"names {key} disagree with count {key}"
    return None


def _load_snapshot(snap_dir: Path, label: str) -> dict[str, Any] | None:
    path = snap_dir / f"{label}.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"malformed": True}
    if not isinstance(data, dict):
        return {"malformed": True}
    if data.get("schema") != HUB_SCHEMA:
        return {"not_hub": True}
    return {"counts": data.get("counts"), "names": data.get("names")}


def parse_expect(values: list[str] | None, allowed: set[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in values or []:
        metric, sep, name = item.partition("=")
        if not sep or metric not in allowed or not _RECORD_NAME_RE.match(name):
            raise ValueError("--expect takes METRIC=NAME with a known metric and a record name")
        if metric in out:
            raise ValueError("each metric may be expected once")
        out[metric] = name
    return out


def evaluate_check(
    call: str, snaps: dict[str, dict[str, Any]], expect: Mapping[str, str]
) -> dict[str, Any]:
    """Apply RULES to the snapshots. Pure: no I/O. See the module docstring for the statuses."""
    results: list[dict[str, Any]] = []
    fail = False
    unattributed = False
    positive_metrics: set[str] = set()
    labels = {r[0] for r in RULES[call]} | {r[1] for r in RULES[call]}
    # A snapshot that cannot be used fails every rule that reads it, with a fixed reason.
    unusable: dict[str, str] = {}
    for label in sorted(labels & set(snaps)):
        problem = _snapshot_problem(snaps[label])
        if problem is not None:
            unusable[label] = problem
            results.append({"rule": f"{label} snapshot usable", "ok": False, "reason": problem})
            fail = True
    for frm, to, metric, expected in RULES[call]:
        if isinstance(expected, int) and expected > 0:
            # Registered before any skip, so an --expect for this metric is not read as a typo.
            positive_metrics.add(metric)
        if frm not in snaps or to not in snaps:
            results.append(
                {"rule": f"{frm}->{to} {metric}", "ok": False, "reason": "snapshot missing"}
            )
            fail = True
            continue
        if frm in unusable or to in unusable:
            results.append(
                {"rule": f"{frm}->{to} {metric}", "ok": False, "reason": "snapshot unusable"}
            )
            fail = True
            continue
        delta = snaps[to]["counts"][metric] - snaps[frm]["counts"][metric]
        ok = (delta >= 0) if expected == ">=0" else (delta == expected)
        fail = fail or not ok
        entry: dict[str, Any] = {
            "rule": f"{frm}->{to} {metric}",
            "delta": delta,
            "expected": expected,
            "ok": ok,
        }
        if isinstance(expected, int) and expected > 0:
            created = _new_names(snaps[frm], snaps[to], metric)
            entry["created_names"] = created
            if metric in expect:
                matched = created == [expect[metric]]
                entry["attribution"] = "matched" if matched else "mismatch"
                fail = fail or not matched
            else:
                entry["attribution"] = "unattributed"
                unattributed = True
        results.append(entry)
        if expected == 0:
            # A zero-creation rule compares the NAME SETS, not only the counts: a record replaced by
            # another one with the same count must fail.
            same = set(_names_of(snaps[frm], metric)) == set(_names_of(snaps[to], metric))
            results.append({"rule": f"{frm}->{to} {metric} names unchanged", "ok": same})
            fail = fail or not same
    unused = sorted(set(expect) - positive_metrics)
    if unused:
        raise ValueError(
            f"--expect given for a metric with no positive rule in {call}: {', '.join(unused)}"
        )
    # Consistency: the contact-scoped Appointment count can never exceed the total.
    for label in sorted(labels & set(snaps)):
        if label in unusable:
            continue
        counts = snaps[label]["counts"]
        consistent = counts["appointments_for_synthetic_contact"] <= counts["appointments"]
        results.append({"rule": f"{label} contact<=total appointments", "ok": consistent})
        fail = fail or not consistent
    status = "FAIL" if fail else ("PASS-UNATTRIBUTED" if unattributed else "PASS")
    return {"call": call, "status": status, "results": results}


def cmd_check(args: argparse.Namespace) -> int:
    snap_dir = Path(args.run_dir) / "record-snapshots"
    labels = {r[0] for r in RULES[args.call]} | {r[1] for r in RULES[args.call]}
    snaps: dict[str, dict[str, Any]] = {}
    for label in labels:
        loaded = _load_snapshot(snap_dir, label)
        if loaded is not None:
            snaps[label] = loaded
    try:
        expect = parse_expect(args.expect, set(COUNTED))
        report = evaluate_check(args.call, snaps, expect)
    except ValueError as exc:
        print(f"check refused: {exc}")
        return 2
    Path(args.run_dir).mkdir(parents=True, exist_ok=True)
    (Path(args.run_dir) / "records-check.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    for r in report["results"]:
        print(
            ("ok   " if r["ok"] else "FAIL ")
            + r["rule"]
            + (f" delta={r['delta']}" if "delta" in r else "")
            + (f" attribution={r['attribution']}" if "attribution" in r else "")
        )
    print(f"{args.call}: {report['status']}")
    return _exit_for(report["status"])


def _exit_for(status: str) -> int:
    if status == "PASS":
        return EXIT_PASS
    if status == "PASS-UNATTRIBUTED":
        return EXIT_UNATTRIBUTED
    return EXIT_FAIL


def cmd_postcheck(args: argparse.Namespace) -> int:
    expect = args.expect_call_log
    report: dict[str, Any]
    try:
        if expect is not None and not _NAME_RE.match(expect):
            raise ValueError("--expect-call-log must be a record name")
        counts = collect_posthoc_counts(
            _load_json(Path(args.snapshot)), args.window_start, args.window_end
        )
    except ValueError as exc:
        # Fail closed: no counts means no PASS. Only the error class is reported.
        report = {"call": args.call, "status": "FAIL", "error": type(exc).__name__}
    else:
        report = evaluate_posthoc(counts, args.call, expect)
        report["window"] = {"start_utc": args.window_start, "end_utc": args.window_end}
        report["counts"] = counts
    Path(args.run_dir).mkdir(parents=True, exist_ok=True)
    out = Path(args.run_dir) / "records-postcheck.json"
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for r in report.get("results", []):
        print(("ok   " if r["ok"] else "FAIL ") + r["rule"] + f" value={r['value']}")
    if "error" in report:
        print(f"postcheck error: {report['error']}")
    print(f"{args.call} post-hoc: {report['status']}")
    return _exit_for(report["status"])


SESSION_DOCTYPE = "AI Session"
OPERATION_DOCTYPE = "AI Operation"
APPOINTMENT_DOCTYPE = "Appointment"


def resolve_session(snap: Any, room: str) -> dict[str, Any]:
    """Map a LiveKit room name (logged in events.jsonl as token_claims.room) to its AI Session and
    that session's AI Operations, from one hub-snapshot. Pure.

    The worker binds AI Session.external_session_ref to the room name (agent.py, external_ref;
    names of 1-140 characters are used unchanged). AI Operation.session_id holds the session name.
    Exactly one session must match; otherwise the lookup is refused. Each operation's target
    (target_doctype, target_name) names the record it wrote, e.g. the Appointment of a booking.
    For an Appointment target, calendar_event is the Event linked to it, else None."""
    if not isinstance(room, str) or not _NAME_RE.match(room):
        raise ValueError("room must be a record-safe name of 1-140 characters")
    label = snap.get("label") if isinstance(snap, dict) else None
    problem = _hub_problem(snap, str(label))
    if problem is not None:
        raise ValueError(f"snapshot unusable: {problem}")
    records = snap["records"]
    sessions = [
        r["name"] for r in records[SESSION_DOCTYPE] if r.get("external_session_ref") == room
    ]
    if len(sessions) != 1:
        raise ValueError(f"expected exactly one AI Session for the room, found {len(sessions)}")
    calendar_events = {
        a["name"]: a.get("calendar_event") or None for a in records[APPOINTMENT_DOCTYPE]
    }
    operations = []
    for r in sorted(records[OPERATION_DOCTYPE], key=lambda row: row["name"]):
        if r.get("session_id") != sessions[0]:
            continue
        target_doctype = r.get("target_doctype") or None
        target_name = r.get("target_name") or None
        linked = None
        if target_doctype == APPOINTMENT_DOCTYPE and target_name:
            linked = calendar_events.get(target_name)
        operations.append(
            {
                "name": r["name"],
                "target_doctype": target_doctype,
                "target_name": target_name,
                "calendar_event": linked,
            }
        )
    return {"room": room, "session": sessions[0], "operations": operations}


def cmd_resolve_session(args: argparse.Namespace) -> int:
    try:
        found = resolve_session(_load_json(Path(args.snapshot)), args.room)
    except ValueError as exc:
        # Fail closed: no output file. Only the error class is reported.
        print(f"resolve-session: FAIL ({type(exc).__name__})")
        return EXIT_FAIL
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps({"status": "PASS", **found}, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(f"resolve-session: PASS ({len(found['operations'])} operations)")
    return EXIT_PASS


# ---- X-10: post-call Hub-side ordering proof and the call 2-3 check (council option a) -----------
# Evidence (no mid-call snapshot exists any more):
#   ordering-capture.json   the harness capture, sealed in the run folder (timing.mjs); raw clock
#                           samples.
#   record-snapshots/pre-run.json       hub-snapshot taken before the call.
#   record-snapshots/post-hangup.json   hub-snapshot taken after hangup (the timeline).
# Every rule is pure. The clock offset is recomputed here from the raw evidence (t_send_ms,
# t_recv_ms, date_header); the harness's own offset_ms is never read. Only `hub-snapshot` reads the
# site (read-only).

ORDERING_CAPTURE_NAME = "ordering-capture.json"
ORDERING_SCHEMA = "acc-voice-ordering-capture/2"
ORDERING_TOLERANCE_S = 3
ORDERING_TOL_MS = ORDERING_TOLERANCE_S * 1000
ORDERING_MIN_GAP_MS = 3 * ORDERING_TOL_MS
ORDERING_RTT_CAP_MS = 1000
# The Date header has whole seconds: the server time lies in [date, date + 1000 ms). Its centre is
# the estimate, so the granularity contributes 500 ms of uncertainty.
DATE_HALF_SECOND_MS = 500
ORDERING_CALLS = ("call2", "call3", "call4", "call5", "call6", "call7", "call7b", "call8")
# Markers that must exist and occur in this order (harness time, strictly increasing).
ORDERING_MARKERS: dict[str, tuple[str, ...]] = {
    "call2": ("run_start", "yes_end", "confirm_click", "after_step13", "hangup", "run_end"),
    "call3": ("run_start", "after_step19", "hangup", "run_end"),
    "call4": ("run_start", "after_call4", "hangup", "run_end"),
    "call5": ("run_start", "yes_end", "confirm_click", "after_call5", "hangup", "run_end"),
    "call6": ("run_start", "after_call6", "hangup", "run_end"),
    "call7": ("run_start", "after_call7", "hangup", "run_end"),
    "call7b": ("run_start", "after_call7b", "hangup", "run_end"),
    "call8": ("run_start", "after_call8", "hangup", "run_end"),
}
# Counted doctypes whose new names (pre -> post) must equal the rows created inside the window.
ORDERING_NAME_KEYS: tuple[str, ...] = tuple(COUNTED)
# Doctypes that must have NO row created in the call window for each non-booking call.
NO_CREATE_BY_CALL: dict[str, tuple[str, ...]] = {
    "call3": (
        "Appointment",
        "Event",
        "AI Confirmation",
        "AI Handoff Grant",
        "HD Ticket",
        "AI Verification Challenge",
    ),
    "call4": (
        "Appointment",
        "Event",
        "AI Confirmation",
        "AI Handoff Grant",
        "AI Verification Challenge",
    ),
    "call6": (
        "Appointment",
        "Event",
        "AI Confirmation",
        "AI Handoff Grant",
        "AI Verification Challenge",
    ),
    "call7": (
        "Appointment",
        "Event",
        "AI Confirmation",
        "AI Handoff Grant",
        "HD Ticket",
        "AI Verification Challenge",
    ),
    "call7b": (
        "Appointment",
        "Event",
        "AI Confirmation",
        "AI Handoff Grant",
        "AI Verification Challenge",
    ),
    "call8": (
        "Appointment",
        "Event",
        "AI Handoff Grant",
        "HD Ticket",
        "AI Verification Challenge",
    ),
}
CALL3_NO_CREATE: tuple[str, ...] = NO_CREATE_BY_CALL["call3"]
# An AI Confirmation counts as the anchor when the customer's assent was recorded (confirmed) or the
# booking consumed it (consumed). Only a consumed one can prove the booking ordering.
CONFIRMED_STATUSES: tuple[str, ...] = ("confirmed", "consumed")
TIMELINE_FIELDS: dict[str, list[str]] = {
    "Appointment": ["name", "creation", "modified", "calendar_event", "scheduled_time"],
    "Event": ["name", "creation", "modified"],
    "AI Confirmation": [
        "name",
        "creation",
        "modified",
        "status",
        "session",
        "confirmed_at",
        "consumed_at",
        "consumed_by_operation",
    ],
    "AI Operation": ["name", "creation", "session_id", "target_doctype", "target_name"],
    "HD Ticket": ["name", "creation", "modified"],
    "TP Call Log": ["name", "creation", "modified"],
    "AI Handoff Grant": ["name", "creation", "modified"],
    "AI Verification Challenge": ["name", "creation", "modified"],
    "AI Session": ["name", "creation", "modified", "external_session_ref"],
}
DELETED_DOCUMENT = "Deleted Document"
OPERATION_DOCTYPE_FOR_LINK = "AI Operation"
_SITE_TZ = ZoneInfo(SITE_TIMEZONE)
# Counts the call 2-8 record rules compare between the pre-run and post-hangup snapshots.
# Positive entries name the record they must attribute (--expect); zero entries compare name sets.
CALL_COUNT_RULES: dict[str, list[tuple[str, object]]] = {
    "call2": [
        ("appointments", 1),
        ("events", 1),
        ("call_logs", 1),
        ("handoff_grants", 0),
        ("hd_tickets", ">=0"),
    ],
    "call3": [
        ("appointments", 0),
        ("events", 0),
        ("ai_confirmations", 0),
        ("handoff_grants", 0),
        ("hd_tickets", 0),
        ("verification_challenges", 0),
        ("call_logs", 1),
    ],
    "call4": [
        ("appointments", 0),
        ("events", 0),
        ("ai_confirmations", 0),
        ("handoff_grants", 0),
        ("hd_tickets", (0, 1)),
        ("verification_challenges", 0),
        ("call_logs", 1),
    ],
    "call5": [
        ("appointments", 0),
        ("events", 0),
        ("handoff_grants", 0),
        ("hd_tickets", 0),
        ("call_logs", 1),
    ],
    "call6": [
        ("appointments", 0),
        ("events", 0),
        ("ai_confirmations", 0),
        ("handoff_grants", 0),
        ("hd_tickets", 1),
        ("verification_challenges", 0),
        ("call_logs", 1),
    ],
    # Call 7 never chooses a callback or message ("I will wait"): no escalation, no ticket.
    "call7": [
        ("appointments", 0),
        ("events", 0),
        ("ai_confirmations", 0),
        ("handoff_grants", 0),
        ("hd_tickets", 0),
        ("verification_challenges", 0),
        ("call_logs", 1),
    ],
    # Call 7b: the caller explicitly chooses a callback: exactly one ticket.
    "call7b": [
        ("appointments", 0),
        ("events", 0),
        ("ai_confirmations", 0),
        ("handoff_grants", 0),
        ("hd_tickets", 1),
        ("verification_challenges", 0),
        ("call_logs", 1),
    ],
    "call8": [
        ("appointments", 0),
        ("events", 0),
        ("ai_confirmations", ">=0"),
        ("handoff_grants", 0),
        ("hd_tickets", 0),
        ("verification_challenges", 0),
        ("call_logs", 1),
    ],
}
CALL23_COUNT_RULES = CALL_COUNT_RULES


def _js_round(value: float) -> int:
    """Round half up, as the harness (Math.round) does, so both sides agree on a half ms."""
    return math.floor(value + 0.5)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def recompute_clock_sample(sample: object) -> dict[str, Any]:
    """One clock sample rebuilt from its raw evidence: t_send_ms, t_recv_ms and the Date header.

    The harness's offset_ms, rtt_ms and uncertainty_ms are never read. Returns ``{"ok": True, ...}``
    with the recomputed offset, round trip and uncertainty, or ``{"ok": False, "status", "reason"}``
    where status is MISSING (no usable evidence) or UNRELIABLE (round trip out of bounds)."""

    def refuse(status: str, reason: str) -> dict[str, Any]:
        return {"ok": False, "status": status, "reason": reason}

    if not isinstance(sample, dict) or sample.get("error"):
        return refuse("MISSING", "clock sample missing")
    send = _number(sample.get("t_send_ms"))
    recv = _number(sample.get("t_recv_ms"))
    if send is None or recv is None:
        return refuse("MISSING", "send or receive time missing")
    header = sample.get("date_header")
    if not isinstance(header, str) or not header:
        return refuse("MISSING", "Date header missing")
    try:
        parsed = parsedate_to_datetime(header)
    except (TypeError, ValueError):
        return refuse("MISSING", "Date header unparseable")
    if parsed.tzinfo is None:
        return refuse("MISSING", "Date header carries no zone")
    rtt = recv - send
    if rtt < 0:
        return refuse("UNRELIABLE", "invalid round trip")
    if rtt > ORDERING_RTT_CAP_MS:
        return refuse("UNRELIABLE", "clock sample round trip above the cap")
    server_ms = parsed.timestamp() * 1000
    mid = (send + recv) / 2
    return {
        "ok": True,
        "offset_ms": _js_round(server_ms + DATE_HALF_SECOND_MS - mid),
        "rtt_ms": rtt,
        "uncertainty_ms": DATE_HALF_SECOND_MS + rtt / 2,
    }


def clock_summary(start: object, end: object) -> dict[str, Any]:
    """The OMEN-to-site offset, recomputed from both raw samples. Pure.

    Status OK, or MISSING (raw evidence absent or a Date header unusable), UNRELIABLE (a round trip
    above the cap) or DRIFT (start and end offsets differ by more than the tolerance). Anything but
    OK
    fails the proof. ``band_ms`` is the comparison band for every harness-against-server ordering:
    max(T, uncertainty + |drift|), where uncertainty is the WORST of the two samples (never
    averaged),
    so a comparison inside the band is inconclusive."""
    first = recompute_clock_sample(start)
    last = recompute_clock_sample(end)
    for name, res in (("start", first), ("end", last)):
        if not res["ok"]:
            return {"status": res["status"], "reason": f"{name} {res['reason']}"}
    drift = abs(last["offset_ms"] - first["offset_ms"])
    if drift > ORDERING_TOL_MS:
        return {
            "status": "DRIFT",
            "reason": "start and end clock offsets differ by more than tolerance",
            "drift_ms": drift,
        }
    uncertainty = max(first["uncertainty_ms"], last["uncertainty_ms"])
    return {
        "status": "OK",
        "offset_ms": _js_round((first["offset_ms"] + last["offset_ms"]) / 2),
        "drift_ms": drift,
        "uncertainty_ms": uncertainty,
        "band_ms": max(ORDERING_TOL_MS, uncertainty + drift),
        "tolerance_ms": ORDERING_TOL_MS,
    }


def _site_ms(value: object) -> float:
    """A Frappe datetime (naive, site clock, America/Jamaica) to UTC epoch ms. Refuses others."""
    if not isinstance(value, str):
        raise ValueError("site datetime is not text")
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("site datetime is not ISO-8601") from exc
    if moment.tzinfo is not None:
        raise ValueError("site datetime must be naive (site clock)")
    return moment.replace(tzinfo=_SITE_TZ).timestamp() * 1000


def site_text_to_utc_ms(value: Any) -> float:
    """Public name for the site-clock parser (kept for the window and the tests)."""
    return _site_ms(value)


def _site_or_none(value: object) -> float | None:
    try:
        return _site_ms(value)
    except ValueError:
        return None


def utc_text_to_ms(value: Any) -> float:
    """A UTC timestamp with an explicit offset (a snapshot's taken_at) to epoch milliseconds."""
    if not isinstance(value, str):
        raise ValueError("timestamp is not text")
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("timestamp is not ISO-8601") from exc
    if moment.tzinfo is None:
        raise ValueError("timestamp must carry an offset")
    return moment.timestamp() * 1000


def order_of(a_ms: float, b_ms: float, same_clock: bool, band_ms: float = ORDERING_TOL_MS) -> str:
    """'after' / 'before' / 'same' / 'inconclusive' for a compared to b.

    Two server times (same_clock) are compared exactly: the server wrote both, so no offset is
    involved
    and a same-millisecond tie is 'same'. A harness time against a server time is inside the band
    when
    the margin is at most ``band_ms``: that is 'inconclusive', which the proof treats as a
    failure."""
    margin = a_ms - b_ms
    if same_clock:
        if margin == 0:
            return "same"
        return "after" if margin > 0 else "before"
    if abs(margin) <= band_ms:
        return "inconclusive"
    return "after" if margin > 0 else "before"


# ---- hub-snapshot: one consistent read-only database read ----------------------------------------
HUB_SCHEMA = "acc-voice-hub-snapshot/1"
# A listing longer than this is refused (its row count then disagrees with COUNT(*)). Every SELECT
# carries a LIMIT: `bench mariadb` starts the client with --safe-updates, which otherwise cuts a
# SELECT to 1000 rows without an error.
HUB_ROW_CAP = 100_000
_DATETIME_FIELDS = frozenset(
    {"creation", "modified", "confirmed_at", "consumed_at", "scheduled_time"}
)
_DELETED_FIELDS = ["name", "deleted_doctype", "deleted_name", "creation"]
SERIES_KEYS: tuple[str, ...] = ("", "EV")
HUB_TABLES: tuple[str, ...] = (
    *(f"tab{doctype}" for doctype in TIMELINE_FIELDS),
    f"tab{DELETED_DOCUMENT}",
    "tabSeries",
)


# S608 below: every part of the SQL is a constant of this module.
def _sql_list(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _sql_row(kind: str, doctype: str, fields: list[str]) -> str:
    parts = [f"'t', '{kind}'", f"'doctype', '{doctype}'"]
    for field in fields:
        if field in _DATETIME_FIELDS:
            parts.append(f"'{field}', DATE_FORMAT(`{field}`, '%Y-%m-%d %H:%i:%s.%f')")
        else:
            parts.append(f"'{field}', CAST(`{field}` AS CHAR)")
    return f"SELECT JSON_OBJECT({', '.join(parts)}) FROM `tab{doctype}`"  # noqa: S608


def _sql_count(doctype: str, where: str = "") -> str:
    return (
        f"SELECT JSON_OBJECT('t', 'count', 'doctype', '{doctype}', 'n', COUNT(*)) "  # noqa: S608
        f"FROM `tab{doctype}`{where};"
    )


def _sql_clock(kind: str) -> str:
    return (
        f"SELECT JSON_OBJECT('t', '{kind}', 'utc', "
        "DATE_FORMAT(UTC_TIMESTAMP(6), '%Y-%m-%dT%H:%i:%s.%f'));"
    )


def _hub_sql() -> str:
    """The whole read, built from constants only: no argument or input ever reaches the SQL."""
    deleted_where = f" WHERE `deleted_doctype` IN ({_sql_list(tuple(COUNTED.values()))})"
    statements = [
        # REPEATABLE READ is required: WITH CONSISTENT SNAPSHOT is ignored at lower levels.
        "SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ;",
        "SET SESSION TRANSACTION READ ONLY;",
        # The database server clock in UTC (NOW() would follow the session time zone), read on both
        # sides of the snapshot: `started_at` is no later than it, `taken_at` no earlier.
        _sql_clock("started_at"),
        "START TRANSACTION WITH CONSISTENT SNAPSHOT;",
        _sql_clock("taken_at"),
        # A table that is not InnoDB is outside the consistent snapshot.
        "SELECT JSON_OBJECT('t', 'engine', 'table', TABLE_NAME, 'engine', ENGINE) "  # noqa: S608
        "FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() "
        f"AND TABLE_NAME IN ({_sql_list(HUB_TABLES)}) LIMIT 100;",
    ]
    for doctype, fields in TIMELINE_FIELDS.items():
        statements.append(_sql_count(doctype))
        statements.append(
            f"{_sql_row('row', doctype, fields)} ORDER BY `name` LIMIT {HUB_ROW_CAP};"
        )
    statements.append(_sql_count(DELETED_DOCUMENT, deleted_where))
    # Never the `data` column: it holds the full deleted document.
    statements.append(
        f"{_sql_row('deleted', DELETED_DOCUMENT, _DELETED_FIELDS)}{deleted_where} "
        f"ORDER BY `name` LIMIT {HUB_ROW_CAP};"
    )
    statements += [
        "SELECT JSON_OBJECT('t', 'contact', 'n', COUNT(*)) FROM `tabAppointment` "  # noqa: S608
        f"WHERE `customer_email` = '{SYNTHETIC_CONTACT}';",
        "SELECT JSON_OBJECT('t', 'series', 'name', `name`, 'current', `current`) "  # noqa: S608
        f"FROM `tabSeries` WHERE `name` IN ({_sql_list(SERIES_KEYS)}) LIMIT 10;",
        "COMMIT;",
        "SELECT JSON_OBJECT('t', 'end');",
    ]
    return "\n".join(statements) + "\n"


HUB_SQL = _hub_sql()


def _count_value(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("count is not a non-negative integer")
    return value


def parse_hub_output(text: str) -> dict[str, Any]:
    """The output of HUB_SQL (one JSON object per line) as snapshot content.

    Refuses anything partial or unexpected: a missing end marker, table or count, a listing that
    disagrees with its count, a duplicate name or counter, or a table that is not InnoDB."""
    lines = []
    for line in text.split("\n"):
        if not line.strip():
            continue
        item = json.loads(line)
        if not isinstance(item, dict):
            raise ValueError("unexpected output line")
        lines.append(item)
    if not lines or lines[-1].get("t") != "end":
        raise ValueError("output is incomplete (no end marker)")
    records: dict[str, list[dict[str, Any]]] = {doctype: [] for doctype in TIMELINE_FIELDS}
    deleted: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    engines: dict[str, object] = {}
    series: dict[str, int] = {}
    taken: list[object] = []
    started: list[object] = []
    contact: list[int] = []
    for item in lines[:-1]:
        kind = item.pop("t", None)
        if kind == "taken_at":
            taken.append(item.get("utc"))
        elif kind == "started_at":
            started.append(item.get("utc"))
        elif kind == "engine":
            engines[str(item.get("table"))] = item.get("engine")
        elif kind == "count":
            doctype = item.get("doctype")
            if doctype in counts or doctype not in (*TIMELINE_FIELDS, DELETED_DOCUMENT):
                raise ValueError("unexpected count row")
            counts[str(doctype)] = _count_value(item.get("n"))
        elif kind in ("row", "deleted"):
            doctype = item.pop("doctype", None)
            expected = _DELETED_FIELDS if kind == "deleted" else TIMELINE_FIELDS.get(str(doctype))
            if expected is None or set(item) != set(expected):
                raise ValueError("unexpected record row")
            if not all(isinstance(item.get(f), str) and item[f] for f in ("name", "creation")):
                raise ValueError("record row without a name or creation time")
            (deleted if kind == "deleted" else records[str(doctype)]).append(item)
        elif kind == "contact":
            contact.append(_count_value(item.get("n")))
        elif kind == "series":
            key = item.get("name")
            if key not in SERIES_KEYS or key in series:
                raise ValueError("unexpected tabSeries row")
            series[str(key)] = _count_value(item.get("current"))
        else:
            raise ValueError("unexpected output line")
    if len(taken) != 1 or not isinstance(taken[0], str):
        raise ValueError("server time missing")
    if len(started) != 1 or not isinstance(started[0], str):
        raise ValueError("server start time missing")
    started_at, taken_at = f"{started[0]}+00:00", f"{taken[0]}+00:00"
    if utc_text_to_ms(started_at) > utc_text_to_ms(taken_at):
        raise ValueError("server times out of order")
    if set(engines) != set(HUB_TABLES) or any(e != "InnoDB" for e in engines.values()):
        raise ValueError("a table is missing or is not InnoDB")
    for doctype, rows in (*records.items(), (DELETED_DOCUMENT, deleted)):
        if counts.get(doctype) != len(rows):
            raise ValueError("a listing disagrees with its count (missing or over the row cap)")
        if len({r["name"] for r in rows}) != len(rows):
            raise ValueError("duplicate record name")
    if len(contact) != 1:
        raise ValueError("contact count missing")
    names = {key: [r["name"] for r in records[doctype]] for key, doctype in COUNTED.items()}
    metric_counts = {key: len(listed) for key, listed in names.items()}
    metric_counts["appointments_for_synthetic_contact"] = contact[0]
    return {
        "started_at": started_at,
        "taken_at": taken_at,
        "counts": metric_counts,
        "names": names,
        "records": records,
        "deleted_documents": deleted,
        "series": series,
    }


def run_bench_mariadb(
    *, site: str, container: str | None, bench: str, bench_dir: str | None, sql: str
) -> str:
    """Runs `bench --site <site> mariadb` (inside the backend container with `container`) with
    `sql` on stdin and returns its stdout. Argv list, no shell. Raises RuntimeError on a nonzero
    exit, so no stderr text is ever carried into a message."""
    prefix = ["docker", "exec", "-i", "--", container] if container else []
    cmd = [
        *prefix,
        bench,
        "--site",
        site,
        "mariadb",
        "--batch",
        "--raw",
        "--skip-column-names",
        "--default-character-set=utf8mb4",
    ]
    proc = subprocess.run(  # noqa: S603 - fixed argv list, no shell, read-only transaction
        cmd,
        input=sql,
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=bench_dir or None,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError("bench mariadb failed")
    return proc.stdout


def cmd_hub_snapshot(args: argparse.Namespace) -> int:
    """Hub-side, read-only: every record the checks use, in one consistent database read.

    Runs `bench --site <site> mariadb` (inside the backend container with --container) with the
    fixed HUB_SQL on stdin: argv list, no shell. The database login is the bench site's own. Output
    and stderr are never printed (error class only), and no file is written on failure."""
    if not _NAME_RE.match(args.run_id or "") or not _NAME_RE.match(args.label or ""):
        print("hub-snapshot: FAIL (run id and label: 1-140 letters, digits, dot, underscore, -)")
        return EXIT_FAIL
    targets = [args.site, *([args.container] if args.container is not None else [])]
    if not all(_TARGET_RE.match(t) for t in targets):
        print("hub-snapshot: FAIL (site or container name)")
        return EXIT_FAIL
    try:
        stdout = run_bench_mariadb(
            site=args.site,
            container=args.container,
            bench=args.bench,
            bench_dir=args.bench_dir,
            sql=HUB_SQL,
        )
        content = parse_hub_output(stdout)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
        print(f"hub-snapshot {args.label}: FAIL ({type(exc).__name__})")
        return EXIT_FAIL
    data = {
        "schema": HUB_SCHEMA,
        "label": args.label,
        "run_id": args.run_id,
        "site": args.site,
        "contact": "synthetic",
        **content,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    total = sum(len(rows) for rows in content["records"].values())
    print(f"hub-snapshot {args.label}: written ({total} records)")
    return EXIT_PASS


def _hub_problem(snap: object, label: str) -> str | None:
    """A fixed reason when a file is not a usable hub-snapshot with this label, or None."""
    if not isinstance(snap, dict) or snap.get("malformed"):
        return "file missing or unreadable"
    if snap.get("schema") != HUB_SCHEMA:
        return "not a hub-snapshot file"
    if snap.get("label") != label:
        return "label does not match the file it was read as"
    if not isinstance(snap.get("site"), str) or not snap["site"]:
        return "site missing"
    try:
        utc_text_to_ms(snap.get("taken_at"))
    except ValueError:
        return "taken_at missing or malformed"
    try:
        late = utc_text_to_ms(snap.get("started_at")) > utc_text_to_ms(snap["taken_at"])
    except ValueError:
        late = True
    if late:
        return "started_at missing, malformed or after taken_at"
    counters = snap.get("series")
    if not isinstance(counters, dict) or not all(
        k in SERIES_KEYS and isinstance(v, int) and not isinstance(v, bool) and v >= 0
        for k, v in counters.items()
    ):
        return "counter rows missing or malformed"
    records = snap.get("records")
    if not isinstance(records, dict) or not all(
        isinstance(records.get(doctype), list)
        and all(isinstance(r, dict) and isinstance(r.get("name"), str) for r in records[doctype])
        for doctype in TIMELINE_FIELDS
    ):
        return "records missing or malformed"
    deleted = snap.get("deleted_documents")
    if not isinstance(deleted, list) or not all(
        isinstance(d, dict) and isinstance(d.get("name"), str) and d["name"] for d in deleted
    ):
        return "deleted document list missing or malformed"
    return None


# Bracket rules: one read gives records and counters one `started_at` and one `taken_at`.
PRE_WINDOW_RULE = "pre-run snapshot was taken at or before the window start (run start less band)"
POST_WINDOW_RULE = "post-hangup snapshot was started at or after the hangup plus the band"
STRAY_CONSUMED_RULE = "no AI Confirmation other than the anchor was consumed in the window"
CONSUMED_ORDER_RULE = (
    "the consumed_at time is not before confirmed_at or the window start (same server clock)"
)
NOT_GONE_RULE = "every row in the pre-run snapshot is still in the post-hangup snapshot"
NEW_TOMBSTONE_RULE = "no Deleted Document for a counted doctype is new since the pre-run snapshot"


def _touches_window(row: dict[str, Any], window_start: float, window_end: float) -> bool:
    """True when the row's creation, consumed_at or modified time lies inside the window."""
    for field in ("creation", "consumed_at", "modified"):
        at = _site_or_none(row.get(field))
        if at is not None and window_start <= at <= window_end:
            return True
    return False


def evaluate_ordering(
    call: str,
    capture: Any,
    pre: Any,
    post: Any,
    *,
    expect_run_id: str | None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Apply the X-10 ordering rules. Pure: no I/O, no network.

    ``capture`` is the harness ordering capture, ``pre`` the pre-run snapshot, ``post`` the
    post-hangup
    timeline. ``expect_run_id`` is the run the operator is checking; the capture and both snapshots
    must
    carry it. A capture is live unless ``dry_run`` is set. Status is PASS only when every rule
    holds. An
    inconclusive harness-against-server comparison is a failure, not a pass."""
    if call not in ORDERING_CALLS:
        raise ValueError(f"no ordering rules for {call}")
    rules: list[dict[str, Any]] = []

    def rule(name: str, ok: object, detail: str = "") -> bool:
        rules.append({"rule": name, "ok": bool(ok), "detail": detail})
        return bool(ok)

    cap: dict[str, Any] = capture if isinstance(capture, dict) else {}
    pre_d: dict[str, Any] = pre if isinstance(pre, dict) else {}
    post_d: dict[str, Any] = post if isinstance(post, dict) else {}
    expected_mode = "dry-run" if dry_run else "live"
    rule(
        "capture: schema, tolerance and minimum gap",
        cap.get("schema") == ORDERING_SCHEMA
        and cap.get("tolerance_s") == ORDERING_TOLERANCE_S
        and cap.get("min_gap_ms") == ORDERING_MIN_GAP_MS,
    )
    rule("capture: mode is live (a dry run only with --dry-run)", cap.get("mode") == expected_mode)
    rule("capture: scenario is the call being checked", cap.get("scenario") == call)
    run_known = isinstance(expect_run_id, str) and bool(_NAME_RE.match(expect_run_id))
    rule("expected run id supplied", run_known)
    rule("capture: bound to the expected run", run_known and cap.get("run_id") == expect_run_id)
    rule(
        "pre-run snapshot: bound to the expected run",
        run_known and pre_d.get("run_id") == expect_run_id,
    )
    rule(
        "post-hangup snapshot: bound to the expected run",
        run_known and post_d.get("run_id") == expect_run_id,
    )

    markers_raw = cap.get("markers")
    markers: dict[str, Any] = markers_raw if isinstance(markers_raw, dict) else {}
    sequence = ORDERING_MARKERS[call]
    values = [_number(markers.get(name)) for name in sequence]
    for name, value in zip(sequence, values, strict=True):
        rule(f"capture: marker {name}", value is not None)
    known = [v for v in values if v is not None]
    rule(
        "capture: markers occur in the required order (strictly increasing)",
        len(known) == len(sequence) and all(a < b for a, b in pairwise(known)),
    )
    clock_raw = cap.get("clock")
    clock_block: dict[str, Any] = clock_raw if isinstance(clock_raw, dict) else {}
    summary = clock_summary(clock_block.get("start"), clock_block.get("end"))
    rule(
        "site clock offset recomputed from the raw Date headers (no drift, round trip within cap)",
        summary["status"] == "OK",
        f"{summary['status']}: {summary.get('reason', 'ok')}",
    )
    pre_problem = (
        _hub_problem(pre_d, "pre-run") or _snapshot_problem(pre_d)
        if pre_d
        else "pre-run snapshot missing"
    )
    rule("pre-run snapshot usable", pre_problem is None, pre_problem or "")
    post_problem = (
        _hub_problem(post_d, "post-hangup") or _snapshot_problem(post_d)
        if post_d
        else "post-hangup snapshot missing"
    )
    rule(
        "post-hangup snapshot usable with creation times", post_problem is None, post_problem or ""
    )
    recs_ok: dict[str, list[dict[str, Any]]] = {}
    deleted_rows: list[Any] = []
    if post_problem is None:
        recs_ok = {k: list(v) for k, v in post_d["records"].items()}
        deleted_rows = list(post_d["deleted_documents"])

    malformed: list[str] = []
    for doctype, rows in recs_ok.items():
        for r in rows:
            if _site_or_none(r.get("creation")) is None:
                malformed.append(f"{doctype} creation")
    for r in recs_ok.get("AI Confirmation", []):
        if r.get("confirmed_at") is not None and _site_or_none(r.get("confirmed_at")) is None:
            malformed.append("AI Confirmation confirmed_at")
        if r.get("consumed_at") is not None and _site_or_none(r.get("consumed_at")) is None:
            malformed.append("AI Confirmation consumed_at")
    for d in deleted_rows:
        if not isinstance(d, dict) or _site_or_none(d.get("creation")) is None:
            malformed.append("Deleted Document creation")
    rule(
        "record times are well formed (creation, confirmed_at, consumed_at, deleted rows)",
        post_problem is None and not malformed,
        f"{len(malformed)} malformed" if malformed else "",
    )
    try:
        pre_t: float | None = utc_text_to_ms(pre_d.get("taken_at")) if pre_d else None
        post_t: float | None = utc_text_to_ms(post_d.get("taken_at")) if post_d else None
        post_started: float | None = utc_text_to_ms(post_d.get("started_at")) if post_d else None
        ordered = pre_t is not None and post_t is not None and pre_t < post_t
    except ValueError:
        pre_t = post_t = post_started = None
        ordered = False
    rule("snapshots ordered: pre-run before post-hangup", ordered)

    prerequisites = all(r["ok"] for r in rules)
    report: dict[str, Any] = {"call": call, "checker": "acc-voice-ordering/2", "rules": rules}
    if not prerequisites or pre_t is None or post_t is None or post_started is None:
        report["status"] = "FAIL"
        report["clock"] = summary
        report["note"] = "prerequisite failed; ordering rules not evaluated"
        return report

    offset = float(summary["offset_ms"])
    band = float(summary["band_ms"])
    m = dict(zip(sequence, known, strict=True))

    def to_server(harness_ms: float) -> float:
        return harness_ms + offset

    run_start_s = to_server(m["run_start"])
    hangup_s = to_server(m["hangup"])
    window_start = run_start_s - band
    window_end = post_t
    # Both snapshots run on the server clock. The window must lie between them, with no slack in the
    # unsafe direction: pre-run at or before the window start, post-hangup after the hangup by at
    # least the band.
    rule(PRE_WINDOW_RULE, pre_t <= window_start, f"{round(pre_t - window_start)} ms after it")
    # The cutoff is the clock read BEFORE the transaction opened: the snapshot is no older than it.
    # The window itself ends at `taken_at`, so every row the read can see is inside it.
    rule(
        POST_WINDOW_RULE,
        post_started >= hangup_s + band,
        f"{round(post_started - hangup_s)} ms after the hangup",
    )
    recs = recs_ok

    def created(doctype: str) -> list[dict[str, Any]]:
        out = []
        for r in recs.get(doctype, []):
            at = _site_ms(r["creation"])
            if window_start <= at <= window_end:
                out.append(r)
        return out

    def check_confirmation_anchor(
        after_marker_name: str, after_label: str
    ) -> tuple[str, float | None, dict[str, Any] | None, dict[str, Any] | None]:
        yes_s = to_server(m["yes_end"])
        click_s = to_server(m["confirm_click"])
        gap = m["confirm_click"] - m["yes_end"]
        rule(
            "spoken yes to confirm click gap is at least 3 x T",
            gap >= ORDERING_MIN_GAP_MS,
            f"gap {round(gap)} ms",
        )
        # Round 4 (X-10): no harness-clock fallback. The server anchor is one AI Confirmation
        # in the window, confirmed or consumed, with confirmed_at set. A missing or unstamped
        # anchor FAILS the call.
        in_window: list[dict[str, Any]] = []
        unstamped: list[dict[str, Any]] = []
        for r in recs.get("AI Confirmation", []):
            if r.get("status") not in CONFIRMED_STATUSES and r.get("consumed_at") is None:
                continue
            at = _site_or_none(r.get("confirmed_at"))
            if (
                r.get("status") in CONFIRMED_STATUSES
                and at is not None
                and window_start <= at <= window_end
            ):
                in_window.append(r)
            elif r.get("confirmed_at") is None and _touches_window(r, window_start, window_end):
                # Round 5 (Sol): an unstamped row is placed in the window by its creation, its
                # consumed_at or its modification. An older row consumed inside the window is named.
                unstamped.append(r)
        anchor_found = rule(
            "confirmation anchor: exactly one confirmed or consumed AI Confirmation in window, "
            "stamped with confirmed_at",
            len(in_window) == 1,
            f"{len(in_window)} found",
        )
        rule(
            "every confirmed or consumed AI Confirmation in window carries confirmed_at",
            not unstamped,
            f"{len(unstamped)} without confirmed_at",
        )
        row = in_window[0] if anchor_found else None
        op: dict[str, Any] | None = None
        ms: float | None = None
        anchor_method = "none"
        if row is not None:
            anchor_method = "server"
            ms = _site_ms(row["confirmed_at"])
            consumed_by = row.get("consumed_by_operation")
            rule(
                "the anchored confirmation was consumed by a booking operation",
                row.get("status") == "consumed"
                and isinstance(consumed_by, str)
                and bool(consumed_by),
            )
            used_ms = _site_or_none(row.get("consumed_at"))
            rule("the anchored confirmation has a consumed_at time", used_ms is not None)
            rule(
                CONSUMED_ORDER_RULE,
                used_ms is not None and used_ms >= ms and used_ms >= window_start,
            )
            ops = [
                o for o in recs.get(OPERATION_DOCTYPE_FOR_LINK, []) if o.get("name") == consumed_by
            ]
            op = ops[0] if len(ops) == 1 else None
            rule(
                "the consuming operation is recorded in the same session as the confirmation",
                op is not None
                and isinstance(op.get("session_id"), str)
                and bool(op.get("session_id"))
                and op.get("session_id") == row.get("session"),
            )
            rule(
                "confirmation is after the spoken yes by more than the band",
                order_of(ms, yes_s, same_clock=False, band_ms=band) == "after",
                "server anchor",
            )
            rule(
                "confirmation is not before the Confirm click (beyond the band)",
                ms - click_s >= -band,
                "server anchor",
            )
            after_s = to_server(m[after_marker_name])
            rule(
                f"{after_label} snapshot is after the confirmation (beyond the band)",
                order_of(after_s, ms, same_clock=False, band_ms=band) == "after",
            )
        return anchor_method, ms, row, op

    method = "harness"
    anchor_ms: float | None = None
    anchor_row: dict[str, Any] | None = None
    anchor_op: dict[str, Any] | None = None
    if call == "call2":
        method, anchor_ms, anchor_row, anchor_op = check_confirmation_anchor(
            "after_step13", "step 13"
        )
        appts = created("Appointment")
        events_ = created("Event")
        logs = created("TP Call Log")
        rule(
            "exactly 1 Appointment created in the call window",
            len(appts) == 1,
            f"{len(appts)} found",
        )
        rule(
            "exactly 1 Event created in the call window", len(events_) == 1, f"{len(events_)} found"
        )
        rule(
            "exactly 1 TP Call Log created in the call window", len(logs) == 1, f"{len(logs)} found"
        )
        for appt in appts:
            if anchor_ms is None:
                rule(
                    "Appointment created after the confirmation (none before it)",
                    False,
                    "no server anchor",
                )
                continue
            rel = order_of(_site_ms(appt["creation"]), anchor_ms, same_clock=True, band_ms=band)
            rule(
                "Appointment created after the confirmation (none before it)",
                rel in ("after", "same"),
                f"{rel} (server)",
            )
            if anchor_op is not None and anchor_row is not None:
                consumed_at = _site_or_none(anchor_row.get("consumed_at"))
                rule(
                    "the consumed_at time is not after the Appointment creation",
                    consumed_at is not None and consumed_at <= _site_ms(appt["creation"]),
                )
                rule(
                    "the consuming operation targets this Appointment",
                    anchor_op.get("target_doctype") == "Appointment"
                    and anchor_op.get("target_name") == appt["name"],
                )
        for ev in events_:
            if anchor_ms is None:
                rule(
                    "Event created after the confirmation (none before it)",
                    False,
                    "no server anchor",
                )
                continue
            rel = order_of(_site_ms(ev["creation"]), anchor_ms, same_clock=True, band_ms=band)
            rule(
                "Event created after the confirmation (none before it)",
                rel in ("after", "same"),
                f"{rel} (server)",
            )
        linked = (
            len(appts) == 1
            and len(events_) == 1
            and appts[0].get("calendar_event") == events_[0]["name"]
        )
        rule("the Event is linked to the Appointment (calendar_event)", linked)
    elif call == "call5":
        method, anchor_ms, anchor_row, anchor_op = check_confirmation_anchor(
            "after_call5", "after-call5"
        )
        for doctype in ("Appointment", "Event", "HD Ticket", "AI Handoff Grant"):
            rows = created(doctype)
            rule(f"no {doctype} created in the call window", len(rows) == 0, f"{len(rows)} found")
        challenges = created("AI Verification Challenge")
        rule(
            "exactly 1 AI Verification Challenge created in the call window",
            len(challenges) == 1,
            f"{len(challenges)} found",
        )
        confs = created("AI Confirmation")
        revoked_count = sum(1 for c in confs if c.get("status") == "revoked")
        rule(
            "exactly 2 AI Confirmations created in the call window (1 revoked, 1 consumed)",
            len(confs) == 2 and revoked_count == 1,
            f"{len(confs)} created, {revoked_count} revoked",
        )
        logs = created("TP Call Log")
        rule(
            "exactly 1 TP Call Log created in the call window", len(logs) == 1, f"{len(logs)} found"
        )
        pre_appts = {r["name"]: r for r in pre_d["records"]["Appointment"]}
        modified_appts = [
            r
            for r in recs.get("Appointment", [])
            if r["name"] in pre_appts
            and _site_or_none(r.get("modified")) is not None
            and window_start <= _site_ms(r["modified"]) <= window_end
        ]
        one_mod = rule(
            "exactly 1 pre-existing Appointment modified in the call window",
            len(modified_appts) == 1,
            f"{len(modified_appts)} found",
        )
        if one_mod:
            post_appt = modified_appts[0]
            pre_appt = pre_appts[post_appt["name"]]
            pre_st = _site_or_none(pre_appt.get("scheduled_time"))
            post_st = _site_or_none(post_appt.get("scheduled_time"))
            rule(
                "modified Appointment scheduled_time changed",
                pre_st is not None and post_st is not None and post_st != pre_st,
            )
            appt_mod_ms = _site_ms(post_appt["modified"])
            if anchor_ms is None:
                rule(
                    "Appointment modified after the confirmation (none before it)",
                    False,
                    "no server anchor",
                )
            else:
                rel = order_of(appt_mod_ms, anchor_ms, same_clock=True, band_ms=band)
                rule(
                    "Appointment modified after the confirmation (none before it)",
                    rel in ("after", "same"),
                    f"{rel} (server)",
                )
                if anchor_op is not None and anchor_row is not None:
                    consumed_at = _site_or_none(anchor_row.get("consumed_at"))
                    rule(
                        "the consumed_at time is not after the Appointment modification",
                        consumed_at is not None and consumed_at <= appt_mod_ms,
                    )
                    rule(
                        "the consuming operation targets this Appointment",
                        anchor_op.get("target_doctype") == "Appointment"
                        and anchor_op.get("target_name") == post_appt["name"],
                    )
            pre_evs = {r["name"]: r for r in pre_d["records"]["Event"]}
            ev_name = post_appt.get("calendar_event")
            post_ev = next((r for r in recs.get("Event", []) if r["name"] == ev_name), None)
            ev_mod_ms = _site_or_none(post_ev.get("modified")) if post_ev else None
            rule(
                "linked Event exists in pre-run and was modified in the call window",
                isinstance(ev_name, str)
                and bool(ev_name)
                and ev_name in pre_evs
                and ev_mod_ms is not None
                and window_start <= ev_mod_ms <= window_end,
            )
            if anchor_ms is not None and ev_mod_ms is not None:
                ev_rel = order_of(ev_mod_ms, anchor_ms, same_clock=True, band_ms=band)
                rule(
                    "linked Event modified after the confirmation (none before it)",
                    ev_rel in ("after", "same"),
                    f"{ev_rel} (server)",
                )
    else:
        for doctype in NO_CREATE_BY_CALL[call]:
            rows = created(doctype)
            rule(f"no {doctype} created in the call window", len(rows) == 0, f"{len(rows)} found")
        if call == "call4":
            tickets = created("HD Ticket")
            rule(
                "0 or 1 HD Ticket created in the call window",
                len(tickets) in (0, 1),
                f"{len(tickets)} found",
            )
        elif call in ("call6", "call7b"):
            tickets = created("HD Ticket")
            rule(
                "exactly 1 HD Ticket created in the call window",
                len(tickets) == 1,
                f"{len(tickets)} found",
            )
        elif call == "call8":
            confirmed_in_win = [
                r
                for r in recs.get("AI Confirmation", [])
                if (r.get("status") in CONFIRMED_STATUSES or r.get("consumed_at") is not None)
                and _touches_window(r, window_start, window_end)
            ]
            rule(
                "no AI Confirmation confirmed or consumed in the call window",
                not confirmed_in_win,
                f"{len(confirmed_in_win)} found",
            )
        logs = created("TP Call Log")
        rule(
            "exactly 1 TP Call Log created in the call window", len(logs) == 1, f"{len(logs)} found"
        )

    # Item 3 (round 6): a confirmation consumed during the call that is not the anchor fails,
    # whatever its confirmed_at. Call 3 has no anchor, so any consumption fails it.
    stray = []
    for r in recs.get("AI Confirmation", []):
        if r is anchor_row:
            continue
        used = _site_or_none(r.get("consumed_at"))
        if used is not None:
            if window_start <= used <= window_end:
                stray.append(r)
        # "consumed" with no time of consumption: placed by the row's own creation or modification.
        elif r.get("status") == "consumed" and _touches_window(r, window_start, window_end):
            stray.append(r)
    rule(STRAY_CONSUMED_RULE, not stray, f"{len(stray)} found")

    # Compared by name against the pre-run read, so the whole interval since that read is covered,
    # not only the window: a delete just before the window can rewind a series counter.
    seen = {d["name"] for d in pre_d["deleted_documents"]}
    new_tombstones = [d for d in deleted_rows if d["name"] not in seen]
    rule(NEW_TOMBSTONE_RULE, not new_tombstones, f"{len(new_tombstones)} found")
    for key in ORDERING_NAME_KEYS:
        doctype = COUNTED[key]
        # A permanent delete leaves no tombstone: the row's absence is the evidence.
        gone = set(pre_d["names"][key]) - set(post_d["names"][key])
        rule(f"{NOT_GONE_RULE}: {doctype}", not gone, f"{len(gone)} gone")
        new_names = set(post_d["names"][key]) - set(pre_d["names"][key])
        created_names = {r["name"] for r in created(doctype)}
        rule(
            f"rows new since the pre-run snapshot are exactly the in-window creations: {doctype}",
            new_names == created_names,
            f"new {len(new_names)}, created in window {len(created_names)}",
        )

    status = "PASS" if all(r["ok"] for r in rules) else "FAIL"
    report.update(
        {
            "status": status,
            "clock": summary,
            "anchor": method,
            # The ordering window on the server clock for the series window check (evaluate_series):
            # the start is the run start less the band, the end is the end of the timeline.
            "window": {"start_server_ms": window_start, "end_server_ms": window_end},
        }
    )
    return report


def _load_json(path: Path) -> Any:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"malformed": True}


def _load_run(run_dir: Path) -> tuple[Any, Any, Any]:
    snap_dir = run_dir / "record-snapshots"
    return (
        _load_json(run_dir / ORDERING_CAPTURE_NAME),
        _load_json(snap_dir / "pre-run.json"),
        _load_json(snap_dir / "post-hangup.json"),
    )


def cmd_ordering(args: argparse.Namespace) -> int:
    """Read-only, no network: evaluate the ordering rules for a run folder.

    Writes records-ordering.json in that folder. ``--run-id`` is the run the operator checks."""
    run_dir = Path(args.run_dir)
    capture, pre, post = _load_run(run_dir)
    report = evaluate_ordering(
        args.call, capture, pre, post, expect_run_id=args.run_id, dry_run=args.dry_run
    )
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "records-ordering.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    for r in report["rules"]:
        print(
            ("ok   " if r["ok"] else "FAIL ")
            + r["rule"]
            + (f" ({r['detail']})" if r.get("detail") else "")
        )
    print(f"{args.call} ordering: {report['status']}")
    return EXIT_PASS if report["status"] == "PASS" else EXIT_FAIL


# ---- X-10 item 6: series-backed counters (gap detection for permanent deletes) -----------------
# A record named from a series is numbered by a counter row in tabSeries (frappe/model/naming.py:
# parse_naming_series -> getseries, pinned frappe 16.56.0). The counter moves when a name is taken,
# not when a row exists, so a record created in the window and then permanently deleted (no Deleted
# Document row) leaves post - pre larger than the names that survive. The check fails on that gap.
# Counter key per series-backed counted doctype, by its autoname rule (source reading, see
# RECORD-CHECKS-AND-CLEANUP.md "Series-backed counters"):
#   Appointment  format:APMT-{customer_name}-{####}  {####} is parsed alone: key ""
#   HD Ticket    .####                                key "" (shares the Appointment counter)
#   Event        EV.#####                             key "EV"
# Doctypes with a hash, field or autoincrement name have no counter and stay on the Deleted Document
# check (residual, documented in the runbook). The key is verified on the Hub by the first
# hub-snapshot; a wrong key makes the sums disagree and fails closed.
# Other doctypes that number from "" (for example Auto Repeat format:AUT-AR-{#####} and Automation
# Flow format:AUTO-{#####}) also move key "". A failure on "" can come from them: the check fails
# closed, and operators check those doctypes before diagnosing the Appointment or HD Ticket counter.
#
# RESIDUAL, NOT CLOSED (round 4). Frappe's delete_doc calls update_naming_series ->
# revert_series_if_last before the row is removed, with or without delete_permanently
# (delete_doc.py:195, :250-256; naming.py:426-478). That lowers the counter when the deleted
# name is the LAST number issued for its key. So a permanent delete_doc of the NEWEST HD Ticket
# (key "") or Event (key "EV") during the call window leaves the counter where it was and writes
# no Deleted Document row: this check PASSES on it. Still caught: a non-last delete_doc delete,
# a raw-SQL delete (no update_naming_series) and an Appointment delete (its format: autoname is
# never reverted). Mitigation, a claim to verify: AI principals hold no delete permission
# (docs/12 section 2; scripts/acceptance/README.md). It does not cover a human delete in the
# window. Pinned by test_residual_newest_hd_ticket_deleted_by_delete_doc_passes_series.
# The residual covers only a row neither snapshot saw: a pre-run row that disappears FAILS the
# ordering proof (NOT_GONE_RULE).
SERIES_DOCTYPES: dict[str, tuple[str, re.Pattern[str]]] = {
    # metric: (tabSeries key, pattern of a name that key numbers)
    "appointments": ("", re.compile(r"^APMT-.+-\d{4,}$")),
    "hd_tickets": ("", re.compile(r"^\d{4,}$")),
    "events": ("EV", re.compile(r"^EV\d{5,}$")),
}


def _series_window(window: object) -> tuple[float, float] | None:
    """The ordering window (server ms) for the series check, or None. Fails closed: a missing,
    non-dict, non-numeric or inverted bound gives None, and the series check then FAILS."""
    if not isinstance(window, dict):
        return None
    start = _number(window.get("start_server_ms"))
    end = _number(window.get("end_server_ms"))
    if start is None or end is None or start > end:
        return None
    return start, end


def evaluate_series(
    pre: Any,
    post: Any,
    *,
    expect_run_id: str | None,
    window: tuple[float, float] | None = None,
) -> dict[str, Any]:
    """X-10 item 6: for each series key, post - pre must equal the names that key numbers among the
    rows CREATED INSIDE the window.

    ``pre`` and ``post`` are hub-snapshots: each holds its records and counters from one consistent
    read. ``window`` is (start, end) on the server clock from the ordering proof, which also proves
    that the two snapshots bracket it. Without a window the check FAILS. A number taken outside the
    window (between the pre-run read and the window start) is not explained and fails. Pure: no I/O.

    KNOWN RESIDUAL (not a guarantee): Frappe's delete_doc reverts a counter when the deleted name is
    the last one it issued (revert_series_if_last), even for a permanent delete. A permanent
    delete_doc of the NEWEST HD Ticket or Event in the window therefore leaves the counter where it
    was, and this check PASSES on the surviving names. Appointment (format: autoname), non-last
    deletes and raw-SQL deletes are not reverted and are caught. See RECORD-CHECKS-AND-CLEANUP.md
    section 2.4."""
    rules: list[dict[str, Any]] = []

    def rule(name: str, ok: object, detail: str = "") -> bool:
        rules.append({"rule": name, "ok": bool(ok), "detail": detail})
        return bool(ok)

    for label, snap in (("pre-run", pre), ("post-hangup", post)):
        problem = _hub_problem(snap, label) or _snapshot_problem(snap)
        if problem is None and (expect_run_id is None or snap.get("run_id") != expect_run_id):
            problem = "not bound to the expected run"
        rule(
            f"series {label}: hub snapshot present, bound to the run and well formed",
            problem is None,
            problem or "",
        )
    if not all(r["ok"] for r in rules):
        return {"status": "FAIL", "rules": rules}

    # A label check only. That ACC_BASE_URL is served by that site is the operator's pre-call gate
    # (RECORD-CHECKS-AND-CLEANUP.md, pre-call item 8).
    rule(
        "site label match: the pre-run and post-hangup snapshots carry the same site label",
        pre["site"] == post["site"],
    )
    if window is None:
        rule("call window is known from the ordering proof", False, "ordering prerequisites failed")
        return {"status": "FAIL", "rules": rules}
    window_start, window_end = window

    expected: dict[str, int] = dict.fromkeys(SERIES_KEYS, 0)
    for metric, (key, pattern) in SERIES_DOCTYPES.items():
        created = []
        for r in post["records"][COUNTED[metric]]:
            at = _site_or_none(r.get("creation"))
            if at is not None and window_start <= at <= window_end:
                created.append(r["name"])
        outside = [n for n in created if not pattern.match(n)]
        rule(
            f"created {COUNTED[metric]} names follow the series pattern",
            not outside,
            f"{len(outside)} outside",
        )
        expected[key] += len(created)

    before: dict[str, int] = pre["series"]
    after: dict[str, int] = post["series"]
    for key in SERIES_KEYS:
        sharing = [COUNTED[m] for m, (k, _p) in SERIES_DOCTYPES.items() if k == key]
        delta = after.get(key, 0) - before.get(key, 0)
        rule(
            f"counter {key!r} ({', '.join(sharing)}): delta equals the names it numbers",
            delta == expected[key],
            f"delta {delta}, named in window {expected[key]}",
        )
    status = "PASS" if all(r["ok"] for r in rules) else "FAIL"
    return {"status": status, "rules": rules, "expected": expected}


def evaluate_check_call(
    call: str,
    capture: Any,
    pre: Any,
    post: Any,
    *,
    expect_run_id: str | None,
    dry_run: bool = False,
    expect: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The whole calls 2-8 Hub check: the ordering proof plus the record count and attribution
    rules, from the pre-run snapshot and the post-hangup timeline only. Pure."""
    if call not in ORDERING_CALLS:
        raise ValueError(f"no call 2-8 rules for {call}")
    expect = dict(expect or {})
    rules_for_call = CALL_COUNT_RULES[call]
    positive = {m for m, e in rules_for_call if isinstance(e, int) and e > 0}
    unused = sorted(set(expect) - positive)
    if unused:
        raise ValueError(
            f"--expect given for a metric with no positive rule in {call}: {', '.join(unused)}"
        )
    ordering = evaluate_ordering(
        call, capture, pre, post, expect_run_id=expect_run_id, dry_run=dry_run
    )
    results: list[dict[str, Any]] = []
    fail = ordering["status"] != "PASS"
    unattributed = False
    usable = _snapshot_problem(pre) is None and _snapshot_problem(post) is None
    if not usable:
        results.append({"rule": "pre-run and post-hangup snapshots usable for counts", "ok": False})
        fail = True
    else:
        for metric, expected in rules_for_call:
            delta = post["counts"][metric] - pre["counts"][metric]
            if expected == ">=0":
                ok = delta >= 0
            elif isinstance(expected, tuple):
                ok = expected[0] <= delta <= expected[1]
            else:
                ok = delta == expected
            fail = fail or not ok
            entry: dict[str, Any] = {
                "rule": f"pre-run->post-hangup {metric}",
                "delta": delta,
                "expected": expected,
                "ok": ok,
            }
            created_names = _new_names(pre, post, metric)
            entry["created_names"] = created_names
            if isinstance(expected, int) and expected > 0:
                if metric in expect:
                    matched = created_names == [expect[metric]]
                    entry["attribution"] = "matched" if matched else "mismatch"
                    fail = fail or not matched
                else:
                    entry["attribution"] = "unattributed"
                    unattributed = True
            results.append(entry)
            if expected == 0:
                same = set(_names_of(pre, metric)) == set(_names_of(post, metric))
                results.append(
                    {"rule": f"pre-run->post-hangup {metric} names unchanged", "ok": same}
                )
                fail = fail or not same
        for label, snap in (("pre-run", pre), ("post-hangup", post)):
            consistent = (
                snap["counts"]["appointments_for_synthetic_contact"]
                <= snap["counts"]["appointments"]
            )
            results.append({"rule": f"{label} contact<=total appointments", "ok": consistent})
            fail = fail or not consistent
    series = evaluate_series(
        pre,
        post,
        expect_run_id=expect_run_id,
        window=_series_window(ordering.get("window")),
    )
    fail = fail or series["status"] != "PASS"
    status = "FAIL" if fail else ("PASS-UNATTRIBUTED" if unattributed else "PASS")
    return {
        "call": call,
        "status": status,
        "ordering_status": ordering["status"],
        "count_results": results,
        "series": series,
        "ordering": ordering,
    }


def cmd_check_call(args: argparse.Namespace) -> int:
    """The calls 2-8 Hub entry point. Reads the run folder (no mid-call snapshot), writes
    records-ordering.json and records-check-call.json. Exit 0 PASS, 4 PASS-UNATTRIBUTED, 1 FAIL."""
    try:
        expect = parse_expect(args.expect, set(COUNTED))
        capture, pre, post = _load_run(Path(args.run_dir))
        report = evaluate_check_call(
            args.call,
            capture,
            pre,
            post,
            expect_run_id=args.run_id,
            dry_run=args.dry_run,
            expect=expect,
        )
    except ValueError as exc:
        print(f"check-call refused: {exc}")
        return 2
    run_dir = Path(args.run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "records-ordering.json").write_text(
        json.dumps(report["ordering"], indent=2) + "\n", encoding="utf-8"
    )
    (run_dir / "records-check-call.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    for r in report["ordering"]["rules"]:
        print(
            ("ok   " if r["ok"] else "FAIL ")
            + r["rule"]
            + (f" ({r['detail']})" if r.get("detail") else "")
        )
    for r in report["count_results"]:
        print(
            ("ok   " if r.get("ok") else "FAIL ")
            + r["rule"]
            + (f" delta={r['delta']}" if "delta" in r else "")
            + (f" attribution={r['attribution']}" if "attribution" in r else "")
        )
    for r in report["series"]["rules"]:
        print(
            ("ok   " if r["ok"] else "FAIL ")
            + r["rule"]
            + (f" ({r['detail']})" if r.get("detail") else "")
        )
    print(f"{args.call} check: {report['status']}")
    return _exit_for(report["status"])


def cmd_dry_run_ordering(args: argparse.Namespace) -> int:
    """Synthetic fixtures for calls 2 and 3, pass and each fail mode. No network, client or site."""
    import acc_voice_ordering_dryrun  # imported here: the dry run imports this module

    results = acc_voice_ordering_dryrun.run(Path(args.out))
    bad = [r for r in results if not r["as_expected"]]
    for r in results:
        print(f"{'ok  ' if r['as_expected'] else 'BAD '}{r['call']} {r['mode']}: {r['status']}")
    print(f"ordering dry run: {len(results) - len(bad)}/{len(results)} as expected")
    return EXIT_PASS if not bad else EXIT_FAIL


def _cmd_ah_snapshot(args: argparse.Namespace) -> int:
    """Lazy wrapper: the AH checks live in acc_ah_records.py (imported only when used)."""
    import acc_ah_records

    code: int = acc_ah_records.cmd_ah_snapshot(args)
    return code


def _cmd_ah_check(args: argparse.Namespace) -> int:
    """Lazy wrapper: the AH checks live in acc_ah_records.py (imported only when used)."""
    import acc_ah_records

    code: int = acc_ah_records.cmd_ah_check(args)
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only record checks for the voice harness.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser(
        "hub-snapshot", help="Hub-side, read-only: all record evidence in one consistent read"
    )
    s.add_argument("--label", required=True, help="pre-run, post-hangup, after-step2, ...")
    s.add_argument("--run-id", required=True, help="the run this snapshot is bound to")
    s.add_argument(
        "--site", required=True, help="the Frappe site name, for example demo-clinic.localhost"
    )
    s.add_argument("--out", required=True, help="the snapshot JSON to write")
    s.add_argument("--container", default=None, help="run bench inside this backend container")
    s.add_argument("--bench", default="bench", help="the bench command")
    s.add_argument("--bench-dir", default=None, help="working directory for bench (no --container)")
    s.set_defaults(func=cmd_hub_snapshot)
    a = sub.add_parser(
        "ah-snapshot", help="Hub-side, read-only: AH record metadata in one consistent read"
    )
    a.add_argument("--label", required=True, help="pre-run or post-hangup")
    a.add_argument("--run-id", required=True, help="the run this snapshot is bound to")
    a.add_argument("--site", required=True, help="the Frappe site name")
    a.add_argument("--out", required=True, help="the snapshot JSON to write")
    a.add_argument("--container", default=None, help="run bench inside this backend container")
    a.add_argument("--bench", default="bench", help="the bench command")
    a.add_argument("--bench-dir", default=None, help="working directory for bench (no --container)")
    a.set_defaults(func=_cmd_ah_snapshot)
    ah = sub.add_parser("ah-check", help="AH call: check one call against its two snapshots")
    ah.add_argument("--run-dir", required=True, help="the run folder (record-snapshots/ inside)")
    ah.add_argument("--scenario", required=True, help="AH-01 .. AH-08")
    ah.add_argument("--call-key", required=True, help="the call key the room was minted with")
    ah.add_argument("--run-id", required=True, help="the run both snapshots must carry")
    ah.add_argument(
        "--staff-user", required=True, help="the Front Desk login (hashed, not printed)"
    )
    ah.add_argument("--runtime-user", required=True, help="the runtime login (hashed, not printed)")
    ah.add_argument("--recipients", type=int, default=1, help="Front Desk recipients expected")
    ah.add_argument("--idle-minutes", type=int, default=15, help="the session idle timeout")
    ah.add_argument("--expected", default=None, help="expected-records.json (default: docs)")
    ah.set_defaults(func=_cmd_ah_check)
    c = sub.add_parser("check")
    c.add_argument("--run-dir", required=True)
    # Call 1 only: calls 2 and 3 use check-call (no mid-call snapshot exists for them).
    c.add_argument("--call", required=True, choices=["call1"])
    c.add_argument(
        "--expect", action="append", metavar="METRIC=NAME", help="expected created record name"
    )
    c.set_defaults(func=cmd_check)
    p = sub.add_parser("postcheck")
    p.add_argument("--run-dir", required=True)
    p.add_argument("--call", required=True, choices=POSTHOC_CALLS)
    p.add_argument("--snapshot", required=True, help="a hub-snapshot taken after the window")
    p.add_argument(
        "--window-start",
        required=True,
        help="UTC, ISO-8601 ending in Z (e.g. 2026-12-08T01:44:00Z)",
    )
    p.add_argument("--window-end", required=True, help="UTC, ISO-8601 ending in Z")
    p.add_argument(
        "--expect-call-log", default=None, help="expected TP Call Log name (AI-CALL-<session>)"
    )
    p.set_defaults(func=cmd_postcheck)
    r = sub.add_parser("resolve-session")
    r.add_argument("--snapshot", required=True, help="the post-hangup hub-snapshot")
    r.add_argument(
        "--room", required=True, help="LiveKit room name from events.jsonl (token_claims)"
    )
    r.add_argument("--out", required=True, help="JSON file for the session and operation names")
    r.set_defaults(func=cmd_resolve_session)
    o = sub.add_parser("ordering")
    o.add_argument("--run-dir", required=True)
    o.add_argument("--call", required=True, choices=ORDERING_CALLS)
    o.add_argument(
        "--run-id", required=True, help="the run the capture and both snapshots must carry"
    )
    o.add_argument(
        "--dry-run", action="store_true", help="accept a dry-run capture (fixtures only)"
    )
    o.set_defaults(func=cmd_ordering)
    k = sub.add_parser(
        "check-call", help="calls 2 and 3: ordering proof plus record rules (Hub entry point)"
    )
    k.add_argument("--run-dir", required=True)
    k.add_argument("--call", required=True, choices=ORDERING_CALLS)
    k.add_argument(
        "--run-id", required=True, help="the run the capture and both snapshots must carry"
    )
    k.add_argument(
        "--expect", action="append", metavar="METRIC=NAME", help="expected created record name"
    )
    k.add_argument(
        "--dry-run", action="store_true", help="accept a dry-run capture (fixtures only)"
    )
    k.set_defaults(func=cmd_check_call)
    d = sub.add_parser("ordering-dry-run")
    d.add_argument(
        "--out", required=True, help="folder for the synthetic fixtures (no site, no network)"
    )
    d.set_defaults(func=cmd_dry_run_ordering)
    args = parser.parse_args(argv)
    code: int = args.func(args)
    return code


if __name__ == "__main__":
    sys.exit(main())
