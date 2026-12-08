"""Synthetic, fixture-driven dry run of the X-10 Hub check for calls 2 and 3. No network, no site.

Each case writes a run folder (ordering-capture.json, record-snapshots/pre-run.json and
record-snapshots/post-hangup.json, every one bound to RUN_ID) and then runs the documented Hub entry
point on it: ``check-call --dry-run --expect ...``. The pass case must PASS with its expected record
names; every fail mode must FAIL with exit 1. The fixtures are made-up records with made-up times.
They exercise the rules, not the site.

Run: ``python acc_voice_records.py ordering-dry-run --out <folder>``.
"""

from __future__ import annotations

import contextlib
import copy
import io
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
RUN_ID = "dryrun-run-0001"
QUERY_MS = 50  # the made-up duration of one counter query: the finish is this long after the start
EXPECT: dict[str, list[str]] = {
    "call2": ["appointments=APMT-DemoPatient-0001", "events=EV00001", "call_logs=AI-CALL-1"],
    "call3": ["call_logs=AI-CALL-1"],
}

SITE = "acc-dryrun"  # the made-up read-back site; every record and counter file names it
SERIES_MODES = (
    "series-gap",
    "series-missing",
    "series-stale",
    "series-run-id-mismatch",
    "series-pre-late",
    "series-post-early",
    "series-other-site",
    # Round 5: the window edges in milliseconds, with no slack in the unsafe direction.
    "series-pre-plus-2s",  # pre-run counter query finishes 2 s AFTER the window start
    "series-post-minus-2s",  # post-hangup counter query starts 2 s BEFORE the window end
    "series-post-between",  # post-hangup counter query starts after the hangup, before the timeline
)
CALL2_MODES = (
    "pass",
    "clock-missing",
    "clock-date-missing",
    "clock-drift",
    "clock-rtt-over-cap",
    "gap-short",
    "anchor-before-click",
    "anchor-in-band-harness",
    "anchor-missing",
    "anchor-unstamped",
    "anchor-older-unstamped-consumed",  # a valid anchor plus an older row consumed in the window
    "confirmed-not-consumed",
    "operation-session-mismatch",
    "operation-target-mismatch",
    "early-appointment",
    "two-appointments",
    "unlinked-event",
    "no-call-log",
    "deleted-document",
    "deleted-without-creation",
    "names-mismatch",
    "malformed-creation",
    "malformed-confirmed-at",
    "missing-post-snapshot",
    "missing-marker",
    "shifted-run-start",
    "run-id-mismatch",
    "wrong-scenario",
    "post-before-hangup",
    "pre-after-run-start",
    *SERIES_MODES,
)
CALL3_MODES = (
    "pass",
    "clock-missing",
    "clock-date-missing",
    "appointment-before-19",
    "handoff-grant-after-19",
    "step19-after-hangup",
    "deleted-document",
    "deleted-without-creation",
    "no-call-log",
    "malformed-creation",
    "run-id-mismatch",
    "wrong-scenario",
    "post-before-hangup",
    *SERIES_MODES,
)


def _ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def _site(moment: datetime) -> str:
    return moment.astimezone(SITE_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _utc_iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds")


def _from_ms(ms: int) -> datetime:
    """Exact integer milliseconds since the epoch to an aware UTC datetime (no float rounding)."""
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=ms)


def _harness(server_moment: datetime) -> int:
    return _ms(server_moment) - SYNTHETIC_OFFSET_MS


def _sample(phase: str, harness_mid_ms: int, date_shift_ms: int = 0) -> dict[str, Any]:
    """A clock sample built the way the harness builds one (lib/timing.mjs), 80 ms round trip."""
    server_floor_ms = (
        math.floor((harness_mid_ms + SYNTHETIC_OFFSET_MS + date_shift_ms) / 1000) * 1000
    )
    return {
        "phase": phase,
        "t_send_ms": harness_mid_ms - 40,
        "t_recv_ms": harness_mid_ms + 40,
        "date_header": formatdate(server_floor_ms / 1000, usegmt=True),
        "rtt_ms": 80,
        "offset_ms": server_floor_ms + 500 - harness_mid_ms,
        "uncertainty_ms": 540,
    }


def _asymmetric_sample(phase: str, harness_mid_ms: int, date_shift_ms: int = 0) -> dict[str, Any]:
    """Sol's case: a 3 s round trip with the delay all on one side, and a 3 s clock drift."""
    server_floor_ms = (
        math.floor((harness_mid_ms + SYNTHETIC_OFFSET_MS + date_shift_ms) / 1000) * 1000
    )
    return {
        "phase": phase,
        "t_send_ms": harness_mid_ms - 2500,
        "t_recv_ms": harness_mid_ms + 500,
        "date_header": formatdate(server_floor_ms / 1000, usegmt=True),
        "rtt_ms": 3000,
        "offset_ms": server_floor_ms + 500 - harness_mid_ms,
        "uncertainty_ms": 2000,
    }


def _empty_post(taken_at: datetime) -> dict[str, Any]:
    names: dict[str, list[str]] = {key: [] for key in rec.COUNTED}
    counts: dict[str, Any] = dict.fromkeys(rec.COUNTED, 0)
    counts["appointments_for_synthetic_contact"] = 0
    records: dict[str, list[dict[str, Any]]] = {doctype: [] for doctype in rec.TIMELINE_FIELDS}
    return {
        "label": "post-hangup",
        "run_id": RUN_ID,
        "site": SITE,
        "counts": counts,
        "names": names,
        "records": records,
        "deleted_documents": [],
        "contact": "synthetic",
        "taken_at": _utc_iso(taken_at),
    }


def _set_names(snap: dict[str, Any]) -> None:
    """Keep counts and name lists in step with the records (what the Hub timeline does)."""
    for key, doctype in rec.COUNTED.items():
        names = [r["name"] for r in snap["records"][doctype]]
        snap["names"][key] = names
        snap["counts"][key] = len(names)


def _pre(taken_at: datetime) -> dict[str, Any]:
    counts: dict[str, Any] = dict.fromkeys(rec.COUNTED, 0)
    counts["appointments_for_synthetic_contact"] = 0
    return {
        "label": "pre-run",
        "run_id": RUN_ID,
        "site": SITE,
        "counts": counts,
        "names": {key: [] for key in rec.COUNTED},
        "contact": "synthetic",
        "taken_at": _utc_iso(taken_at),
    }


def build(
    call: str, mode: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Return (capture, pre-run snapshot, post-hangup timeline) for a case. None: file absent."""
    modes = CALL2_MODES if call == "call2" else CALL3_MODES
    if call not in rec.ORDERING_CALLS or mode not in modes:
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
    if call == "call2" and mode == "anchor-before-click":
        anchor = yes + timedelta(seconds=5)
    if call == "call2" and mode == "clock-rtt-over-cap":
        anchor = click - timedelta(milliseconds=100)  # Sol's case: booking 100 ms before the click
    if call == "call2" and mode == "anchor-in-band-harness":
        anchor = click + timedelta(seconds=1)
    # Clock samples bracket the run: start before the call, end 5 s after hangup.
    clock_start: dict[str, Any] | None = _sample("start", _harness(RUN_START) - 300)
    clock_end: dict[str, Any] | None = _sample("end", _harness(hangup) + 5000)
    if mode == "clock-missing":
        clock_end = None
    if mode == "clock-date-missing":
        clock_end = {**_sample("end", _harness(hangup) + 5000), "date_header": None}
    if mode == "clock-drift":
        clock_end = _sample("end", _harness(hangup) + 5000, date_shift_ms=5000)
    if mode == "clock-rtt-over-cap":
        clock_start = _asymmetric_sample("start", _harness(RUN_START) - 300)
        clock_end = _asymmetric_sample("end", _harness(hangup) + 5000, date_shift_ms=3000)
    step19_marker = after19
    if call == "call3" and mode == "step19-after-hangup":
        step19_marker = hangup + timedelta(seconds=2)
    run_start_marker = RUN_START
    if call == "call2" and mode == "shifted-run-start":
        run_start_marker = yes + timedelta(seconds=5)

    markers: dict[str, Any] = {
        "run_start": _harness(run_start_marker),
        "yes_end": _harness(yes) if call == "call2" else None,
        "confirm_click": _harness(click) if call == "call2" else None,
        "after_step13": _harness(after13) if call == "call2" else None,
        "after_step19": _harness(step19_marker) if call == "call3" else None,
        "hangup": _harness(hangup),
        "run_end": _harness(run_end),
        "step9_prompt": _harness(RUN_START + timedelta(seconds=40)) if call == "call2" else None,
    }
    if mode == "missing-marker":
        if call == "call2":
            markers["confirm_click"] = None
        else:
            markers["after_step19"] = None
    scenario = "call3" if mode == "wrong-scenario" and call == "call2" else call
    if mode == "wrong-scenario" and call == "call3":
        scenario = "call2"
    capture: dict[str, Any] | None = {
        "schema": rec.ORDERING_SCHEMA,
        "scenario": scenario,
        "mode": "dry-run",
        "run_id": RUN_ID,
        "tolerance_s": rec.ORDERING_TOLERANCE_S,
        "min_gap_ms": rec.ORDERING_MIN_GAP_MS,
        "clock": {
            **rec.clock_summary(clock_start, clock_end),
            "start": clock_start,
            "end": clock_end,
        },
        "markers": markers,
    }
    pre_taken = RUN_START - timedelta(minutes=2)
    if mode == "pre-after-run-start":
        pre_taken = RUN_START + timedelta(seconds=30)
    pre: dict[str, Any] = _pre(pre_taken)
    post_taken = run_end + timedelta(seconds=15)
    if mode == "post-before-hangup":
        post_taken = hangup - timedelta(seconds=20)
    post = _empty_post(post_taken)
    records = post["records"]

    if call == "call2":
        consumed = mode != "confirmed-not-consumed"
        status = "consumed" if consumed else "confirmed"
        confirmed_at: str | None = _site(anchor)
        if mode == "anchor-in-band-harness":
            status, confirmed_at = "pending", None
        if mode == "malformed-confirmed-at":
            confirmed_at = "not-a-date"
        if mode == "anchor-unstamped":
            confirmed_at = None  # consumed, but the server never stamped confirmed_at
        if mode != "anchor-missing":
            records["AI Confirmation"].append(
                {
                    "name": "AIC-0001",
                    "creation": _site(RUN_START + timedelta(seconds=30)),
                    "modified": _site(anchor),
                    "status": status,
                    "session": "SESS-1",
                    "confirmed_at": confirmed_at,
                    "consumed_at": _site(anchor) if consumed and status == "consumed" else None,
                    "consumed_by_operation": "OP-1" if consumed and status == "consumed" else None,
                }
            )
        if mode == "anchor-older-unstamped-consumed":
            # An older row, created a day before the run, never stamped with confirmed_at, and
            # consumed inside the window. It sits beside the valid anchor above (round 5, Sol).
            records["AI Confirmation"].append(
                {
                    "name": "AIC-0000",
                    "creation": _site(RUN_START - timedelta(days=1)),
                    "modified": _site(anchor),
                    "status": "consumed",
                    "session": "SESS-0",
                    "confirmed_at": None,
                    "consumed_at": _site(anchor),
                    "consumed_by_operation": "OP-1",
                }
            )
        records["AI Operation"].append(
            {
                "name": "OP-1",
                "creation": "not-a-date"
                if mode == "malformed-creation"
                else _site(RUN_START + timedelta(seconds=30)),
                "session_id": "SESS-2" if mode == "operation-session-mismatch" else "SESS-1",
                "target_doctype": "Appointment",
                "target_name": "APMT-OTHER"
                if mode == "operation-target-mismatch"
                else "APMT-DemoPatient-0001",
            }
        )
        appt_time = anchor
        if mode == "early-appointment":
            appt_time = yes + timedelta(seconds=5)
        if mode == "anchor-in-band-harness":
            appt_time = click + timedelta(seconds=1)
        records["Appointment"].append(
            {
                "name": "APMT-DemoPatient-0001",
                "creation": _site(appt_time),
                "modified": _site(appt_time),
                "calendar_event": None if mode == "unlinked-event" else "EV00001",
            }
        )
        records["Event"].append(
            {"name": "EV00001", "creation": _site(appt_time), "modified": _site(appt_time)}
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
                    "name": "APMT-DemoPatient-0002",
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
                    "name": "APMT-DemoPatient-0001",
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
        if mode == "malformed-creation":
            records["AI Operation"].append(
                {
                    "name": "OP-1",
                    "creation": "not-a-date",
                    "session_id": "SESS-1",
                    "target_doctype": None,
                    "target_name": None,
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
    if mode == "deleted-without-creation":
        post["deleted_documents"].append(
            {"name": "del-2", "deleted_doctype": "Appointment", "deleted_name": "APMT-Y"}
        )
    _set_names(post)
    if mode == "names-mismatch":
        post["names"]["appointments"] = [*post["names"]["appointments"], "APMT-DemoPatient-9999"]
        post["counts"]["appointments"] = len(post["names"]["appointments"])
    if mode == "run-id-mismatch":
        pre["run_id"] = "some-other-run"
    post_out: dict[str, Any] | None = None if mode == "missing-post-snapshot" else post
    return capture, pre, post_out


def build_series(
    call: str,
    mode: str,
    pre: dict[str, Any] | None,
    post: dict[str, Any] | None,
    capture: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """The series counter files for a case (X-10 item 6). None: the file is absent.

    The counters are what the names imply: Appointment and HD Ticket share key "", Event is "EV".
    series-gap adds one to key "" as a created-then-deleted Appointment would (a number taken,
    no row)."""
    if call not in rec.ORDERING_CALLS or mode not in (*CALL2_MODES, *CALL3_MODES):
        raise ValueError(f"no series fixture for {call} {mode}")
    if mode == "series-missing" or pre is None:
        return None, None
    run_id = "some-other-run" if mode == "series-run-id-mismatch" else RUN_ID
    # The hangup and the window start on the server clock, in integer milliseconds: the capture's
    # harness markers plus the synthetic offset, and the run start less the band (round 5).
    hangup_server: datetime | None = None
    window_start_ms: int | None = None
    if capture is not None:
        hangup_server = _from_ms(int(capture["markers"]["hangup"]) + SYNTHETIC_OFFSET_MS)
        band_ms = capture["clock"].get("band_ms")
        if isinstance(band_ms, (int, float)):
            run_start_ms = int(capture["markers"]["run_start"]) + SYNTHETIC_OFFSET_MS
            window_start_ms = run_start_ms - round(band_ms)
    created: dict[str, int] = dict.fromkeys(rec.SERIES_KEYS, 0)
    counters_post: dict[str, int] = {}
    if post is not None:
        for metric, (key, _pattern) in rec.SERIES_DOCTYPES.items():
            created[key] += len(post["names"][metric])
        counters_post = {k: v for k, v in created.items() if v}
    if mode == "series-gap":
        counters_post[""] = counters_post.get("", 0) + 1
    # Each counter query runs for QUERY_MS: the pre-run one FINISHES at pre_finish, the post-hangup
    # one STARTS at post_start. The window is [window start, window end]; the timeline's taken_at is
    # the window end.
    query_ms = timedelta(milliseconds=QUERY_MS)
    pre_finish = datetime.fromisoformat(pre["taken_at"])
    if mode == "series-pre-late" and hangup_server is not None:
        # One second before the hangup: after the window start, so it fails the window check.
        pre_finish = hangup_server - timedelta(seconds=1)
    if mode == "series-pre-plus-2s" and window_start_ms is not None:
        # Two seconds AFTER the window start: the unsafe direction, which must fail.
        pre_finish = _from_ms(window_start_ms + 2000)
    series_pre = {
        "label": "pre-run",
        "run_id": run_id,
        "site": SITE,
        "keys": list(rec.SERIES_KEYS),
        "series": {},
        "query_started_at": _utc_iso(pre_finish - query_ms),
        "query_finished_at": _utc_iso(pre_finish),
    }
    if post is None:
        return series_pre, None
    window_end = datetime.fromisoformat(post["taken_at"])
    post_start = window_end
    if mode == "series-stale":
        post_start = window_end + timedelta(seconds=600)
    if mode == "series-post-early" and hangup_server is not None:
        # Twenty seconds before the hangup: the counter is read before the call ended.
        post_start = hangup_server - timedelta(seconds=20)
    if mode == "series-post-minus-2s":
        # Two seconds BEFORE the window end: the unsafe direction, which must fail.
        post_start = window_end - timedelta(seconds=2)
    if mode == "series-post-between" and hangup_server is not None:
        # After the hangup but before the timeline end: the counter misses the window's tail.
        post_start = hangup_server + timedelta(seconds=10)
    series_post = {
        "label": "post-hangup",
        "run_id": run_id,
        "site": "other-site" if mode == "series-other-site" else SITE,
        "keys": list(rec.SERIES_KEYS),
        "series": counters_post,
        "query_started_at": _utc_iso(post_start),
        "query_finished_at": _utc_iso(post_start + query_ms),
    }
    return series_pre, series_post


def _write(
    folder: Path,
    capture: dict[str, Any] | None,
    pre: dict[str, Any] | None,
    post: dict[str, Any] | None,
    series_pre: dict[str, Any] | None = None,
    series_post: dict[str, Any] | None = None,
) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    snaps = folder / "record-snapshots"
    snaps.mkdir(exist_ok=True)
    if series_pre is not None:
        (snaps / rec.SERIES_FILES["pre-run"]).write_text(
            json.dumps(series_pre, indent=2) + "\n", encoding="utf-8"
        )
    if series_post is not None:
        (snaps / rec.SERIES_FILES["post-hangup"]).write_text(
            json.dumps(series_post, indent=2) + "\n", encoding="utf-8"
        )
    if capture is not None:
        (folder / rec.ORDERING_CAPTURE_NAME).write_text(
            json.dumps(capture, indent=2) + "\n", encoding="utf-8"
        )
    if pre is not None:
        (snaps / "pre-run.json").write_text(json.dumps(pre, indent=2) + "\n", encoding="utf-8")
    if post is not None:
        (snaps / "post-hangup.json").write_text(json.dumps(post, indent=2) + "\n", encoding="utf-8")


def run(out: Path) -> list[dict[str, Any]]:
    """Write every case under ``out`` and run the documented ``check-call`` command on each.

    Returns one row per case; ``as_expected`` is True only when the status and the exit code
    match."""
    results: list[dict[str, Any]] = []
    for call, modes in (("call2", CALL2_MODES), ("call3", CALL3_MODES)):
        for mode in modes:
            capture, pre, post = build(call, mode)
            series_pre, series_post = build_series(call, mode, pre, post, capture)
            folder = out / f"{call}-{mode}"
            _write(
                folder,
                copy.deepcopy(capture),
                copy.deepcopy(pre),
                copy.deepcopy(post),
                copy.deepcopy(series_pre),
                copy.deepcopy(series_post),
            )
            argv = [
                "check-call",
                "--run-dir",
                str(folder),
                "--call",
                call,
                "--run-id",
                RUN_ID,
                "--dry-run",
            ]
            for item in EXPECT[call]:
                argv += ["--expect", item]
            with contextlib.redirect_stdout(io.StringIO()):
                rc = rec.main(argv)
            status = json.loads((folder / "records-check-call.json").read_text(encoding="utf-8"))[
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
