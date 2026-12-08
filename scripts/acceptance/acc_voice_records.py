"""Deterministic record checks for the autonomous voice harness (Phase 1). READ-ONLY.

Subcommands:
  snapshot --label LABEL --out PATH
      Count the record types the three Phase 1 calls can create, with the read-back identity
      (ACC_READBACK_KEY / ACC_READBACK_SECRET). Writes a JSON snapshot. Never writes to the site.
  check --run-dir DIR --call {call1,call2,call3}
      Compare the snapshots in DIR/record-snapshots/ with the rules below. Exit 0 only if every
      rule passes. Writes DIR/records-check.json. A missing snapshot is a FAIL, never a skip.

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
import sys
from pathlib import Path
from typing import Any

from acc_client import AcceptanceClient
from acc_config import load_settings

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


def count_all(client: AcceptanceClient, principal: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, doctype in COUNTED.items():
        out[key] = client.get_count(doctype, {}, principal)
    out["appointments_for_synthetic_contact"] = client.get_count(
        "Appointment", {"customer_email": SYNTHETIC_CONTACT}, principal
    )
    return out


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
    results = []
    ok_all = True
    for frm, to, metric, expected in RULES[args.call]:
        if frm not in snaps or to not in snaps:
            results.append({"rule": f"{frm}->{to} {metric}", "ok": False, "reason": "snapshot missing"})
            ok_all = False
            continue
        delta = snaps[to][metric] - snaps[frm][metric]
        ok = (delta >= 0) if expected == ">=0" else (delta == expected)
        ok_all = ok_all and ok
        results.append({"rule": f"{frm}->{to} {metric}", "delta": delta, "expected": expected, "ok": ok})
    # Consistency: the contact-scoped Appointment count can never exceed the total.
    for label, counts in snaps.items():
        consistent = counts["appointments_for_synthetic_contact"] <= counts["appointments"]
        ok_all = ok_all and consistent
        results.append({"rule": f"{label} contact<=total appointments", "ok": consistent})
    report = {"call": args.call, "status": "PASS" if ok_all else "FAIL", "results": results}
    Path(args.run_dir).mkdir(parents=True, exist_ok=True)
    (Path(args.run_dir) / "records-check.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for r in results:
        print(("ok   " if r["ok"] else "FAIL ") + r["rule"] + (f" delta={r['delta']}" if "delta" in r else ""))
    print(f"{args.call}: {report['status']}")
    return 0 if ok_all else 1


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
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
