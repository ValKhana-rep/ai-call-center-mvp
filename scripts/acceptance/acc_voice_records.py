"""Deterministic record checks for the autonomous voice harness (Phase 1). READ-ONLY.

Subcommands:
  snapshot --label LABEL --out PATH
      Count the record types the three Phase 1 calls can create, with the read-back identity
      (ACC_READBACK_KEY / ACC_READBACK_SECRET). Writes a JSON snapshot. Never writes to the site.
  check --run-dir DIR --call {call1,call2,call3}
      Compare the snapshots in DIR/record-snapshots/ with the rules below. Exit 0 only if every
      rule passes. Writes DIR/records-check.json. A missing snapshot is a FAIL, never a skip.
  postcheck --run-dir DIR --call call1 --window-start TS --window-end TS
      Post-hoc check for a call that has NO pre-run snapshot (call 1 on the OMEN, where
      ACC_RECORD_SNAPSHOT_PROGRAM was not set). Asks the site what was CREATED or MODIFIED inside
      the call's time window. Exit 0 only if every rule passes. Writes DIR/records-postcheck.json.
      TS is "YYYY-MM-DD HH:MM:SS" in the SITE's clock (Frappe stores `creation` and `modified`
      in the site timezone, not UTC). Read-only; uses the read-back identity only.

Credentials and the site are read by acc_config.load_settings (names only are logged). Values are
never printed or written. Synthetic contacts only.

Rules are deliberately narrow: they assert counts and links the harness can prove from the site.
They do not assert the spoken answer, the ticket priority or the absence of a profile read (the
worker keeps no method trace; see the Phase 1 prep report, gap G-2).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from acc_client import AcceptanceClient
from acc_config import Credential, load_settings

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

_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


class CountClient(Protocol):
    """The one client call the checks use. ``AcceptanceClient`` satisfies it."""

    def get_count(
        self, doctype: str, filters: Mapping[str, Any] | list[Any], principal: Credential
    ) -> int: ...


def count_all(client: CountClient, principal: Credential) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, doctype in COUNTED.items():
        out[key] = client.get_count(doctype, {}, principal)
    out["appointments_for_synthetic_contact"] = client.get_count(
        "Appointment", {"customer_email": SYNTHETIC_CONTACT}, principal
    )
    return out


def valid_window_ts(value: str) -> str:
    """Return ``value`` if it is ``YYYY-MM-DD HH:MM:SS``; raise ``ValueError`` otherwise."""
    if not _TS_RE.match(value):
        raise ValueError("window timestamps must be 'YYYY-MM-DD HH:MM:SS' in the site clock")
    try:
        datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except ValueError as exc:
        raise ValueError("window timestamp is not a valid calendar date and time") from exc
    return value


def collect_posthoc_counts(
    client: CountClient, principal: Credential, window_start: str, window_end: str
) -> dict[str, Any]:
    """Count creations and edits inside the window. Read-only: only ``get_count`` is called."""
    start = valid_window_ts(window_start)
    end = valid_window_ts(window_end)
    # Fixed-width 'YYYY-MM-DD HH:MM:SS' strings compare chronologically. An empty or inverted
    # window (end <= start) would count nothing and could read as a PASS, so it fails closed.
    if start >= end:
        raise ValueError("window_start must be earlier than window_end")
    created: dict[str, int] = {}
    for doctype in (*POSTHOC_NO_CREATE_CALL1, "TP Call Log"):
        created[doctype] = client.get_count(
            doctype, [["creation", ">=", start], ["creation", "<", end]], principal
        )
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
    return {"created_in_window": created, "edited_existing_in_window": edited}


def evaluate_posthoc(counts: Mapping[str, Any], call: str) -> dict[str, Any]:
    """Apply the post-hoc rules to collected counts. Pure: no I/O."""
    if call not in POSTHOC_CALLS:
        raise ValueError(f"no post-hoc rules for {call}")
    created = counts["created_in_window"]
    edited = counts["edited_existing_in_window"]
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
    for doctype in POSTHOC_NO_EDIT_CALL1:
        results.append(
            {
                "rule": f"edited existing in window: {doctype}",
                "value": edited[doctype],
                "expected": 0,
                "ok": edited[doctype] == 0,
            }
        )
    ok_all = all(r["ok"] for r in results)
    return {"call": call, "status": "PASS" if ok_all else "FAIL", "results": results}


def cmd_snapshot(args: argparse.Namespace) -> int:
    settings = load_settings(os.environ, env_file_text=read_env(args.env_file), roles=("readback",))
    client = AcceptanceClient(settings.base_url)
    counts = count_all(client, settings.credential("readback"))
    data = {"label": args.label, "counts": counts, "contact": "synthetic"}
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"snapshot {args.label}: written ({len(counts)} counts)")
    return 0


def read_env(path: str | None) -> str | None:
    if not path:
        return None
    return Path(path).read_text(encoding="utf-8")


def cmd_check(args: argparse.Namespace) -> int:
    snap_dir = Path(args.run_dir) / "record-snapshots"
    snaps: dict[str, dict[str, Any]] = {}
    labels = {r[0] for r in RULES[args.call]} | {r[1] for r in RULES[args.call]}
    for label in labels:
        path = snap_dir / f"{label}.json"
        if path.exists():
            snaps[label] = json.loads(path.read_text(encoding="utf-8"))["counts"]
    results: list[dict[str, Any]] = []
    ok_all = True
    for frm, to, metric, expected in RULES[args.call]:
        if frm not in snaps or to not in snaps:
            results.append(
                {"rule": f"{frm}->{to} {metric}", "ok": False, "reason": "snapshot missing"}
            )
            ok_all = False
            continue
        delta = snaps[to][metric] - snaps[frm][metric]
        ok = (delta >= 0) if expected == ">=0" else (delta == expected)
        ok_all = ok_all and ok
        results.append(
            {"rule": f"{frm}->{to} {metric}", "delta": delta, "expected": expected, "ok": ok}
        )
    # Consistency: the contact-scoped Appointment count can never exceed the total.
    for label, counts in snaps.items():
        consistent = counts["appointments_for_synthetic_contact"] <= counts["appointments"]
        ok_all = ok_all and consistent
        results.append({"rule": f"{label} contact<=total appointments", "ok": consistent})
    report = {"call": args.call, "status": "PASS" if ok_all else "FAIL", "results": results}
    Path(args.run_dir).mkdir(parents=True, exist_ok=True)
    (Path(args.run_dir) / "records-check.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    for r in results:
        print(
            ("ok   " if r["ok"] else "FAIL ")
            + r["rule"]
            + (f" delta={r['delta']}" if "delta" in r else "")
        )
    print(f"{args.call}: {report['status']}")
    return 0 if ok_all else 1


def cmd_postcheck(args: argparse.Namespace) -> int:
    settings = load_settings(os.environ, env_file_text=read_env(args.env_file), roles=("readback",))
    client = AcceptanceClient(settings.base_url)
    report: dict[str, Any]
    try:
        counts = collect_posthoc_counts(
            client, settings.credential("readback"), args.window_start, args.window_end
        )
    except (RuntimeError, ValueError) as exc:
        # Fail closed: no counts means no PASS. Only the error class is reported, never a message
        # that could echo a response body.
        report = {"call": args.call, "status": "FAIL", "error": type(exc).__name__}
    else:
        report = evaluate_posthoc(counts, args.call)
        report["window"] = {"start": args.window_start, "end": args.window_end}
        report["counts"] = counts
    Path(args.run_dir).mkdir(parents=True, exist_ok=True)
    out = Path(args.run_dir) / "records-postcheck.json"
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for r in report.get("results", []):
        print(("ok   " if r["ok"] else "FAIL ") + r["rule"] + f" value={r['value']}")
    if "error" in report:
        print(f"postcheck error: {report['error']}")
    print(f"{args.call} post-hoc: {report['status']}")
    return 0 if report["status"] == "PASS" else 1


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
    c.set_defaults(func=cmd_check)
    p = sub.add_parser("postcheck")
    p.add_argument("--run-dir", required=True)
    p.add_argument("--call", required=True, choices=POSTHOC_CALLS)
    p.add_argument("--window-start", required=True, help="site clock, 'YYYY-MM-DD HH:MM:SS'")
    p.add_argument("--window-end", required=True, help="site clock, 'YYYY-MM-DD HH:MM:SS'")
    p.add_argument("--env-file", default=None, help="read-only env file (ACC_* names only)")
    p.set_defaults(func=cmd_postcheck)
    args = parser.parse_args(argv)
    code: int = args.func(args)
    return code


if __name__ == "__main__":
    sys.exit(main())
