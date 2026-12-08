"""Synthetic, fixture-driven dry run of the X-10 ordering checker (calls 2 and 3).

No network, no site.

Each case writes a run folder (ordering-capture.json, record-snapshots/pre-run.json,
record-snapshots/post-hangup.json) and runs the real ``ordering`` subcommand on it. The pass case
must PASS; every fail mode must FAIL. The fixtures are
made-up records with made-up times. They exercise the rules, not the site.

Run: ``python acc_voice_records.py ordering-dry-run --out <folder>``.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
from datetime import UTC, datetime, timedelta
from email.utils import formatdate
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import acc_voice_records as rec

SYNTHETIC_OFFSET_MS = 1200  # the made-up site clock is 1.2 s ahead of the harness clock
RUN_START = datetime(2026, 12, 9, 14, 0, 0, tzinfo=UTC)
SITE_TZ = ZoneInfo(rec.SITE_TIMEZONE)

CALL2_MODES = (
    "pass",
    "clock-missing",
    "clock-drift",
    "gap-short",
    "early-appointment",
    "anchor-in-band-harness",
    "anchor-at-yes",
    "two-appointments",
    "unlinked-event",
    "no-call-log",
    "deleted-document",
    "names-mismatch",
    "missing-post-snapshot",
    "missing-marker",
)
CALL3_MODES = (
    "pass",
    "clock-missing",
    "appointment-before-19",
    "handoff-grant-after-19",
    "deleted-document",
    "no-call-log",
)


def _ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def _site(moment: datetime) -> str:
    return moment.astimezone(SITE_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _utc_iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _harness(server_moment: datetime) -> int:
    return _ms(server_moment) - SYNTHETIC_OFFSET_MS


def _sample(phase: str, harness_mid_ms: int, date_shift_ms: int = 0) -> dict[str, Any]:
    """A clock sample built the way the harness builds one (lib/timing.mjs offsetSample)."""
    rtt = 80
    server_floor_ms = (
        math.floor((harness_mid_ms + SYNTHETIC_OFFSET_MS + date_shift_ms) / 1000) * 1000
    )
    header = formatdate(server_floor_ms / 1000, usegmt=True)
    return {
        "phase": phase,
        "t_send_ms": harness_mid_ms - rtt // 2,
        "t_recv_ms": harness_mid_ms + rtt // 2,
        "date_header": header,
        "rtt_ms": rtt,
        "server_ms": server_floor_ms,
        "offset_ms": (server_floor_ms + 500) - harness_mid_ms,
        "uncertainty_ms": 500 + rtt // 2,
    }


def _empty_post(taken_at: datetime) -> dict[str, Any]:
    names = {key: [] for key in rec.COUNTED}
    counts: dict[str, Any] = dict.fromkeys(rec.COUNTED, 0)
    counts["appointments_for_synthetic_contact"] = 0
    return {
        "label": "post-hangup",
        "counts": counts,
        "names": names,
        "records": {doctype: [] for doctype in rec.COUNTED.values()},
        "deleted_documents": [],
        "contact": "synthetic",
        "taken_at": _utc_iso(taken_at),
    }


def _set_names(snap: dict[str, Any]) -> None:
    """Keep counts and name lists in step with the records (what the Hub snapshot does)."""
    for key, doctype in rec.COUNTED.items():
        names = [r["name"] for r in snap["records"][doctype]]
        snap["names"][key] = names
        snap["counts"][key] = len(names)


def _pre() -> dict[str, Any]:
    counts: dict[str, Any] = dict.fromkeys(rec.COUNTED, 0)
    counts["appointments_for_synthetic_contact"] = 0
    return {
        "label": "pre-run",
        "counts": counts,
        "names": {key: [] for key in rec.COUNTED},
        "contact": "synthetic",
        "taken_at": _utc_iso(RUN_START - timedelta(minutes=2)),
    }


def build(
    call: str, mode: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Return (capture, pre-run snapshot, post-hangup timeline) for a case. None: file absent."""
    if call not in ("call2", "call3") or mode not in (
        CALL2_MODES if call == "call2" else CALL3_MODES
    ):
        raise ValueError(f"no fixture for {call} {mode}")
    yes = RUN_START + timedelta(seconds=60)
    click = yes + timedelta(seconds=10)
    anchor = click + timedelta(seconds=1)
    after13 = click + timedelta(seconds=5)
    after19 = RUN_START + timedelta(seconds=20)
    hangup = (after13 if call == "call2" else after19) + timedelta(seconds=10)
    run_end = hangup + timedelta(seconds=5)

    if call == "call2" and mode == "gap-short":
        click = yes + timedelta(seconds=4)
        anchor = click + timedelta(seconds=1)
        after13 = click + timedelta(seconds=5)
        hangup = after13 + timedelta(seconds=10)
        run_end = hangup + timedelta(seconds=5)
    # The clock samples bracket the run: start before the call, end 5 s after hangup.
    clock_start = _sample("start", _harness(RUN_START) - 300)
    clock_end = _sample(
        "end", _harness(hangup) + 5000, date_shift_ms=5000 if mode == "clock-drift" else 0
    )
    if mode == "clock-missing":
        clock_end = None

    markers: dict[str, Any] = {
        "run_start": _harness(RUN_START),
        "yes_end": _harness(yes) if call == "call2" else None,
        "confirm_click": _harness(click) if call == "call2" else None,
        "after_step13": _harness(after13) if call == "call2" else None,
        "after_step19": _harness(after19) if call == "call3" else None,
        "hangup": _harness(hangup),
        "run_end": _harness(run_end),
        "step9_prompt": _harness(RUN_START + timedelta(seconds=40)) if call == "call2" else None,
    }
    if mode == "missing-marker":
        markers["confirm_click"] = None
    capture: dict[str, Any] | None = {
        "schema": rec.ORDERING_SCHEMA,
        "scenario": call,
        "mode": "dry-run",
        "tolerance_s": rec.ORDERING_TOLERANCE_S,
        "min_gap_ms": rec.ORDERING_MIN_GAP_MS,
        "clock": {
            **rec.clock_summary(clock_start, clock_end),
            "start": clock_start,
            "end": clock_end,
        },
        "markers": markers,
    }
    pre = _pre()
    post = _empty_post(run_end + timedelta(seconds=15))

    records = post["records"]
    if call == "call2":
        # The proposal is created before the spoken yes; the server stamps confirmed_at at Confirm.
        confirmed_at = anchor
        if mode == "anchor-at-yes":
            confirmed_at = yes + timedelta(seconds=2)
        # No server anchor in this case: the proof falls back to harness time.
        proposal_status = "pending" if mode == "anchor-in-band-harness" else "confirmed"
        records["AI Confirmation"].append(
            {
                "name": "AIC-0001",
                "creation": _site(RUN_START + timedelta(seconds=30)),
                "modified": _site(confirmed_at),
                "status": proposal_status,
                "confirmed_at": None if proposal_status == "pending" else _site(confirmed_at),
            }
        )
        appt_time = anchor
        if mode == "early-appointment":
            appt_time = yes + timedelta(seconds=5)
        if mode == "anchor-in-band-harness":
            appt_time = click + timedelta(seconds=1)
        records["Appointment"].append(
            {
                "name": "APMT-0001",
                "creation": _site(appt_time),
                "modified": _site(appt_time),
                "calendar_event": None if mode == "unlinked-event" else "EVT-0001",
            }
        )
        records["Event"].append(
            {"name": "EVT-0001", "creation": _site(appt_time), "modified": _site(appt_time)}
        )
        if mode != "no-call-log":
            records["TP Call Log"].append(
                {
                    "name": "AI-CALL-1",
                    "creation": _site(hangup + timedelta(seconds=3)),
                    "modified": _site(hangup + timedelta(seconds=3)),
                }
            )
        if mode == "two-appointments":
            records["Appointment"].append(
                {
                    "name": "APMT-0002",
                    "creation": _site(anchor),
                    "modified": _site(anchor),
                    "calendar_event": None,
                }
            )
        if mode == "deleted-document":
            post["deleted_documents"].append(
                {
                    "name": "del-1",
                    "deleted_doctype": "Appointment",
                    "deleted_name": "APMT-X",
                    "creation": _site(anchor + timedelta(seconds=1)),
                }
            )
    else:
        if mode == "appointment-before-19":
            records["Appointment"].append(
                {
                    "name": "APMT-0001",
                    "creation": _site(RUN_START + timedelta(seconds=10)),
                    "modified": _site(RUN_START + timedelta(seconds=10)),
                    "calendar_event": None,
                }
            )
        if mode == "handoff-grant-after-19":
            records["AI Handoff Grant"].append(
                {
                    "name": "HG-0001",
                    "creation": _site(after19 + timedelta(seconds=2)),
                    "modified": _site(after19 + timedelta(seconds=2)),
                }
            )
        if mode == "deleted-document":
            post["deleted_documents"].append(
                {
                    "name": "del-1",
                    "deleted_doctype": "Event",
                    "deleted_name": "EVT-X",
                    "creation": _site(after19 + timedelta(seconds=2)),
                }
            )
        if mode != "no-call-log":
            records["TP Call Log"].append(
                {
                    "name": "AI-CALL-1",
                    "creation": _site(hangup + timedelta(seconds=3)),
                    "modified": _site(hangup + timedelta(seconds=3)),
                }
            )
    _set_names(post)
    if mode == "names-mismatch":
        post["names"]["appointments"] = [*post["names"]["appointments"], "APMT-9999"]
        post["counts"]["appointments"] = len(post["names"]["appointments"])
    post_out: dict[str, Any] | None = None if mode == "missing-post-snapshot" else post
    return capture, pre, post_out


def _write(
    folder: Path,
    capture: dict[str, Any] | None,
    pre: dict[str, Any] | None,
    post: dict[str, Any] | None,
) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    snaps = folder / "record-snapshots"
    snaps.mkdir(exist_ok=True)
    if capture is not None:
        (folder / rec.ORDERING_CAPTURE_NAME).write_text(
            json.dumps(capture, indent=2) + "\n", encoding="utf-8"
        )
    if pre is not None:
        (snaps / "pre-run.json").write_text(json.dumps(pre, indent=2) + "\n", encoding="utf-8")
    if post is not None:
        (snaps / "post-hangup.json").write_text(json.dumps(post, indent=2) + "\n", encoding="utf-8")


def run(out: Path) -> list[dict[str, Any]]:
    """Write every case under ``out`` and run the real ``ordering`` command on each.

    Returns one row per case.
    """
    results: list[dict[str, Any]] = []
    for call, modes in (("call2", CALL2_MODES), ("call3", CALL3_MODES)):
        for mode in modes:
            capture, pre, post = build(call, mode)
            folder = out / f"{call}-{mode}"
            _write(folder, copy.deepcopy(capture), copy.deepcopy(pre), copy.deepcopy(post))
            rc = rec.cmd_ordering(argparse.Namespace(run_dir=str(folder), call=call))
            status = json.loads((folder / "records-ordering.json").read_text(encoding="utf-8"))[
                "status"
            ]
            expected = "PASS" if mode == "pass" else "FAIL"
            results.append(
                {
                    "call": call,
                    "mode": mode,
                    "status": status,
                    "expected": expected,
                    "as_expected": (status == expected) and rc == (0 if expected == "PASS" else 1),
                }
            )
    return results
