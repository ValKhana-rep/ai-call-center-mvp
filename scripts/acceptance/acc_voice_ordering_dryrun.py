"""Synthetic, fixture-driven dry run of the X-10 Hub check for calls 2 and 3. No network, no site.

Each case writes a run folder (ordering-capture.json, record-snapshots/pre-run.json and
record-snapshots/post-hangup.json in the `hub-snapshot` shape, every one bound to RUN_ID) and then
runs the documented entry point on it: ``check-call --dry-run --expect ...``. The pass case must
PASS with its expected record names; every fail mode must FAIL with exit 1. The fixtures are made-up
records with made-up times. They exercise the rules, not the site.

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
EXPECT: dict[str, list[str]] = {
    "call2": ["appointments=APMT-DemoPatient-0001", "events=EV00001", "call_logs=AI-CALL-1"],
    "call3": ["call_logs=AI-CALL-1"],
    "call4": ["call_logs=AI-CALL-1"],
    "call5": ["call_logs=AI-CALL-1"],
    "call6": ["hd_tickets=0001", "call_logs=AI-CALL-1"],
    "call7": ["call_logs=AI-CALL-1"],
    "call8": ["call_logs=AI-CALL-1"],
}

SITE = "acc-dryrun"  # the made-up bench site; every snapshot names it
# Round 6: cases both calls run. One read gives records and counters, so there are no counter files.
COMMON_MODES = (
    "series-gap",  # a number taken, no row
    "series-missing",  # no counter rows in the snapshots
    "series-run-id-mismatch",  # the post-hangup snapshot is bound to another run
    "series-other-site",
    "not-a-hub-snapshot",  # a file in the retired HTTP shape
    "pre-late",  # pre-run read one second before the hangup
    "pre-plus-2s",  # pre-run read 2 s AFTER the window start
    "post-early",  # post-hangup read 20 s before the hangup
    "post-inside-band",  # post-hangup read 1 s after the hangup: inside the band
    "ticket-before-window",  # HD Ticket created after the pre-run read, before the window
    "consumed-in-window",  # an older, stamped AI Confirmation consumed inside the window
    "consumed-without-time",  # an older row now "consumed", no consumed_at, modified in the window
    "preexisting-row-gone",  # an AI Verification Challenge in the pre-run read, gone afterwards
    "deleted-before-window",  # a new tombstone stamped after the pre-run read, before the window
    # The newest HD Ticket deleted before the window rewinds counter "", then an Appointment is
    # created and permanently deleted inside it: the counter movement balances.
    "rewind-then-delete",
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
    "operation-session-empty",
    "consumed-before-confirmed",
    "consumed-before-window",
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
    *COMMON_MODES,
)
CALL4_MODES = (
    "pass",
    "pass-with-ticket",
    "two-tickets",
    "appointment-created",
    "no-call-log",
    "deleted-document",
    "wrong-scenario",
    "missing-marker",
)
CALL5_MODES = (
    "pass",
    "gap-short",
    "anchor-before-click",
    "new-appointment-created",
    "schedule-unchanged",
    "appointment-not-modified",
    "event-not-modified",
    "no-verification-challenge",
    "only-one-confirmation",
    "no-call-log",
    "deleted-document",
)
CALL6_MODES = (
    "pass",
    "no-ticket",
    "two-tickets",
    "appointment-created",
    "no-call-log",
    "deleted-document",
)
CALL7_MODES = (
    "pass",
    "ticket-created",
    "handoff-grant-created",
    "appointment-created",
    "no-call-log",
    "deleted-document",
)
CALL8_MODES = (
    "pass",
    "pass-pending-confirmation",
    "pass-revoked-confirmation",
    "confirmed-confirmation",
    "consumed-confirmation",
    "appointment-created",
    "ticket-created",
    "no-call-log",
    "deleted-document",
)
MODES_BY_CALL: dict[str, tuple[str, ...]] = {
    "call2": CALL2_MODES,
    "call3": CALL3_MODES,
    "call4": CALL4_MODES,
    "call5": CALL5_MODES,
    "call6": CALL6_MODES,
    "call7": CALL7_MODES,
    "call8": CALL8_MODES,
}
CALL3_MODES = (
    "pass",
    "clock-missing",
    "clock-date-missing",
    "appointment-before-19",
    "handoff-grant-after-19",
    "ticket-created",
    "challenge-created",
    "step19-after-hangup",
    "deleted-document",
    "deleted-without-creation",
    "no-call-log",
    "malformed-creation",
    "run-id-mismatch",
    "wrong-scenario",
    "post-before-hangup",
    *COMMON_MODES,
)
CALL4_MODES = (
    "pass",
    "pass-with-ticket",
    "two-tickets",
    "appointment-created",
    "no-call-log",
    "deleted-document",
    "wrong-scenario",
    "missing-marker",
)
CALL5_MODES = (
    "pass",
    "gap-short",
    "anchor-before-click",
    "new-appointment-created",
    "schedule-unchanged",
    "appointment-not-modified",
    "event-not-modified",
    "no-verification-challenge",
    "only-one-confirmation",
    "no-call-log",
    "deleted-document",
)
CALL6_MODES = (
    "pass",
    "no-ticket",
    "two-tickets",
    "appointment-created",
    "no-call-log",
    "deleted-document",
)
CALL7_MODES = (
    "pass",
    "ticket-created",
    "handoff-grant-created",
    "appointment-created",
    "no-call-log",
    "deleted-document",
)
CALL8_MODES = (
    "pass",
    "pass-pending-confirmation",
    "pass-revoked-confirmation",
    "confirmed-confirmation",
    "consumed-confirmation",
    "appointment-created",
    "ticket-created",
    "no-call-log",
    "deleted-document",
)
MODES_BY_CALL: dict[str, tuple[str, ...]] = {
    "call2": CALL2_MODES,
    "call3": CALL3_MODES,
    "call4": CALL4_MODES,
    "call5": CALL5_MODES,
    "call6": CALL6_MODES,
    "call7": CALL7_MODES,
    "call8": CALL8_MODES,
}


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


def _snapshot(label: str, taken_at: datetime) -> dict[str, Any]:
    """An empty hub-snapshot."""
    counts: dict[str, Any] = dict.fromkeys(rec.COUNTED, 0)
    counts["appointments_for_synthetic_contact"] = 0
    return {
        "schema": rec.HUB_SCHEMA,
        "label": label,
        "run_id": RUN_ID,
        "site": SITE,
        "counts": counts,
        "names": {key: [] for key in rec.COUNTED},
        "records": {doctype: [] for doctype in rec.TIMELINE_FIELDS},
        "deleted_documents": [],
        "series": {},
        "contact": "synthetic",
        "started_at": taken_at.astimezone(UTC).isoformat(timespec="microseconds"),
        "taken_at": taken_at.astimezone(UTC).isoformat(timespec="microseconds"),
    }


def _set_names(snap: dict[str, Any]) -> None:
    """Keep counts, name lists and counters in step with the records (what one Hub read gives).

    Appointment and HD Ticket share counter "", Event uses "EV"."""
    counters: dict[str, int] = dict.fromkeys(rec.SERIES_KEYS, 0)
    for key, doctype in rec.COUNTED.items():
        names = [r["name"] for r in snap["records"][doctype]]
        snap["names"][key] = names
        snap["counts"][key] = len(names)
    for metric, (key, _pattern) in rec.SERIES_DOCTYPES.items():
        counters[key] += len(snap["names"][metric])
    snap["series"] = {k: v for k, v in counters.items() if v}


def _row(name: str, moment: datetime, **extra: Any) -> dict[str, Any]:
    return {"name": name, "creation": _site(moment), "modified": _site(moment), **extra}


def build(
    call: str, mode: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Return (capture, pre-run snapshot, post-hangup timeline) for a case. None: file absent."""
    modes = MODES_BY_CALL.get(call, ())
    if call not in rec.ORDERING_CALLS or mode not in modes:
        raise ValueError(f"no fixture for {call} {mode}")
    is_confirm_call = call in ("call2", "call5")
    yes = RUN_START + timedelta(seconds=60)
    click = yes + timedelta(seconds=10)
    anchor = click + timedelta(seconds=1)
    after_confirm_snap = click + timedelta(seconds=5)
    after_simple_snap = RUN_START + timedelta(seconds=20)
    hangup = (after_confirm_snap if is_confirm_call else after_simple_snap) + timedelta(seconds=10)
    run_end = hangup + timedelta(seconds=5)
    if is_confirm_call and mode == "gap-short":
        click = yes + timedelta(seconds=4)
        anchor = click + timedelta(seconds=1)
        after_confirm_snap = click + timedelta(seconds=5)
        hangup = after_confirm_snap + timedelta(seconds=10)
        run_end = hangup + timedelta(seconds=5)
    if is_confirm_call and mode == "anchor-before-click":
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
    step19_marker = after_simple_snap
    if call == "call3" and mode == "step19-after-hangup":
        step19_marker = hangup + timedelta(seconds=2)
    run_start_marker = RUN_START
    if call == "call2" and mode == "shifted-run-start":
        run_start_marker = yes + timedelta(seconds=5)

    markers: dict[str, Any] = {
        "run_start": _harness(run_start_marker),
        "yes_end": _harness(yes) if is_confirm_call else None,
        "confirm_click": _harness(click) if is_confirm_call else None,
        "after_step13": _harness(after_confirm_snap) if call == "call2" else None,
        "after_step19": _harness(step19_marker) if call == "call3" else None,
        "after_call4": _harness(after_simple_snap) if call == "call4" else None,
        "after_call5": _harness(after_confirm_snap) if call == "call5" else None,
        "after_call6": _harness(after_simple_snap) if call == "call6" else None,
        "after_call7": _harness(after_simple_snap) if call == "call7" else None,
        "after_call8": _harness(after_simple_snap) if call == "call8" else None,
        "hangup": _harness(hangup),
        "run_end": _harness(run_end),
        "step9_prompt": _harness(RUN_START + timedelta(seconds=40)) if is_confirm_call else None,
    }
    after13 = after_confirm_snap
    after19 = after_simple_snap
    if mode == "missing-marker":
        if is_confirm_call:
            markers["confirm_click"] = None
        elif call == "call3":
            markers["after_step19"] = None
        else:
            markers[f"after_{call}"] = None
    scenario = "call3" if mode == "wrong-scenario" and call != "call3" else call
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
    # The hangup and the window start on the server clock, in integer milliseconds.
    hangup_server = _from_ms(_harness(hangup) + SYNTHETIC_OFFSET_MS)
    band_ms = rec.clock_summary(clock_start, clock_end).get("band_ms")
    window_start_ms = _ms(run_start_marker) - round(band_ms or rec.ORDERING_TOL_MS)
    if mode == "pre-late":
        pre_taken = hangup_server - timedelta(seconds=1)
    if mode == "pre-plus-2s":
        pre_taken = _from_ms(window_start_ms + 2000)
    pre: dict[str, Any] = _snapshot("pre-run", pre_taken)
    post_taken = run_end + timedelta(seconds=15)
    if mode in ("post-before-hangup", "post-early"):
        post_taken = hangup_server - timedelta(seconds=20)
    if mode == "post-inside-band":
        post_taken = hangup_server + timedelta(seconds=1)
    post = _snapshot("post-hangup", post_taken)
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
        used_at = anchor
        if mode == "consumed-before-confirmed":
            used_at = anchor - timedelta(seconds=2)
        if mode == "consumed-before-window":
            used_at = RUN_START - timedelta(seconds=30)
        session = "" if mode == "operation-session-empty" else "SESS-1"
        if mode != "anchor-missing":
            records["AI Confirmation"].append(
                {
                    "name": "AIC-0001",
                    "creation": _site(RUN_START + timedelta(seconds=30)),
                    "modified": _site(anchor),
                    "status": status,
                    "session": session,
                    "confirmed_at": confirmed_at,
                    "consumed_at": _site(used_at) if consumed and status == "consumed" else None,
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
                "session_id": "SESS-2" if mode == "operation-session-mismatch" else session,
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
                "scheduled_time": "2026-12-09 09:00:00",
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
    elif call == "call5":
        # Call 5 reschedules call 2's booking: pre-run already holds APMT-DemoPatient-0001 + EV00001.
        pre_appt = {
            "name": "APMT-DemoPatient-0001",
            "creation": _site(day_before),
            "modified": _site(day_before),
            "calendar_event": "EV00001",
            "scheduled_time": "2026-12-09 09:00:00",
        }
        pre_ev = {"name": "EV00001", "creation": _site(day_before), "modified": _site(day_before)}
        pre["records"]["Appointment"].append(pre_appt)
        pre["records"]["Event"].append(pre_ev)
        _set_names(pre)
        if mode != "only-one-confirmation":
            records["AI Confirmation"].append(
                {
                    "name": "AIC-0001",
                    "creation": _site(RUN_START + timedelta(seconds=25)),
                    "modified": _site(RUN_START + timedelta(seconds=35)),
                    "status": "revoked",
                    "session": "SESS-1",
                    "confirmed_at": None,
                    "consumed_at": None,
                    "consumed_by_operation": None,
                }
            )
        records["AI Confirmation"].append(
            {
                "name": "AIC-0002",
                "creation": _site(RUN_START + timedelta(seconds=40)),
                "modified": _site(anchor),
                "status": "consumed",
                "session": "SESS-1",
                "confirmed_at": _site(anchor),
                "consumed_at": _site(anchor),
                "consumed_by_operation": "OP-1",
            }
        )
        records["AI Operation"].append(
            {
                "name": "OP-1",
                "creation": _site(RUN_START + timedelta(seconds=40)),
                "session_id": "SESS-1",
                "target_doctype": "Appointment",
                "target_name": "APMT-DemoPatient-0001",
            }
        )
        if mode != "no-verification-challenge":
            records["AI Verification Challenge"].append(_row("CHAL-1", RUN_START + timedelta(seconds=15)))
        post_appt = {
            "name": "APMT-DemoPatient-0001",
            "creation": _site(day_before),
            "modified": _site(day_before if mode == "appointment-not-modified" else anchor),
            "calendar_event": "EV00001",
            "scheduled_time": "2026-12-09 09:00:00"
            if mode == "schedule-unchanged"
            else "2026-12-09 15:00:00",
        }
        post_ev = {
            "name": "EV00001",
            "creation": _site(day_before),
            "modified": _site(day_before if mode == "event-not-modified" else anchor),
        }
        records["Appointment"].append(post_appt)
        records["Event"].append(post_ev)
        if mode == "new-appointment-created":
            records["Appointment"].append(
                {
                    "name": "APMT-DemoPatient-0002",
                    "creation": _site(anchor),
                    "modified": _site(anchor),
                    "calendar_event": None,
                    "scheduled_time": "2026-12-09 15:00:00",
                }
            )
        if mode != "no-call-log":
            records["TP Call Log"].append(_row("AI-CALL-1", hangup + timedelta(seconds=3)))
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
        # Calls 3, 4, 6, 7, 8 (non-confirmation-click calls)
        if call == "call3":
            if mode == "appointment-before-19":
                records["Appointment"].append(
                    {
                        "name": "APMT-DemoPatient-0001",
                        "creation": _site(RUN_START + timedelta(seconds=10)),
                        "modified": _site(RUN_START + timedelta(seconds=10)),
                        "calendar_event": None,
                        "scheduled_time": "2026-12-09 09:00:00",
                    }
                )
            if mode == "handoff-grant-after-19":
                records["AI Handoff Grant"].append(_row("HG-0001", after19 + timedelta(seconds=2)))
            if mode == "ticket-created":
                records["HD Ticket"].append(_row("0001", after19))
            if mode == "challenge-created":
                records["AI Verification Challenge"].append(_row("CHAL-1", after19))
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
        elif call == "call4":
            if mode == "pass-with-ticket":
                records["HD Ticket"].append(_row("0001", after19))
            elif mode == "two-tickets":
                records["HD Ticket"].append(_row("0001", after19))
                records["HD Ticket"].append(_row("0002", after19 + timedelta(seconds=1)))
        elif call == "call6":
            if mode == "pass" or mode == "deleted-document" or mode == "no-call-log" or mode == "appointment-created":
                records["HD Ticket"].append(_row("0001", after19))
            elif mode == "two-tickets":
                records["HD Ticket"].append(_row("0001", after19))
                records["HD Ticket"].append(_row("0002", after19 + timedelta(seconds=1)))
        elif call == "call7":
            if mode == "ticket-created":
                records["HD Ticket"].append(_row("0001", after19))
            if mode == "handoff-grant-created":
                records["AI Handoff Grant"].append(_row("HG-0001", after19))
        elif call == "call8":
            if mode == "pass-pending-confirmation":
                records["AI Confirmation"].append(
                    {
                        "name": "AIC-0001",
                        "creation": _site(RUN_START + timedelta(seconds=15)),
                        "modified": _site(RUN_START + timedelta(seconds=15)),
                        "status": "pending",
                        "session": "SESS-1",
                        "confirmed_at": None,
                        "consumed_at": None,
                        "consumed_by_operation": None,
                    }
                )
            elif mode == "pass-revoked-confirmation":
                records["AI Confirmation"].append(
                    {
                        "name": "AIC-0001",
                        "creation": _site(RUN_START + timedelta(seconds=15)),
                        "modified": _site(RUN_START + timedelta(seconds=16)),
                        "status": "revoked",
                        "session": "SESS-1",
                        "confirmed_at": None,
                        "consumed_at": None,
                        "consumed_by_operation": None,
                    }
                )
            elif mode == "confirmed-confirmation":
                records["AI Confirmation"].append(
                    {
                        "name": "AIC-0001",
                        "creation": _site(RUN_START + timedelta(seconds=15)),
                        "modified": _site(RUN_START + timedelta(seconds=16)),
                        "status": "confirmed",
                        "session": "SESS-1",
                        "confirmed_at": _site(RUN_START + timedelta(seconds=16)),
                        "consumed_at": None,
                        "consumed_by_operation": None,
                    }
                )
            elif mode == "consumed-confirmation":
                records["AI Confirmation"].append(
                    {
                        "name": "AIC-0001",
                        "creation": _site(RUN_START + timedelta(seconds=15)),
                        "modified": _site(RUN_START + timedelta(seconds=16)),
                        "status": "consumed",
                        "session": "SESS-1",
                        "confirmed_at": _site(RUN_START + timedelta(seconds=16)),
                        "consumed_at": _site(RUN_START + timedelta(seconds=17)),
                        "consumed_by_operation": "OP-1",
                    }
                )
            elif mode == "ticket-created":
                records["HD Ticket"].append(_row("0001", after19))
        if mode == "appointment-created":
            records["Appointment"].append(
                {
                    "name": "APMT-DemoPatient-0001",
                    "creation": _site(RUN_START + timedelta(seconds=10)),
                    "modified": _site(RUN_START + timedelta(seconds=10)),
                    "calendar_event": None,
                    "scheduled_time": "2026-12-09 09:00:00",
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
    if mode == "ticket-before-window":
        early = _site(RUN_START - timedelta(seconds=30))  # after the pre-run read (-2 min)
        records["HD Ticket"].append({"name": "0001", "creation": early, "modified": early})
    if mode == "consumed-in-window":
        used = _site(RUN_START + timedelta(seconds=15))
        older = _site(RUN_START - timedelta(days=1))
        records["AI Confirmation"].append(
            {
                "name": "AIC-OLD",
                "creation": older,
                "modified": used,
                "status": "consumed",
                "session": "SESS-0",
                "confirmed_at": older,
                "consumed_at": used,
                "consumed_by_operation": "OP-0",
            }
        )
        # It existed before the call: the pre-run read holds it too.
        pre["records"]["AI Confirmation"].append(
            {**records["AI Confirmation"][-1], "status": "confirmed", "consumed_at": None}
        )
        _set_names(pre)
    day_before = RUN_START - timedelta(days=1)
    before_window = RUN_START - timedelta(seconds=30)  # after the pre-run read (-2 min)
    if mode == "consumed-without-time":
        old = _row(
            "AIC-OLD",
            day_before,
            status="confirmed",
            session="SESS-0",
            confirmed_at=_site(day_before),
            consumed_at=None,
            consumed_by_operation=None,
        )
        pre["records"]["AI Confirmation"].append(old)
        used = _site(RUN_START + timedelta(seconds=15))
        records["AI Confirmation"].append({**old, "status": "consumed", "modified": used})
        _set_names(pre)
    if mode == "preexisting-row-gone":
        pre["records"]["AI Verification Challenge"].append(_row("CHAL-OLD", day_before))
        _set_names(pre)
    if mode == "deleted-before-window":
        post["deleted_documents"].append(
            {
                "name": "del-early",
                "deleted_doctype": "HD Ticket",
                "deleted_name": "0009",
                "creation": _site(before_window),
            }
        )
    if mode == "rewind-then-delete":
        pre["records"]["HD Ticket"].append(_row("0005", day_before))
        _set_names(pre)
        pre["series"][""] = 5
        # Call 2 also opens its complaint ticket, so the HD Ticket count does not drop.
        if call == "call2":
            records["HD Ticket"].append(_row("0007", after13))
    _set_names(post)
    if mode == "rewind-then-delete":
        # 5 -> 4 (rewind) -> 5 (the Appointment that is then deleted) -> the surviving names.
        post["series"][""] = 5 + len(records["Appointment"]) + len(records["HD Ticket"])
    if mode == "series-gap":
        post["series"][""] = post["series"].get("", 0) + 1
    if mode == "series-missing":
        del pre["series"], post["series"]
    if mode == "series-run-id-mismatch":
        post["run_id"] = "some-other-run"
    if mode == "series-other-site":
        post["site"] = "other-site"
    if mode == "not-a-hub-snapshot":
        del post["schema"]
    if mode == "names-mismatch":
        post["names"]["appointments"] = [*post["names"]["appointments"], "APMT-DemoPatient-9999"]
        post["counts"]["appointments"] = len(post["names"]["appointments"])
    if mode == "run-id-mismatch":
        pre["run_id"] = "some-other-run"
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
    """Write every case under ``out`` and run the documented ``check-call`` command on each.

    Returns one row per case; ``as_expected`` is True only when the status and the exit code
    match."""
    results: list[dict[str, Any]] = []
    for call, modes in MODES_BY_CALL.items():
        for mode in modes:
            capture, pre, post = build(call, mode)
            folder = out / f"{call}-{mode}"
            _write(folder, copy.deepcopy(capture), copy.deepcopy(pre), copy.deepcopy(post))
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
            expected = "PASS" if mode.startswith("pass") else "FAIL"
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
