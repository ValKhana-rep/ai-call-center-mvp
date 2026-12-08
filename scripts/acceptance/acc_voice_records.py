"""Deterministic record checks for the autonomous voice harness (Phase 1). READ-ONLY.

Subcommands:
  snapshot --label LABEL --out PATH
      Count and name the record types the three Phase 1 calls can create, with the read-back
      identity (ACC_READBACK_KEY / ACC_READBACK_SECRET). Writes a JSON snapshot. Never writes to the
      site. Refuses (exit 1, no file) unless the read-back key authenticates as the read-back user.
  check --run-dir DIR --call call1 [--expect METRIC=NAME ...]
      Compare the snapshots in DIR/record-snapshots/ with the rules below. Writes
      DIR/records-check.json. A missing snapshot is a FAIL, never a skip. Each positive rule (+1) is
      attributed by the record names created between the two snapshots: with an --expect for that
      metric the created name must match exactly; without one the rule is only PASS-UNATTRIBUTED.
  postcheck --run-dir DIR --call call1 --window-start UTC --window-end UTC [--expect-call-log NAME]
      Post-hoc check for a call that has NO pre-run snapshot (call 1 on the OMEN, where
      ACC_RECORD_SNAPSHOT_PROGRAM was not set). Asks the site what was CREATED or MODIFIED inside
      the call's window. Writes DIR/records-postcheck.json. Windows are UTC ISO-8601 ending in 'Z'
      (for example 2026-12-08T01:44:00Z); the tool converts them to the site clock
      (America/Jamaica), because Frappe stores `creation` and `modified` in the site timezone.

  check-call --run-dir DIR --call {call2,call3} --run-id ID [--expect METRIC=NAME ...]
      The Hub entry point for calls 2 and 3 (no mid-call snapshot). Combines the X-10 ordering proof
      (ordering-capture.json, pre-run.json, post-hangup.json, all bound to ID) with the count and
      attribution rules between the pre-run snapshot and the post-hangup timeline. Writes
      records-ordering.json and records-check-call.json. Exit codes as for check.

  timeline --run-id ID --out PATH
      READ-ONLY. Post-hangup snapshot with creation times, AI Confirmation links and Deleted
      Document rows, bound to the run. Written only when the listings agree with the counts.

  resolve-session --room ROOM --out PATH
      READ-ONLY. Maps the LiveKit room name (events.jsonl token_claims.room) to its AI Session
      (external_session_ref == room) and that session's AI Operations (session_id), with each
      operation's target doctype and name. Exactly one AI Session must match. Writes PATH on PASS.
      Read-back identity only; it adds no permissions.

Exit codes (check and postcheck): 0 = PASS (every rule holds and, where an expected identifier was
supplied, every created name matches it exactly); 4 = PASS-UNATTRIBUTED (every rule holds but no
expected identifier was supplied, so the pass does not identify which record the call created);
1 = FAIL; 2 = usage error. Only status PASS counts as an attributed pass.

Credentials and the site are read by acc_config.load_settings (names only are logged). Values are
never printed or written. The read-back identity must be ACC_READBACK_USER (default
acc.readback@example.test) and must not be ACC_RECEPTIONIST_USER (required).
Synthetic contacts only.

Rules are deliberately narrow: they assert counts and links the harness can prove from the site.
They do not assert the spoken answer, the ticket priority or the absence of a profile read (the
worker keeps no method trace; see the Phase 1 prep report, gap G-2).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from itertools import pairwise
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from acc_client import AcceptanceClient
from acc_config import Credential, load_settings, parse_env_file

# The site clock Frappe stores `creation` and `modified` in (America/Jamaica, no DST).
SITE_TIMEZONE = "America/Jamaica"
READBACK_USER_VAR = "ACC_READBACK_USER"
RECEPTIONIST_USER_VAR = "ACC_RECEPTIONIST_USER"
DEFAULT_READBACK_USER = "acc.readback@example.test"

EXIT_PASS = 0
EXIT_FAIL = 1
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


class IdentityMismatch(ValueError):
    """The read-back key does not authenticate as the designated read-back user."""


class CountClient(Protocol):
    """The client calls the checks use. ``AcceptanceClient`` satisfies it."""

    def get_count(
        self, doctype: str, filters: Mapping[str, Any] | list[Any], principal: Credential
    ) -> int: ...

    def list_names(
        self, doctype: str, filters: Mapping[str, Any] | list[Any], principal: Credential
    ) -> list[str]: ...

    def get_message(
        self, method: str, params: Mapping[str, Any], principal: Credential
    ) -> object: ...


def identity_names(environ: Mapping[str, str], env_file_text: str | None) -> tuple[str, str | None]:
    """The designated read-back user and the receptionist user (process environment wins)."""
    merged: dict[str, str] = parse_env_file(env_file_text) if env_file_text else {}
    for key in (READBACK_USER_VAR, RECEPTIONIST_USER_VAR):
        if environ.get(key):
            merged[key] = environ[key]
    return merged.get(READBACK_USER_VAR) or DEFAULT_READBACK_USER, merged.get(
        RECEPTIONIST_USER_VAR
    ) or None


def verify_readback_identity(
    client: CountClient, principal: Credential, readback_user: str, receptionist_user: str | None
) -> None:
    """Refuse unless the read-back key authenticates as the read-back user.

    Runs before any record query.

    Fails closed: an unknown receptionist identity, a non-string answer, the receptionist's own
    identity, or any other user all raise. Error text never names an identity."""
    if not receptionist_user:
        raise ValueError(
            f"{RECEPTIONIST_USER_VAR} is required so the read-back identity can be checked"
        )
    logged = client.get_message("frappe.auth.get_logged_user", {}, principal)
    if not isinstance(logged, str) or not logged:
        raise RuntimeError("identity check returned an unexpected answer")
    if logged == receptionist_user:
        raise IdentityMismatch("read-back key authenticates as the receptionist; refusing")
    if logged != readback_user:
        raise IdentityMismatch("read-back key is not the designated read-back user; refusing")


def _read_metric(client: CountClient, doctype: str, principal: Credential) -> tuple[Any, list[str]]:
    return client.get_count(doctype, {}, principal), client.list_names(doctype, {}, principal)


def snapshot_records(client: CountClient, principal: Credential) -> dict[str, Any]:
    """Counts and record names for the counted doctypes. Read-only.

    A name list that disagrees with its count is re-read ONCE (a row created or removed between
    the two calls can explain it). If it still disagrees the snapshot is refused."""
    counts: dict[str, Any] = {}
    names: dict[str, list[str]] = {}
    for key, doctype in COUNTED.items():
        count, listed = _read_metric(client, doctype, principal)
        if len(listed) != count:
            count, listed = _read_metric(client, doctype, principal)
            if len(listed) != count:
                raise RuntimeError("name list disagrees with its count after one re-read; refusing")
        counts[key] = count
        names[key] = listed
    counts["appointments_for_synthetic_contact"] = client.get_count(
        "Appointment", {"customer_email": SYNTHETIC_CONTACT}, principal
    )
    return {"counts": counts, "names": names}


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


def collect_posthoc_counts(
    client: CountClient, principal: Credential, window_start: str, window_end: str
) -> dict[str, Any]:
    """Count creations and edits inside the window (UTC input, site-clock filters). Read-only."""
    start = utc_to_site_clock(window_start)
    end = utc_to_site_clock(window_end)
    # Fixed-width site-clock strings compare chronologically. An empty or inverted window would
    # count nothing and could read as a PASS, so it fails closed before any site call.
    if start >= end:
        raise ValueError("window_start must be earlier than window_end")
    created_filters = [["creation", ">=", start], ["creation", "<", end]]
    created: dict[str, int] = {}
    for doctype in (*POSTHOC_NO_CREATE_CALL1, "TP Call Log"):
        created[doctype] = client.get_count(doctype, created_filters, principal)
    created_names = {"TP Call Log": client.list_names("TP Call Log", created_filters, principal)}
    edited: dict[str, int] = {}
    for doctype in POSTHOC_NO_EDIT_CALL1:
        # Modified inside the window but created before it: an edit to a pre-existing row.
        edited[doctype] = client.get_count(
            doctype,
            [
                ["modified", ">=", start],
                ["modified", "<", end],
                ["creation", "<", start],
            ],
            principal,
        )
    return {
        "window_site_clock": {"start": start, "end": end},
        "created_in_window": created,
        "created_names": created_names,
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
    return {"counts": data.get("counts"), "names": data.get("names")}


def cmd_snapshot(args: argparse.Namespace) -> int:
    env_text = read_env(args.env_file)
    settings = load_settings(os.environ, env_file_text=env_text, roles=("readback",))
    client = AcceptanceClient(settings.base_url)
    principal = settings.credential("readback")
    readback_user, receptionist_user = identity_names(os.environ, env_text)
    try:
        verify_readback_identity(client, principal, readback_user, receptionist_user)
        snap = snapshot_records(client, principal)
    except (RuntimeError, ValueError) as exc:
        # Fail closed: no snapshot file. Only the error class is reported.
        print(f"snapshot {args.label}: FAIL ({type(exc).__name__})")
        return EXIT_FAIL
    data = {
        "label": args.label,
        "site": settings.site,
        "counts": snap["counts"],
        "names": snap["names"],
        "contact": "synthetic",
        # Harness pre-run freshness check: the snapshot must be taken just before the call.
        "taken_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"snapshot {args.label}: written ({len(snap['counts'])} counts)")
    return EXIT_PASS


def read_env(path: str | None) -> str | None:
    if not path:
        return None
    return Path(path).read_text(encoding="utf-8")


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
    env_text = read_env(args.env_file)
    settings = load_settings(os.environ, env_file_text=env_text, roles=("readback",))
    client = AcceptanceClient(settings.base_url)
    principal = settings.credential("readback")
    readback_user, receptionist_user = identity_names(os.environ, env_text)
    expect = args.expect_call_log
    report: dict[str, Any]
    try:
        if expect is not None and not _NAME_RE.match(expect):
            raise ValueError("--expect-call-log must be a record name")
        verify_readback_identity(client, principal, readback_user, receptionist_user)
        counts = collect_posthoc_counts(client, principal, args.window_start, args.window_end)
    except (RuntimeError, ValueError) as exc:
        # Fail closed: no counts means no PASS. Only the error class is reported, never a message
        # that could echo a response body or an identity.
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
_OPERATION_FIELDS = ["name", "target_doctype", "target_name"]


def resolve_session(client: CountClient, principal: Credential, room: str) -> dict[str, Any]:
    """Map a LiveKit room name (logged in events.jsonl as token_claims.room) to its AI Session and
    that session's AI Operations. READ-ONLY.

    The worker binds AI Session.external_session_ref to the room name (agent.py, external_ref;
    names of 1-140 characters are used unchanged). AI Operation.session_id holds the session name.
    Exactly one session must match; otherwise the lookup is refused. Each operation's target
    (target_doctype, target_name) names the record it wrote, e.g. the Appointment of a booking.
    For an Appointment target, calendar_event is the Event linked to it (read-only), else None."""
    if not isinstance(room, str) or not _NAME_RE.match(room):
        raise ValueError("room must be a record-safe name of 1-140 characters")
    sessions = client.list_names(SESSION_DOCTYPE, [["external_session_ref", "=", room]], principal)
    if len(sessions) != 1:
        raise ValueError(f"expected exactly one AI Session for the room, found {len(sessions)}")
    session = sessions[0]
    rows = client.get_message(
        "frappe.client.get_list",
        {
            "doctype": OPERATION_DOCTYPE,
            "fields": _OPERATION_FIELDS,
            "filters": [["session_id", "=", session]],
            "limit_page_length": 1000,
            "order_by": "name asc",
        },
        principal,
    )
    if not isinstance(rows, list) or not all(
        isinstance(r, dict)
        and isinstance(r.get("name"), str)
        and isinstance(r.get("target_doctype"), (str, type(None)))
        and isinstance(r.get("target_name"), (str, type(None)))
        for r in rows
    ):
        raise RuntimeError("operation listing returned an unexpected shape")
    if len(rows) >= 1000:
        raise RuntimeError("operation listing reached the page limit; refusing a truncated list")
    # A booking's AI Operation targets the Appointment; the Event it made is that Appointment's
    # calendar_event (booking.py). Read it with the same read-back principal (read-only). If the
    # Appointment cannot be read, its calendar_event stays None and no Event is attributed.
    appointment_targets = {
        r.get("target_name")
        for r in rows
        if (r.get("target_doctype") or None) == APPOINTMENT_DOCTYPE
    }
    appointment_names = sorted(n for n in appointment_targets if isinstance(n, str) and n)
    calendar_events: dict[str, str | None] = {}
    if appointment_names:
        appointments = client.get_message(
            "frappe.client.get_list",
            {
                "doctype": APPOINTMENT_DOCTYPE,
                "fields": ["name", "calendar_event"],
                "filters": [["name", "in", appointment_names]],
                "limit_page_length": 1000,
            },
            principal,
        )
        if not isinstance(appointments, list) or not all(
            isinstance(a, dict)
            and isinstance(a.get("name"), str)
            and isinstance(a.get("calendar_event"), (str, type(None)))
            for a in appointments
        ):
            raise RuntimeError("appointment listing returned an unexpected shape")
        calendar_events = {a["name"]: a.get("calendar_event") or None for a in appointments}
    operations = []
    for r in rows:
        linked = None
        target_doctype = r.get("target_doctype") or None
        target_name = r.get("target_name") or None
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
    return {"room": room, "session": session, "operations": operations}


def cmd_resolve_session(args: argparse.Namespace) -> int:
    env_text = read_env(args.env_file)
    settings = load_settings(os.environ, env_file_text=env_text, roles=("readback",))
    client = AcceptanceClient(settings.base_url)
    principal = settings.credential("readback")
    readback_user, receptionist_user = identity_names(os.environ, env_text)
    try:
        verify_readback_identity(client, principal, readback_user, receptionist_user)
        found = resolve_session(client, principal, args.room)
    except (RuntimeError, ValueError) as exc:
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
#   ordering-capture.json      the harness capture, sealed in the run folder (timing.mjs); raw clock
# samples.
#   record-snapshots/pre-run.json       Hub snapshot taken before the call (snapshot --run-id).
#   record-snapshots/post-hangup.json   Hub timeline taken after hangup (timeline --run-id).
# Every rule is pure. The clock offset is recomputed here from the raw evidence (t_send_ms,
# t_recv_ms,
# date_header); the harness's own offset_ms is never read. Only `timeline` reads the site
# (read-only).

ORDERING_CAPTURE_NAME = "ordering-capture.json"
ORDERING_SCHEMA = "acc-voice-ordering-capture/2"
ORDERING_TOLERANCE_S = 3
ORDERING_TOL_MS = ORDERING_TOLERANCE_S * 1000
ORDERING_MIN_GAP_MS = 3 * ORDERING_TOL_MS
ORDERING_RTT_CAP_MS = 1000
# The Date header has whole seconds: the server time lies in [date, date + 1000 ms). Its centre is
# the estimate, so the granularity contributes 500 ms of uncertainty.
DATE_HALF_SECOND_MS = 500
ORDERING_CALLS = ("call2", "call3")
# Markers that must exist and occur in this order (harness time, strictly increasing).
ORDERING_MARKERS: dict[str, tuple[str, ...]] = {
    "call2": ("run_start", "yes_end", "confirm_click", "after_step13", "hangup", "run_end"),
    "call3": ("run_start", "after_step19", "hangup", "run_end"),
}
# Counted doctypes whose names must equal the rows created inside the call window (pre -> post).
ORDERING_NAME_KEYS: tuple[str, ...] = (
    "appointments",
    "events",
    "call_logs",
    "ai_confirmations",
    "handoff_grants",
)
# Call 3: none of these may be created in the call window.
CALL3_NO_CREATE: tuple[str, ...] = ("Appointment", "Event", "AI Confirmation", "AI Handoff Grant")
# An AI Confirmation counts as the anchor when the customer's assent was recorded (confirmed) or the
# booking consumed it (consumed). Only a consumed one can prove the booking ordering.
CONFIRMED_STATUSES: tuple[str, ...] = ("confirmed", "consumed")
TIMELINE_FIELDS: dict[str, list[str]] = {
    "Appointment": ["name", "creation", "modified", "calendar_event"],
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
}
DELETED_DOCUMENT = "Deleted Document"
OPERATION_DOCTYPE_FOR_LINK = "AI Operation"
_SITE_TZ = ZoneInfo(SITE_TIMEZONE)
# Counts the call 2 and call 3 record rules compare between the pre-run and post-hangup snapshots.
# Positive entries name the record they must attribute (--expect); zero entries compare name sets.
CALL23_COUNT_RULES: dict[str, list[tuple[str, object]]] = {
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
        ("call_logs", 1),
    ],
}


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


def timeline_records(client: CountClient, principal: Credential) -> dict[str, Any]:
    """Creation and modification times for the counted doctypes, the AI Confirmation and AI
    Operation
    links, and the Deleted Document rows for counted doctypes. Read-only. A listing at the page
    limit
    is refused, and so is a row without a creation time."""
    records: dict[str, list[dict[str, Any]]] = {}
    for doctype, fields in TIMELINE_FIELDS.items():
        rows = client.get_message(
            "frappe.client.get_list",
            {
                "doctype": doctype,
                "fields": fields,
                "filters": [],
                "limit_page_length": 1000,
                "order_by": "name asc",
            },
            principal,
        )
        if not isinstance(rows, list) or not all(
            isinstance(r, dict)
            and isinstance(r.get("name"), str)
            and isinstance(r.get("creation"), str)
            for r in rows
        ):
            raise RuntimeError("timeline listing returned an unexpected shape")
        if len(rows) >= 1000:
            raise RuntimeError("timeline listing reached the page limit; refusing a truncated list")
        records[doctype] = rows
    deleted = client.get_message(
        "frappe.client.get_list",
        {
            "doctype": DELETED_DOCUMENT,
            "fields": ["name", "deleted_doctype", "deleted_name", "creation"],
            "filters": [["deleted_doctype", "in", list(COUNTED.values())]],
            "limit_page_length": 1000,
            "order_by": "name asc",
        },
        principal,
    )
    if not isinstance(deleted, list) or not all(
        isinstance(r, dict) and isinstance(r.get("creation"), str) for r in deleted
    ):
        raise RuntimeError("deleted document listing returned an unexpected shape")
    if len(deleted) >= 1000:
        raise RuntimeError(
            "deleted document listing reached the page limit; refusing a truncated list"
        )
    return {"records": records, "deleted_documents": deleted}


def cmd_timeline(args: argparse.Namespace) -> int:
    """Hub-side, read-only: the post-hangup snapshot with creation times, bound to the run id.
    Refuses
    (no file) when the timeline's names disagree with the counted snapshot, so a row created
    mid-read
    cannot pass."""
    if not _NAME_RE.match(args.run_id or ""):
        print(
            "timeline: FAIL (run id: 1-140 characters of letters, digits, dot, underscore, hyphen)"
        )
        return EXIT_FAIL
    env_text = read_env(args.env_file)
    settings = load_settings(os.environ, env_file_text=env_text, roles=("readback",))
    client = AcceptanceClient(settings.base_url)
    principal = settings.credential("readback")
    readback_user, receptionist_user = identity_names(os.environ, env_text)
    try:
        verify_readback_identity(client, principal, readback_user, receptionist_user)
        snap = snapshot_records(client, principal)
        timeline = timeline_records(client, principal)
        for key, doctype in COUNTED.items():
            listed = sorted(r["name"] for r in timeline["records"].get(doctype, []))
            if listed != sorted(snap["names"][key]):
                raise RuntimeError("timeline listing disagrees with the snapshot; refusing")
    except (RuntimeError, ValueError) as exc:
        print(f"timeline {args.label}: FAIL ({type(exc).__name__})")
        return EXIT_FAIL
    data = {
        "label": args.label,
        "run_id": args.run_id,
        "site": settings.site,
        "counts": snap["counts"],
        "names": snap["names"],
        "records": timeline["records"],
        "deleted_documents": timeline["deleted_documents"],
        "contact": "synthetic",
        # Millisecond precision (round 5): the timeline end is the ordering window's end, and a
        # whole-second truncation would move that edge the unsafe way for the series window check.
        "taken_at": datetime.now(UTC).isoformat(timespec="milliseconds"),
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"timeline {args.label}: written")
    return EXIT_PASS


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
    pre_problem = _snapshot_problem(pre_d) if pre_d else "pre-run snapshot missing"
    rule("pre-run snapshot usable", pre_problem is None, pre_problem or "")
    post_problem: str | None = None
    if not post_d:
        post_problem = "post-hangup snapshot missing"
    else:
        post_problem = _snapshot_problem(post_d)
        if post_problem is None:
            recs = post_d.get("records")
            if not isinstance(recs, dict) or any(d not in recs for d in COUNTED.values()):
                post_problem = "timeline records missing for a counted doctype"
            elif not isinstance(post_d.get("deleted_documents"), list):
                post_problem = "deleted document list missing"
            elif "AI Operation" not in recs or "AI Confirmation" not in recs:
                post_problem = "timeline links missing (AI Confirmation, AI Operation)"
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
        ordered = pre_t is not None and post_t is not None and pre_t < post_t
    except ValueError:
        pre_t = post_t = None
        ordered = False
    rule("snapshots ordered: pre-run before post-hangup", ordered)

    prerequisites = all(r["ok"] for r in rules)
    report: dict[str, Any] = {"call": call, "checker": "acc-voice-ordering/2", "rules": rules}
    if not prerequisites or pre_t is None or post_t is None:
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
    # The Hub snapshots run on the server clock: pre-run must not be after the run started, and the
    # post-hangup timeline must not be before the hangup (each beyond the band is a failure).
    rule(
        "pre-run snapshot is not after the run started (beyond the band)",
        pre_t - run_start_s <= band,
        f"{round(pre_t - run_start_s)} ms",
    )
    rule(
        "post-hangup snapshot is not before the hangup (beyond the band)",
        hangup_s - post_t <= band,
        f"{round(hangup_s - post_t)} ms",
    )
    window_start = run_start_s - band
    window_end = post_t
    recs = recs_ok

    def created(doctype: str) -> list[dict[str, Any]]:
        out = []
        for r in recs.get(doctype, []):
            at = _site_ms(r["creation"])
            if window_start <= at <= window_end:
                out.append(r)
        return out

    method = "harness"
    anchor_ms: float | None = None
    anchor_row: dict[str, Any] | None = None
    anchor_op: dict[str, Any] | None = None
    if call == "call2":
        yes_s = to_server(m["yes_end"])
        click_s = to_server(m["confirm_click"])
        gap = m["confirm_click"] - m["yes_end"]
        rule(
            "spoken yes to confirm click gap is at least 3 x T",
            gap >= ORDERING_MIN_GAP_MS,
            f"gap {round(gap)} ms",
        )
        # Round 4 (X-10): call 2 has NO harness-clock fallback. The server anchor is exactly one
        # AI Confirmation in the window, confirmed or consumed, with confirmed_at set. A missing
        # or unstamped anchor FAILS the call. Without the server anchor a booking written in the
        # Confirm request lands inside the band of the click and cannot prove the order.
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
        anchor_row = in_window[0] if anchor_found else None
        anchor_op = None
        anchor_ms = None
        method = "none"
        if anchor_row is not None:
            method = "server"
            anchor_ms = _site_ms(anchor_row["confirmed_at"])
            consumed_by = anchor_row.get("consumed_by_operation")
            rule(
                "the anchored confirmation was consumed by a booking operation",
                anchor_row.get("status") == "consumed"
                and isinstance(consumed_by, str)
                and bool(consumed_by),
            )
            rule(
                "the anchored confirmation has a consumed_at time",
                _site_or_none(anchor_row.get("consumed_at")) is not None,
            )
            ops = [
                o for o in recs.get(OPERATION_DOCTYPE_FOR_LINK, []) if o.get("name") == consumed_by
            ]
            op = ops[0] if len(ops) == 1 else None
            rule(
                "the consuming operation is recorded in the same session as the confirmation",
                op is not None
                and isinstance(op.get("session_id"), str)
                and op.get("session_id") == anchor_row.get("session"),
            )
            anchor_op = op
            rule(
                "confirmation is after the spoken yes by more than the band",
                order_of(anchor_ms, yes_s, same_clock=False, band_ms=band) == "after",
                "server anchor",
            )
            rule(
                "confirmation is not before the Confirm click (beyond the band)",
                anchor_ms - click_s >= -band,
                "server anchor",
            )
            after13_s = to_server(m["after_step13"])
            rule(
                "step 13 snapshot is after the confirmation (beyond the band)",
                order_of(after13_s, anchor_ms, same_clock=False, band_ms=band) == "after",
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
    else:
        for doctype in CALL3_NO_CREATE:
            rows = created(doctype)
            rule(f"no {doctype} created in the call window", len(rows) == 0, f"{len(rows)} found")
        logs = created("TP Call Log")
        rule(
            "exactly 1 TP Call Log created in the call window", len(logs) == 1, f"{len(logs)} found"
        )

    deleted_in_window = [
        d for d in deleted_rows if window_start <= _site_ms(d["creation"]) <= window_end
    ]
    rule(
        "no Deleted Document for a counted doctype in the call window",
        len(deleted_in_window) == 0,
        f"{len(deleted_in_window)} found",
    )
    for key in ORDERING_NAME_KEYS:
        doctype = COUNTED[key]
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
# series-snapshot; a wrong key makes the sums disagree and fails closed.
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
SERIES_FILES: dict[str, str] = {
    "pre-run": "series-pre-run.json",
    "post-hangup": "series-post-hangup.json",
}
SERIES_KEYS: tuple[str, ...] = ("", "EV")
SERIES_SQL = "SELECT name, current FROM tabSeries WHERE name IN ('', 'EV');"
SERIES_PAIR_MAX_GAP_S = 300
SERIES_DOCTYPES: dict[str, tuple[str, re.Pattern[str]]] = {
    # metric: (tabSeries key, pattern of a name that key numbers)
    "appointments": ("", re.compile(r"^APMT-.+-\d{4,}$")),
    "hd_tickets": ("", re.compile(r"^\d{4,}$")),
    "events": ("EV", re.compile(r"^EV\d{5,}$")),
}


def parse_series_rows(text: str) -> dict[str, int]:
    """tabSeries rows from `mariadb --batch --skip-column-names` (name TAB current). Refuses any
    other shape, an unknown key, a duplicate or a non-integer value: no partial read is written."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) != 2 or parts[0] not in SERIES_KEYS or not parts[1].isdigit():
            raise ValueError("unexpected tabSeries row")
        if parts[0] in out:
            raise ValueError("duplicate tabSeries row")
        out[parts[0]] = int(parts[1])
    return out


def cmd_series_snapshot(args: argparse.Namespace) -> int:
    """Hub-side, read-only: the counters of the series-backed keys, bound to the run id.

    Runs `bench --site <site> mariadb` with the fixed SELECT on stdin. No user SQL, no write. The
    database login is the bench site's own; nothing from the read-back env file is used. Output and
    stderr are never printed (error class only)."""
    if not _NAME_RE.match(args.run_id or ""):
        print("series-snapshot: FAIL (run id: 1-140 letters, digits, dot, underscore, hyphen)")
        return EXIT_FAIL
    cmd = [args.bench, "--site", args.site, "mariadb", "--batch", "--skip-column-names"]
    started_at = datetime.now(UTC)
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv list, no shell, read-only SELECT
            cmd,
            input=SERIES_SQL + "\n",
            capture_output=True,
            text=True,
            cwd=args.bench_dir or None,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError("bench mariadb failed")
        rows = parse_series_rows(proc.stdout)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
        print(f"series-snapshot {args.label}: FAIL ({type(exc).__name__})")
        return EXIT_FAIL
    finished_at = datetime.now(UTC)
    # The counter query's own start and finish, in milliseconds (round 5). The window check compares
    # the pre-run FINISH with the window start and the post-hangup START with the window end.
    data = {
        "label": args.label,
        "run_id": args.run_id,
        "site": args.site,
        "keys": list(SERIES_KEYS),
        "series": rows,
        "query_started_at": started_at.isoformat(timespec="milliseconds"),
        "query_finished_at": finished_at.isoformat(timespec="milliseconds"),
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"series-snapshot {args.label}: written ({len(rows)} counter rows)")
    return EXIT_PASS


def _series_problem(series: Any, label: str, expect_run_id: str | None) -> str | None:
    if not isinstance(series, dict) or series.get("malformed"):
        return "file missing or unreadable"
    if series.get("label") != label:
        return "label does not match the file it was read as"
    if expect_run_id is None or series.get("run_id") != expect_run_id:
        return "not bound to the expected run"
    if not isinstance(series.get("site"), str) or not series["site"]:
        return "site missing"
    counters = series.get("series")
    if not isinstance(counters, dict) or not all(
        k in SERIES_KEYS and isinstance(v, int) and not isinstance(v, bool) and v >= 0
        for k, v in counters.items()
    ):
        return "counter rows malformed"
    try:
        started = utc_text_to_ms(series.get("query_started_at"))
        finished = utc_text_to_ms(series.get("query_finished_at"))
    except ValueError:
        return "query times missing or malformed"
    if started > finished:
        return "query finished before it started"
    return None


def _gap_ms(a: Any, b: Any) -> float | None:
    try:
        return abs(utc_text_to_ms(a) - utc_text_to_ms(b))
    except ValueError:
        return None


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


# Series window rules (round 5). Shared by the code and the tests: a change here is a change there.
SERIES_PRE_WINDOW_RULE = (
    "series pre-run query finished at or before the window start (series bracket, ms)"
)
SERIES_POST_WINDOW_RULE = (
    "series post-hangup query started at or after the window end (series bracket, ms)"
)


def evaluate_series(
    series_pre: Any,
    series_post: Any,
    pre: Any,
    post: Any,
    *,
    expect_run_id: str | None,
    window: tuple[float, float] | None = None,
) -> dict[str, Any]:
    """X-10 item 6: for each series key, post - pre must equal the in-window names that key numbers.

    Missing, unbound, malformed, unbracketed or other-site series files FAIL. ``window`` is
    (window start, window end) on the server clock, from the ordering proof: the window start is
    the run start less the band, and the window end is the end of the timeline (its taken_at). The
    pre-run counter query must FINISH at or before the window start, and the post-hangup counter
    query must START at or after the window end. Both edges are milliseconds with no tolerance
    added, so the only slack is the band already inside the window start. Without a window the
    window cannot be proved and the check FAILS. Pure: no I/O.

    KNOWN RESIDUAL (not a guarantee): Frappe's delete_doc reverts a counter when the deleted name is
    the last one it issued (revert_series_if_last), even for a permanent delete. A permanent
    delete_doc of the NEWEST HD Ticket or Event in the window therefore leaves the counter where it
    was, and this check PASSES on the surviving names. Appointment (format: autoname), non-last
    deletes and raw-SQL deletes are not reverted and are caught. See RECORD-CHECKS-AND-CLEANUP.md
    section 2.3 (item 6) and section 2.4."""
    rules: list[dict[str, Any]] = []

    def rule(name: str, ok: object, detail: str = "") -> bool:
        rules.append({"rule": name, "ok": bool(ok), "detail": detail})
        return bool(ok)

    problems = {
        "pre-run": _series_problem(series_pre, "pre-run", expect_run_id),
        "post-hangup": _series_problem(series_post, "post-hangup", expect_run_id),
    }
    for label, problem in problems.items():
        rule(
            f"series {label}: present, bound to the run and well formed",
            problem is None,
            problem or "",
        )
    snaps_ok = _snapshot_problem(pre) is None and _snapshot_problem(post) is None
    rule("pre-run and post-hangup snapshots usable for the series check", snaps_ok)
    if not all(r["ok"] for r in rules):
        return {"status": "FAIL", "rules": rules}

    # Site label match (round 5, renamed from "same read-back site"): both counter files carry one
    # site label, and it is the label the record readback used. This compares labels recorded in the
    # files. It does NOT check the HTTP endpoint: that ACC_BASE_URL is served by that site is the
    # operator's pre-call gate (RECORD-CHECKS-AND-CLEANUP.md, pre-call item 8, and README "Endpoint
    # trust"). A counter read from another site cannot be compared with these records.
    rule(
        "site label match: the two counter files carry the same site label",
        series_pre.get("site") == series_post.get("site"),
    )
    sites = [series_pre.get("site"), series_post.get("site"), pre.get("site"), post.get("site")]
    rule(
        "site label match: counter files and record snapshots carry the same site label",
        all(isinstance(s, str) and s for s in sites) and len(set(sites)) == 1,
        "a snapshot carries no site label" if any(s is None for s in sites) else "",
    )

    # Window (round 5): the counter queries must cover the whole ordering window with no slack in
    # the unsafe direction. The pre-run query must have FINISHED by the window start.
    # The post-hangup query must have STARTED at or after the window end (the end of the
    # timeline). Milliseconds: no whole-second truncation can move either edge.
    if window is None:
        rule(
            "call window is known from the ordering proof (series bracket)",
            False,
            "ordering prerequisites failed",
        )
    else:
        window_start, window_end = window
        pre_finish_ms = utc_text_to_ms(series_pre["query_finished_at"])
        post_start_ms = utc_text_to_ms(series_post["query_started_at"])
        rule(
            SERIES_PRE_WINDOW_RULE,
            pre_finish_ms <= window_start,
            f"finished {round(pre_finish_ms - window_start)} ms after the window start",
        )
        rule(
            SERIES_POST_WINDOW_RULE,
            post_start_ms >= window_end,
            f"started {round(window_end - post_start_ms)} ms before the window end",
        )

    pre_gap = _gap_ms(series_pre["query_finished_at"], pre["taken_at"])
    post_gap = _gap_ms(series_post["query_started_at"], post["taken_at"])
    limit = SERIES_PAIR_MAX_GAP_S * 1000
    rule(
        f"series pre-run within {SERIES_PAIR_MAX_GAP_S} s of the pre-run snapshot, "
        f"series post-hangup within {SERIES_PAIR_MAX_GAP_S} s of the timeline",
        pre_gap is not None and post_gap is not None and pre_gap <= limit and post_gap <= limit,
        f"{round(pre_gap or 0)} ms, {round(post_gap or 0)} ms",
    )
    rule(
        "series pre-run query finishes before the series post-hangup query starts",
        utc_text_to_ms(series_pre["query_finished_at"])
        < utc_text_to_ms(series_post["query_started_at"]),
    )

    expected: dict[str, int] = dict.fromkeys(SERIES_KEYS, 0)
    for metric, (key, pattern) in SERIES_DOCTYPES.items():
        created = _new_names(pre, post, metric)
        outside = [n for n in created if not pattern.match(n)]
        rule(
            f"created {COUNTED[metric]} names follow the series pattern",
            not outside,
            f"{len(outside)} outside",
        )
        expected[key] += len(created)

    before: dict[str, int] = series_pre["series"]
    after: dict[str, int] = series_post["series"]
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
    series_pre: Any = None,
    series_post: Any = None,
) -> dict[str, Any]:
    """The whole call 2 / call 3 Hub check: the ordering proof plus the record count and attribution
    rules, from the pre-run snapshot and the post-hangup timeline only. Pure."""
    if call not in ORDERING_CALLS:
        raise ValueError(f"no call 2-3 rules for {call}")
    expect = dict(expect or {})
    rules_for_call = CALL23_COUNT_RULES[call]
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
            ok = (delta >= 0) if expected == ">=0" else (delta == expected)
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
        series_pre,
        series_post,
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
    """The call 2-3 Hub entry point. Reads the run folder (no mid-call snapshot), writes
    records-ordering.json and records-check-call.json. Exit 0 PASS, 4 PASS-UNATTRIBUTED, 1 FAIL."""
    try:
        expect = parse_expect(args.expect, set(COUNTED))
        capture, pre, post = _load_run(Path(args.run_dir))
        snap_dir = Path(args.run_dir) / "record-snapshots"
        report = evaluate_check_call(
            args.call,
            capture,
            pre,
            post,
            expect_run_id=args.run_id,
            dry_run=args.dry_run,
            expect=expect,
            series_pre=_load_json(snap_dir / SERIES_FILES["pre-run"]),
            series_post=_load_json(snap_dir / SERIES_FILES["post-hangup"]),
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only record checks for the voice harness.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot")
    s.add_argument("--label", required=True)
    s.add_argument("--out", required=True)
    s.add_argument("--run-id", default=None, help="the run this pre-run snapshot is bound to")
    s.add_argument("--env-file", default=None, help="read-only env file (ACC_* names only)")
    s.set_defaults(func=cmd_snapshot)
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
    p.add_argument(
        "--window-start",
        required=True,
        help="UTC, ISO-8601 ending in Z (e.g. 2026-12-08T01:44:00Z)",
    )
    p.add_argument("--window-end", required=True, help="UTC, ISO-8601 ending in Z")
    p.add_argument(
        "--expect-call-log", default=None, help="expected TP Call Log name (AI-CALL-<session>)"
    )
    p.add_argument("--env-file", default=None, help="read-only env file (ACC_* names only)")
    p.set_defaults(func=cmd_postcheck)
    r = sub.add_parser("resolve-session")
    r.add_argument(
        "--room", required=True, help="LiveKit room name from events.jsonl (token_claims)"
    )
    r.add_argument("--out", required=True, help="JSON file for the session and operation names")
    r.add_argument("--env-file", default=None, help="read-only env file (ACC_* names only)")
    r.set_defaults(func=cmd_resolve_session)
    t = sub.add_parser("timeline")
    t.add_argument("--label", default="post-hangup")
    t.add_argument("--run-id", required=True, help="the run this post-hangup timeline is bound to")
    t.add_argument("--out", required=True)
    t.add_argument("--env-file", default=None, help="read-only env file (ACC_* names only)")
    t.set_defaults(func=cmd_timeline)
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
    sn = sub.add_parser(
        "series-snapshot",
        help="Hub-side, read-only: tabSeries counters for calls 2-3 (X-10 item 6)",
    )
    sn.add_argument("--label", required=True, choices=sorted(SERIES_FILES))
    sn.add_argument("--run-id", required=True, help="the run this counter snapshot is bound to")
    sn.add_argument("--site", required=True, help="the Frappe site name, for example acc-demo")
    sn.add_argument("--out", required=True, help="the record-snapshots file (see SERIES_FILES)")
    sn.add_argument("--bench", default="bench", help="the bench command")
    sn.add_argument(
        "--bench-dir", default=None, help="the bench folder, the working directory for bench"
    )
    sn.set_defaults(func=cmd_series_snapshot)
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
