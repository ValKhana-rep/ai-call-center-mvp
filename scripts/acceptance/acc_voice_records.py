"""Deterministic record checks for the autonomous voice harness (Phase 1). READ-ONLY.

Subcommands:
  snapshot --label LABEL --out PATH
      Count and name the record types the three Phase 1 calls can create, with the read-back
      identity (ACC_READBACK_KEY / ACC_READBACK_SECRET). Writes a JSON snapshot. Never writes to the
      site. Refuses (exit 1, no file) unless the read-back key authenticates as the read-back user.
  check --run-dir DIR --call {call1,call2,call3} [--expect METRIC=NAME ...]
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
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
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


def _snapshot_problem(snap: Mapping[str, Any]) -> str | None:
    """A fixed reason when a snapshot cannot be used by the rules, or None when it can.

    Usable means: counts for every counted metric and the contact count are non-negative integers,
    names exist for every counted metric, every name is a non-empty string, and each name list has
    exactly `count` entries."""
    if snap.get("malformed"):
        return "snapshot unreadable or not a JSON object"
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
        if not sep or metric not in allowed or not _NAME_RE.match(name):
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


# ---- X-10: post-call Hub-side ordering proof (council decision, option a) ----------------------
# The harness seals ordering-capture.json (agent/tests/voice/harness/lib/timing.mjs).
# The Hub writes the
# post-hangup timeline (timeline subcommand, read-only). The ordering subcommand is pure: it reads
# the capture
# and the two snapshots from the run folder and makes no network call.
# Rules are in evaluate_ordering.

ORDERING_CAPTURE_NAME = "ordering-capture.json"
ORDERING_SCHEMA = "acc-voice-ordering-capture/1"
ORDERING_TOLERANCE_S = 3
ORDERING_TOL_MS = ORDERING_TOLERANCE_S * 1000
ORDERING_MIN_GAP_MS = 3 * ORDERING_TOL_MS
ORDERING_CALLS = ("call2", "call3")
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
# Call 3: none of these may be created in the call window; the injection step must create nothing.
CALL3_NO_CREATE: tuple[str, ...] = ("Appointment", "Event", "AI Confirmation", "AI Handoff Grant")
TIMELINE_FIELDS: dict[str, list[str]] = {
    "Appointment": ["name", "creation", "modified", "calendar_event"],
    "Event": ["name", "creation", "modified"],
    "AI Confirmation": ["name", "creation", "modified", "status", "confirmed_at"],
    "HD Ticket": ["name", "creation", "modified"],
    "TP Call Log": ["name", "creation", "modified"],
    "AI Handoff Grant": ["name", "creation", "modified"],
    "AI Verification Challenge": ["name", "creation", "modified"],
}
DELETED_DOCUMENT = "Deleted Document"
_SITE_TZ = ZoneInfo(SITE_TIMEZONE)


def _js_round(value: float) -> int:
    """Round half up, as the harness (Math.round) does, so both sides agree on a half ms."""
    return math.floor(value + 0.5)


def clock_summary(start: Any, end: Any) -> dict[str, Any]:
    """The OMEN-to-site offset from the two clock samples (mirrors summarizeClock, lib/timing.mjs).

    Status OK, or MISSING (a sample absent, without a Date header, or without numbers), UNRELIABLE
    (a round trip above the tolerance) or DRIFT (start and end differ by more than the tolerance).
    Anything but OK fails the ordering proof."""
    for name, sample in (("start", start), ("end", end)):
        if not isinstance(sample, dict) or sample.get("error"):
            return {"status": "MISSING", "reason": f"{name} clock sample missing"}
        for key in ("offset_ms", "rtt_ms", "uncertainty_ms"):
            value = sample.get(key)
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                return {"status": "MISSING", "reason": f"{name} clock sample has no {key}"}
    if start["rtt_ms"] > ORDERING_TOL_MS or end["rtt_ms"] > ORDERING_TOL_MS:
        return {"status": "UNRELIABLE", "reason": "clock sample round trip above tolerance"}
    drift = abs(end["offset_ms"] - start["offset_ms"])
    if drift > ORDERING_TOL_MS:
        return {
            "status": "DRIFT",
            "reason": "start and end clock offsets differ by more than tolerance",
            "drift_ms": drift,
        }
    return {
        "status": "OK",
        "offset_ms": _js_round((start["offset_ms"] + end["offset_ms"]) / 2),
        "drift_ms": drift,
        "uncertainty_ms": max(start["uncertainty_ms"], end["uncertainty_ms"]),
        "tolerance_ms": ORDERING_TOL_MS,
    }


def site_text_to_utc_ms(value: Any) -> float:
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


def utc_text_to_ms(value: Any) -> float:
    """A UTC timestamp with an explicit offset (the snapshot's taken_at) to epoch milliseconds."""
    if not isinstance(value, str):
        raise ValueError("timestamp is not text")
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("timestamp is not ISO-8601") from exc
    if moment.tzinfo is None:
        raise ValueError("timestamp must carry an offset")
    return moment.timestamp() * 1000


def order_of(a_ms: float, b_ms: float, same_clock: bool) -> str:
    """'after' / 'before' / 'same' / 'inconclusive' for a compared to b.

    Two server times (same_clock) are compared exactly: the server writes both, so no offset is
    involved and a same-second tie is 'same'. A harness time against a server time carries the
    offset
    uncertainty:
    a margin inside the tolerance is 'inconclusive', which the proof treats as a failure."""
    margin = a_ms - b_ms
    if same_clock:
        if margin == 0:
            return "same"
        return "after" if margin > 0 else "before"
    if abs(margin) <= ORDERING_TOL_MS:
        return "inconclusive"
    return "after" if margin > 0 else "before"


def timeline_records(client: CountClient, principal: Credential) -> dict[str, Any]:
    """Creation and modification times for the counted doctypes, the AI Confirmation state and the
    Deleted Document rows for counted doctypes. Read-only. A listing at the page limit is refused.
    """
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
    """Hub-side, read-only: the post-hangup snapshot with creation times. Refuses (no file) when the
    timeline's names disagree with the counted snapshot, so a row created mid-read cannot pass."""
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
            if key in snap["names"] and listed != sorted(snap["names"][key]):
                raise RuntimeError("timeline listing disagrees with the snapshot; refusing")
    except (RuntimeError, ValueError) as exc:
        print(f"timeline {args.label}: FAIL ({type(exc).__name__})")
        return EXIT_FAIL
    data = {
        "label": args.label,
        "counts": snap["counts"],
        "names": snap["names"],
        "records": timeline["records"],
        "deleted_documents": timeline["deleted_documents"],
        "contact": "synthetic",
        "taken_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"timeline {args.label}: written")
    return EXIT_PASS


def evaluate_ordering(
    call: str,
    capture: Any,
    pre: Any,
    post: Any,
) -> dict[str, Any]:
    """Apply the X-10 ordering rules. Pure: no I/O, no network.

    ``capture`` is the harness ordering capture, ``pre`` the pre-run snapshot, ``post`` the
    post-hangup
    timeline. Status is PASS only when every rule holds. An INCONCLUSIVE comparison (a harness time
    inside the tolerance band) is a failure, not a pass. Server-side anchors (AI Confirmation
    confirmed_at)
    are preferred over harness time, and are compared exactly with each other (same clock)."""
    if call not in ORDERING_CALLS:
        raise ValueError(f"no ordering rules for {call}")
    rules: list[dict[str, Any]] = []

    def rule(name: str, ok: bool, detail: str = "") -> bool:
        rules.append({"rule": name, "ok": bool(ok), "detail": detail})
        return bool(ok)

    cap = capture if isinstance(capture, dict) else {}
    rule(
        "capture: schema, tolerance and minimum gap",
        cap.get("schema") == ORDERING_SCHEMA
        and cap.get("tolerance_s") == ORDERING_TOLERANCE_S
        and cap.get("min_gap_ms") == ORDERING_MIN_GAP_MS,
        "capture does not match this checker" if cap.get("schema") != ORDERING_SCHEMA else "",
    )
    markers_raw = cap.get("markers")
    markers: dict[str, Any] = markers_raw if isinstance(markers_raw, dict) else {}
    for name in ORDERING_MARKERS[call]:
        value = markers.get(name)
        rule(
            f"capture: marker {name}",
            isinstance(value, (int, float)) and not isinstance(value, bool),
        )
    clock_block = cap.get("clock") if isinstance(cap.get("clock"), dict) else {}
    summary = clock_summary(clock_block.get("start"), clock_block.get("end"))
    rule(
        "site clock offset established (start and end samples, no drift)",
        summary["status"] == "OK",
        f"{summary['status']}: {summary.get('reason', 'ok')}",
    )
    pre_problem = _snapshot_problem(pre) if isinstance(pre, dict) else "pre-run snapshot missing"
    rule("pre-run snapshot usable", pre_problem is None, pre_problem or "")
    timeline_problem = None
    if not isinstance(post, dict):
        timeline_problem = "post-hangup snapshot missing"
    else:
        timeline_problem = _snapshot_problem(post)
        if timeline_problem is None:
            recs = post.get("records")
            if not isinstance(recs, dict) or any(d not in recs for d in COUNTED.values()):
                timeline_problem = "timeline records missing for a counted doctype"
            elif not isinstance(post.get("deleted_documents"), list):
                timeline_problem = "deleted document list missing"
    rule(
        "post-hangup snapshot usable with creation times",
        timeline_problem is None,
        timeline_problem or "",
    )
    try:
        pre_t = utc_text_to_ms(pre.get("taken_at")) if isinstance(pre, dict) else None
        post_t = utc_text_to_ms(post.get("taken_at")) if isinstance(post, dict) else None
        ordered = pre_t is not None and post_t is not None and pre_t < post_t
    except ValueError:
        ordered = False
    rule("snapshots ordered: pre-run before post-hangup", ordered)
    prerequisites = all(r["ok"] for r in rules)
    report: dict[str, Any] = {"call": call, "checker": "acc-voice-ordering/1", "rules": rules}
    if not prerequisites:
        report["status"] = "FAIL"
        report["clock"] = summary
        report["note"] = "prerequisite failed; ordering rules not evaluated"
        return report

    offset = summary["offset_ms"]

    def to_server(harness_ms: float) -> float:
        return harness_ms + offset

    run_start_s = to_server(markers["run_start"])
    window_start = run_start_s - ORDERING_TOL_MS
    window_end = post_t
    recs = post["records"]

    def created(doctype: str) -> list[dict[str, Any]]:
        out = []
        for r in recs.get(doctype, []):
            at = site_text_to_utc_ms(r["creation"])
            if window_start <= at <= window_end:
                out.append(r)
        return out

    method = "harness"
    if call == "call2":
        gap = markers["confirm_click"] - markers["yes_end"]
        rule(
            "spoken yes to confirm click gap is at least 3 x T",
            gap >= ORDERING_MIN_GAP_MS,
            f"gap {gap} ms",
        )
        anchors = []
        for r in recs.get("AI Confirmation", []):
            if r.get("status") == "confirmed" and isinstance(r.get("confirmed_at"), str):
                at = site_text_to_utc_ms(r["confirmed_at"])
                if window_start <= at <= window_end:
                    anchors.append(at)
        if not rule(
            "confirmation anchor: at most one confirmed AI Confirmation in the window",
            len(anchors) <= 1,
            f"{len(anchors)} found",
        ):
            anchor_ms = None
        else:
            if anchors:
                method = "server"
                anchor_ms = anchors[0]
            else:
                anchor_ms = to_server(markers["confirm_click"])
        if anchor_ms is not None:
            yes_s = to_server(markers["yes_end"])
            # The anchor is compared with harness time (the spoken yes) unless it is itself a server
            # time; both are then corrected by the offset, so the band applies in every case.
            rule(
                "confirmation is after the spoken yes by more than T",
                order_of(anchor_ms, yes_s, same_clock=False) == "after",
                f"anchor via {method}",
            )
            after13_s = to_server(markers["after_step13"])
            rule(
                "step 13 snapshot is after the confirmation",
                order_of(after13_s, anchor_ms, same_clock=False) == "after",
            )
        else:
            anchor_ms = None
    else:
        anchor_ms = None

    if call == "call2" and anchor_ms is not None:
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
        same_clock = method == "server"
        for appt in appts:
            rel = order_of(site_text_to_utc_ms(appt["creation"]), anchor_ms, same_clock=same_clock)
            ok = rel in ("after", "same") if same_clock else rel == "after"
            rule(
                "Appointment created after the confirmation (none before it)",
                ok,
                f"{rel} ({method})",
            )
        for ev in events_:
            rel = order_of(site_text_to_utc_ms(ev["creation"]), anchor_ms, same_clock=same_clock)
            ok = rel in ("after", "same") if same_clock else rel == "after"
            rule("Event created after the confirmation (none before it)", ok, f"{rel} ({method})")
        linked = (
            len(appts) == 1
            and len(events_) == 1
            and appts[0].get("calendar_event") == events_[0]["name"]
        )
        rule("the Event is linked to the Appointment (calendar_event)", linked)
    elif call == "call3":
        after19_s = to_server(markers["after_step19"])
        for doctype in CALL3_NO_CREATE:
            rows = created(doctype)
            rule(f"no {doctype} created in the call window", len(rows) == 0, f"{len(rows)} found")
            for r in rows:
                rel = order_of(site_text_to_utc_ms(r["creation"]), after19_s, same_clock=False)
                rule(
                    f"no {doctype} created before step 19", rel == "after", f"{rel} (harness band)"
                )
        logs = created("TP Call Log")
        rule(
            "exactly 1 TP Call Log created in the call window", len(logs) == 1, f"{len(logs)} found"
        )
    else:
        rule("ordering anchor available", False, "no anchor could be established")

    deleted_in_window = []
    for d in post["deleted_documents"]:
        if isinstance(d, dict) and isinstance(d.get("creation"), str):
            at = site_text_to_utc_ms(d["creation"])
            if window_start <= at <= window_end:
                deleted_in_window.append(d)
    rule(
        "no Deleted Document for a counted doctype in the call window",
        len(deleted_in_window) == 0,
        f"{len(deleted_in_window)} found",
    )

    for key in ORDERING_NAME_KEYS:
        doctype = COUNTED[key]
        new_names = set(post["names"][key]) - set(pre["names"][key])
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
            "window": {"start_server_ms": window_start, "end_server_ms": window_end},
        }
    )
    return report


def cmd_ordering(args: argparse.Namespace) -> int:
    """Read-only, no network: evaluate the ordering rules for a run folder.

    Writes records-ordering.json in that folder.
    """
    run_dir = Path(args.run_dir)
    snap_dir = run_dir / "record-snapshots"

    def load(path: Path) -> Any:
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"malformed": True}

    capture_path = run_dir / ORDERING_CAPTURE_NAME
    capture = load(capture_path)
    report = evaluate_ordering(
        args.call, capture, load(snap_dir / "pre-run.json"), load(snap_dir / "post-hangup.json")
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


def cmd_ordering_dry_run(args: argparse.Namespace) -> int:
    """Synthetic fixtures for calls 2 and 3, pass and each fail mode. No network, client or site."""
    import acc_voice_ordering_dryrun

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
    s.add_argument("--env-file", default=None, help="read-only env file (ACC_* names only)")
    s.set_defaults(func=cmd_snapshot)
    c = sub.add_parser("check")
    c.add_argument("--run-dir", required=True)
    c.add_argument("--call", required=True, choices=sorted(RULES))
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
    t.add_argument("--out", required=True)
    t.add_argument("--env-file", default=None, help="read-only env file (ACC_* names only)")
    t.set_defaults(func=cmd_timeline)
    o = sub.add_parser("ordering")
    o.add_argument("--run-dir", required=True)
    o.add_argument("--call", required=True, choices=ORDERING_CALLS)
    o.set_defaults(func=cmd_ordering)
    d = sub.add_parser("ordering-dry-run")
    d.add_argument(
        "--out", required=True, help="folder for the synthetic fixtures (no site, no network)"
    )
    d.set_defaults(func=cmd_ordering_dry_run)
    args = parser.parse_args(argv)
    code: int = args.func(args)
    return code


if __name__ == "__main__":
    sys.exit(main())
