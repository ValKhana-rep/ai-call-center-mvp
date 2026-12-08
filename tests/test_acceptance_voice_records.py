"""Record checks for the voice harness (Phase 1): offline, no site, no credentials.

Every input is a made-up hub-snapshot. The tests cover the UTC to site-clock window conversion,
post-hoc rules for call 1, snapshot rule checks, the session lookup, and attributed versus
unattributed passes.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import acc_voice_ordering_dryrun as dryrun
import acc_voice_records
from acc_client import AcceptanceClient
from acc_config import Credential
from acc_voice_records import (
    EXIT_FAIL,
    EXIT_PASS,
    EXIT_UNATTRIBUTED,
    POSTHOC_CALL_LOG_CREATED_CALL1,
    POSTHOC_NO_CREATE_CALL1,
    POSTHOC_NO_EDIT_CALL1,
    collect_posthoc_counts,
    evaluate_check,
    evaluate_posthoc,
    main,
    parse_expect,
    resolve_session,
    utc_to_site_clock,
)

READBACK = Credential("readback", "k-test", "s-test")
# Documented example (RECORD-CHECKS-AND-CLEANUP.md): 2026-12-08T01:49:41Z is 20:49:41 site clock.
WINDOW_START_UTC = "2026-12-08T01:44:00Z"
WINDOW_END_UTC = "2026-12-08T01:56:00Z"
CALL_LOG = "AI-CALL-6f1c2a9e"
INSIDE = "2026-12-07 20:50:00.000000"  # site clock, inside the window
BEFORE = "2026-12-07 20:00:00.000000"


def _hub(**rows: list[dict[str, Any]]) -> dict[str, Any]:
    """A hub-snapshot taken after the window. Keys are metric names or `sessions`/`operations`."""
    snap = dryrun._snapshot("post-hangup", datetime(2026, 12, 8, 2, 0, tzinfo=UTC))
    doctypes = {
        **acc_voice_records.COUNTED,
        "sessions": "AI Session",
        "operations": "AI Operation",
    }
    for key, listed in rows.items():
        snap["records"][doctypes[key]] = listed
    dryrun._set_names(snap)
    return snap


def _row(name: str, creation: str = INSIDE, modified: str | None = None) -> dict[str, Any]:
    return {"name": name, "creation": creation, "modified": modified or creation}


def _clean_counts(call_log: str = CALL_LOG) -> dict[str, Any]:
    created = dict.fromkeys(POSTHOC_NO_CREATE_CALL1, 0)
    created["TP Call Log"] = POSTHOC_CALL_LOG_CREATED_CALL1
    edited = dict.fromkeys(POSTHOC_NO_EDIT_CALL1, 0)
    return {
        "created_in_window": created,
        "created_names": {"TP Call Log": [call_log]},
        "edited_existing_in_window": edited,
    }


def _failing(report: dict[str, Any]) -> list[str]:
    return [r["rule"] for r in report["results"] if not r["ok"]]


# ---- post-hoc rules ----------------------------------------------------------------------------


def test_clean_call1_window_is_unattributed_without_an_expected_name() -> None:
    report = evaluate_posthoc(_clean_counts(), "call1")
    assert report["status"] == "PASS-UNATTRIBUTED"
    assert all(r["ok"] for r in report["results"])
    assert report["created_names"] == {"TP Call Log": [CALL_LOG]}


def test_clean_call1_window_is_attributed_when_the_expected_name_matches() -> None:
    report = evaluate_posthoc(_clean_counts(), "call1", expect_call_log=CALL_LOG)
    assert report["status"] == "PASS"


def test_call_log_with_a_different_name_fails_attribution() -> None:
    report = evaluate_posthoc(_clean_counts("AI-CALL-other"), "call1", expect_call_log=CALL_LOG)
    assert report["status"] == "FAIL"
    assert report["attribution"] == "created TP Call Log does not match the expected name"


def test_names_that_disagree_with_the_count_fail() -> None:
    counts = _clean_counts()
    counts["created_names"]["TP Call Log"] = []
    report = evaluate_posthoc(counts, "call1")
    assert report["status"] == "FAIL"
    assert "created in window: TP Call Log names match count" in _failing(report)


@pytest.mark.parametrize("doctype", POSTHOC_NO_CREATE_CALL1)
def test_any_creation_of_a_mutable_doctype_fails(doctype: str) -> None:
    counts = _clean_counts()
    counts["created_in_window"][doctype] = 1
    report = evaluate_posthoc(counts, "call1", expect_call_log=CALL_LOG)
    assert report["status"] == "FAIL"
    assert _failing(report) == [f"created in window: {doctype}"]


def test_missing_call_log_fails() -> None:
    counts = _clean_counts()
    counts["created_in_window"]["TP Call Log"] = 0
    counts["created_names"]["TP Call Log"] = []
    report = evaluate_posthoc(counts, "call1")
    assert report["status"] == "FAIL"
    assert "created in window: TP Call Log" in _failing(report)


def test_two_call_logs_fail_because_only_one_call_ran() -> None:
    counts = _clean_counts()
    counts["created_in_window"]["TP Call Log"] = 2
    assert evaluate_posthoc(counts, "call1")["status"] == "FAIL"


def test_edit_to_pre_existing_ticket_fails() -> None:
    counts = _clean_counts()
    counts["edited_existing_in_window"]["HD Ticket"] = 1
    report = evaluate_posthoc(counts, "call1")
    assert report["status"] == "FAIL"
    assert _failing(report) == ["edited existing in window: HD Ticket"]


def test_collect_counts_creations_and_edits_inside_the_window() -> None:
    snap = _hub(
        call_logs=[_row(CALL_LOG), _row("AI-CALL-old", BEFORE)],
        hd_tickets=[_row("0001", BEFORE, INSIDE), _row("0002", INSIDE)],
    )
    counts = collect_posthoc_counts(snap, WINDOW_START_UTC, WINDOW_END_UTC)
    assert counts["window_site_clock"] == {
        "start": "2026-12-07 20:44:00",
        "end": "2026-12-07 20:56:00",
    }
    assert counts["created_in_window"]["TP Call Log"] == 1
    assert counts["created_names"] == {"TP Call Log": [CALL_LOG]}
    assert counts["created_in_window"]["HD Ticket"] == 1
    # Pre-existing means created before the window, so a creation is not also an edit.
    assert counts["edited_existing_in_window"]["HD Ticket"] == 1


def test_collect_refuses_a_snapshot_taken_before_the_window_end_or_not_from_the_hub() -> None:
    at = "2026-12-08T01:50:00+00:00"
    early = {**_hub(), "started_at": at, "taken_at": at}
    with pytest.raises(ValueError, match="before the window end"):
        collect_posthoc_counts(early, WINDOW_START_UTC, WINDOW_END_UTC)
    http_era = {k: v for k, v in _hub().items() if k != "schema"}
    with pytest.raises(ValueError, match="not a hub-snapshot"):
        collect_posthoc_counts(http_era, WINDOW_START_UTC, WINDOW_END_UTC)


# ---- window conversion -------------------------------------------------------------------------


def test_documented_utc_example_converts_to_the_site_clock() -> None:
    assert utc_to_site_clock("2026-12-08T01:49:41Z") == "2026-12-07 20:49:41"


def test_conversion_is_fixed_offset_and_keeps_the_date_when_inside_the_day() -> None:
    assert utc_to_site_clock("2026-12-08T17:00:00Z") == "2026-12-08 12:00:00"


@pytest.mark.parametrize(
    "value",
    [
        "2026-12-08 01:44:00",  # naive, site-clock style
        "2026-12-08T01:44:00",  # naive ISO
        "2026-12-08T01:44:00+00:00",  # offset, not Z
        "2026-12-08T01:44:00z",  # lower-case z
        "08/12/2026 01:44:00Z",
        "2026-12-08T01:44Z",
        "",
        "2026-12-08T01:44:00Z ",
    ],
)
def test_naive_or_ambiguous_window_timestamps_are_refused(value: str) -> None:
    with pytest.raises(ValueError):
        utc_to_site_clock(value)


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2026-02-30T01:44:00Z", "2026-03-01T01:44:00Z"),
        (WINDOW_START_UTC, "2026-02-30T01:56:00Z"),
        ("2026-12-08T25:00:00Z", WINDOW_END_UTC),
    ],
)
def test_impossible_calendar_timestamp_is_rejected(start: str, end: str) -> None:
    with pytest.raises(ValueError):
        collect_posthoc_counts(_hub(), start, end)


@pytest.mark.parametrize("end", [WINDOW_START_UTC, "2026-12-08T01:00:00Z"])
def test_zero_width_or_inverted_window_is_rejected(end: str) -> None:
    with pytest.raises(ValueError, match="earlier than"):
        collect_posthoc_counts(_hub(), WINDOW_START_UTC, end)


# ---- postcheck command -------------------------------------------------------------------------


def _postcheck(
    tmp_path: Path, snap: dict[str, Any] | None, *extra: str, start: str = WINDOW_START_UTC
) -> tuple[int, dict[str, Any]]:
    path = tmp_path / "snap.json"
    if snap is not None:
        path.write_text(json.dumps(snap), encoding="utf-8")
    argv = ["postcheck", "--run-dir", str(tmp_path), "--call", "call1", "--snapshot", str(path)]
    argv += ["--window-start", start, "--window-end", WINDOW_END_UTC, *extra]
    code = main(argv)
    report = json.loads((tmp_path / "records-postcheck.json").read_text(encoding="utf-8"))
    return code, report


def test_postcheck_writes_attributed_pass_and_exits_zero(tmp_path: Path) -> None:
    code, report = _postcheck(
        tmp_path, _hub(call_logs=[_row(CALL_LOG)]), "--expect-call-log", CALL_LOG
    )
    assert code == EXIT_PASS
    assert report["status"] == "PASS"
    assert report["window"] == {"start_utc": WINDOW_START_UTC, "end_utc": WINDOW_END_UTC}
    assert report["created_names"] == {"TP Call Log": [CALL_LOG]}


def test_postcheck_without_expected_name_is_unattributed_and_not_exit_zero(tmp_path: Path) -> None:
    code, report = _postcheck(tmp_path, _hub(call_logs=[_row(CALL_LOG)]))
    assert report["status"] == "PASS-UNATTRIBUTED"
    assert code == EXIT_UNATTRIBUTED


def test_postcheck_fails_closed_on_a_missing_snapshot_or_a_naive_window(tmp_path: Path) -> None:
    code, report = _postcheck(tmp_path, None)
    assert code == EXIT_FAIL
    assert report == {"call": "call1", "status": "FAIL", "error": "ValueError"}
    code, report = _postcheck(
        tmp_path, _hub(call_logs=[_row(CALL_LOG)]), start="2026-12-08 01:44:00"
    )
    assert code == EXIT_FAIL and report["status"] == "FAIL"


@pytest.mark.parametrize("command", ["snapshot", "timeline", "series-snapshot"])
def test_the_http_and_split_read_commands_are_gone(command: str) -> None:
    with pytest.raises(SystemExit) as exc:
        main([command, "--label", "pre-run", "--out", "x.json"])
    assert exc.value.code == 2


# ---- snapshot checks and attribution -----------------------------------------------------------


def _snap(counts: dict[str, int], names: dict[str, list[str]] | None = None) -> dict[str, Any]:
    base = dict.fromkeys(COUNTED_KEYS, 0)
    base["appointments_for_synthetic_contact"] = 0
    base.update(counts)
    out: dict[str, Any] = {"counts": base}
    if names is not None:
        out["names"] = names
    return out


COUNTED_KEYS = (
    "appointments",
    "events",
    "ai_confirmations",
    "hd_tickets",
    "call_logs",
    "handoff_grants",
    "verification_challenges",
)
CALL2_BOOKING = "APPT-0001"
CALL2_EVENT = "EV-0001"


def _call2_snaps(with_names: bool = True) -> dict[str, dict[str, Any]]:
    def names(**kw: list[str]) -> dict[str, list[str]] | None:
        if not with_names:
            return None
        base: dict[str, list[str]] = {k: [] for k in COUNTED_KEYS}
        base.update(kw)
        return base

    pre = _snap({}, names())
    s9 = _snap({}, names())
    s13 = _snap(
        {"appointments": 1, "events": 1}, names(appointments=[CALL2_BOOKING], events=[CALL2_EVENT])
    )
    post = _snap(
        {"appointments": 1, "events": 1, "call_logs": 1},
        names(appointments=[CALL2_BOOKING], events=[CALL2_EVENT], call_logs=[CALL_LOG]),
    )
    snaps = {
        "pre-run": pre,
        "after-step9-before-confirm": s9,
        "after-step13": s13,
        "post-hangup": post,
    }
    for snap in snaps.values():
        snap["counts"]["appointments_for_synthetic_contact"] = 0
    return snaps


def test_call2_unattributed_positive_rules_report_pass_unattributed() -> None:
    report = evaluate_check("call2", _call2_snaps(), {})
    assert report["status"] == "PASS-UNATTRIBUTED"
    unattributed = [r for r in report["results"] if r.get("attribution") == "unattributed"]
    assert {r["rule"] for r in unattributed} == {
        "pre-run->after-step13 appointments",
        "pre-run->after-step13 events",
        "pre-run->post-hangup call_logs",
    }


def test_call2_attributed_positive_rules_pass_on_exact_names() -> None:
    expect = {"appointments": CALL2_BOOKING, "events": CALL2_EVENT, "call_logs": CALL_LOG}
    assert evaluate_check("call2", _call2_snaps(), expect)["status"] == "PASS"


def test_call2_wrong_appointment_name_fails_attribution() -> None:
    report = evaluate_check(
        "call2",
        _call2_snaps(),
        {"appointments": "APPT-9999", "events": CALL2_EVENT, "call_logs": CALL_LOG},
    )
    assert report["status"] == "FAIL"
    assert [r["rule"] for r in report["results"] if r.get("attribution") == "mismatch"] == [
        "pre-run->after-step13 appointments"
    ]


def test_expected_name_without_snapshot_names_fails_closed() -> None:
    report = evaluate_check(
        "call2",
        _call2_snaps(with_names=False),
        {"appointments": CALL2_BOOKING, "events": CALL2_EVENT, "call_logs": CALL_LOG},
    )
    assert report["status"] == "FAIL"


def test_missing_snapshot_is_a_failure_not_a_skip() -> None:
    snaps = _call2_snaps()
    del snaps["post-hangup"]
    assert evaluate_check("call2", snaps, {})["status"] == "FAIL"


def test_names_that_disagree_with_counts_fail_consistency() -> None:
    snaps = _call2_snaps()
    snaps["after-step13"]["names"]["appointments"] = []
    assert evaluate_check("call2", snaps, {})["status"] == "FAIL"


def test_expect_for_a_metric_with_no_positive_rule_is_refused() -> None:
    with pytest.raises(ValueError, match="no positive rule"):
        evaluate_check("call2", _call2_snaps(), {"hd_tickets": "HD-1"})


def test_parse_expect_accepts_known_metrics_only() -> None:
    assert parse_expect(["call_logs=AI-CALL-1"], set(acc_voice_records.COUNTED)) == {
        "call_logs": "AI-CALL-1"
    }
    with pytest.raises(ValueError):
        parse_expect(["nope=AI-CALL-1"], set(acc_voice_records.COUNTED))
    with pytest.raises(ValueError):
        parse_expect(["call_logs=AI/CALL-1"], set(acc_voice_records.COUNTED))


# ---- client: name listings never truncate silently --------------------------------------------


def test_list_names_refuses_a_truncated_listing() -> None:
    def transport(request: Any, timeout: float) -> tuple[int, str]:
        rows = [{"name": f"AI-CALL-{i}"} for i in range(1000)]
        return 200, json.dumps({"message": rows})

    client = AcceptanceClient("http://127.0.0.1:1", transport=transport)
    with pytest.raises(RuntimeError, match="page limit"):
        client.list_names("TP Call Log", [], READBACK)


def test_list_names_returns_names_for_a_short_listing() -> None:
    def transport(request: Any, timeout: float) -> tuple[int, str]:
        return 200, json.dumps({"message": [{"name": CALL_LOG}]})

    client = AcceptanceClient("http://127.0.0.1:1", transport=transport)
    assert client.list_names("TP Call Log", [], READBACK) == [CALL_LOG]


# ---- name sets and unusable snapshots -----------------------------------


def test_zero_creation_rule_fails_when_a_record_is_replaced_with_the_same_count() -> None:
    snaps = {
        "pre-run": _snap({}, {**_empty_names(), "appointments": ["APPT-A"]}),
        "after-step2": _snap({}, {**_empty_names(), "appointments": ["APPT-B"]}),
        "post-hangup": _snap({}, {**_empty_names(), "appointments": ["APPT-B"]}),
    }
    for label in snaps:
        snaps[label]["counts"]["appointments"] = 1
    report = evaluate_check("call1", snaps, {})
    assert report["status"] == "FAIL"
    failing = _failing(report)
    assert "pre-run->after-step2 appointments names unchanged" in failing
    # The count alone is equal, so only the name-set rule fails.
    assert "pre-run->after-step2 appointments" not in failing


def _empty_names() -> dict[str, list[str]]:
    return {k: [] for k in COUNTED_KEYS}


@pytest.mark.parametrize("names", [None, [], "APPT-A", {"appointments": "APPT-A"}])
def test_snapshot_without_usable_names_fails_with_a_clear_report_not_an_exception(
    names: Any,
) -> None:
    snaps = {
        "pre-run": {"counts": _snap({})["counts"], "names": names},
        "after-step2": {"counts": _snap({})["counts"], "names": names},
        "post-hangup": {"counts": _snap({})["counts"], "names": names},
    }
    report = evaluate_check("call1", snaps, {})
    assert report["status"] == "FAIL"
    assert any(r.get("reason") for r in report["results"] if not r["ok"])


@pytest.mark.parametrize("entry", [None, {}, "", 7])
@pytest.mark.parametrize(
    ("call", "labels", "expect"),
    [
        ("call1", ("pre-run", "after-step2", "post-hangup"), {}),
        ("call2", ("pre-run", "after-step13", "post-hangup"), {"appointments": CALL2_BOOKING}),
    ],
)
def test_malformed_name_entries_in_either_snapshot_fail_clearly_never_pass_or_raise(
    entry: Any, call: str, labels: tuple[str, ...], expect: dict[str, str]
) -> None:
    # A malformed entry in a name list (null, {}, "", a number) in the snapshots the rule reads.
    bad = {**_empty_names(), "appointments": [entry]}
    snaps = {label: _snap({"appointments": 1}, bad) for label in labels}
    report = evaluate_check(call, snaps, expect)
    assert report["status"] == "FAIL"
    usable = [r for r in report["results"] if r["rule"].endswith("snapshot usable")]
    assert {r["rule"] for r in usable} == {f"{label} snapshot usable" for label in labels}
    assert all(not r["ok"] and "not a non-empty string" in r["reason"] for r in usable)


def test_snapshot_file_that_is_not_an_object_fails_the_check_and_writes_a_report(
    tmp_path: Path,
) -> None:
    snap_dir = tmp_path / "record-snapshots"
    snap_dir.mkdir()
    (snap_dir / "pre-run.json").write_text("[1, 2, 3]", encoding="utf-8")
    (snap_dir / "after-step2.json").write_text("not json", encoding="utf-8")
    (snap_dir / "post-hangup.json").write_text(
        json.dumps(_snap({}, _empty_names())), encoding="utf-8"
    )
    assert main(["check", "--run-dir", str(tmp_path), "--call", "call1"]) == EXIT_FAIL
    report = json.loads((tmp_path / "records-check.json").read_text(encoding="utf-8"))
    assert report["status"] == "FAIL"


def test_check_refuses_files_that_did_not_come_from_hub_snapshot(tmp_path: Path) -> None:
    """An HTTP-era file lists no HD Ticket for the read-back user, so it is never trusted."""
    snap_dir = tmp_path / "record-snapshots"
    snap_dir.mkdir()
    snaps = {label: _snap({}, _empty_names()) for label in ("pre-run", "after-step2")}
    snaps["post-hangup"] = _snap({"call_logs": 1}, {**_empty_names(), "call_logs": [CALL_LOG]})
    argv = ["check", "--run-dir", str(tmp_path), "--call", "call1"]
    argv += ["--expect", f"call_logs={CALL_LOG}"]
    for schema, code in ((None, EXIT_FAIL), (acc_voice_records.HUB_SCHEMA, EXIT_PASS)):
        for label, snap in snaps.items():
            data = {**snap, "schema": schema} if schema else snap
            (snap_dir / f"{label}.json").write_text(json.dumps(data), encoding="utf-8")
        assert main(argv) == code


def test_snapshot_without_a_counts_object_fails_the_check(tmp_path: Path) -> None:
    snap_dir = tmp_path / "record-snapshots"
    snap_dir.mkdir()
    for label in ("pre-run", "after-step2", "post-hangup"):
        (snap_dir / f"{label}.json").write_text(
            json.dumps({"names": _empty_names()}), encoding="utf-8"
        )
    assert main(["check", "--run-dir", str(tmp_path), "--call", "call1"]) == EXIT_FAIL


# ---- resolve-session: room -> AI Session -> AI Operations --------------------------------------

ROOM = "acc-p1-c2-20261208t014941z"
SESSION = "a1b2c3d4e5"


def _session_snap(
    sessions: list[str] | None = None,
    operations: list[dict[str, Any]] | None = None,
    appointments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return _hub(
        sessions=[
            {**_row(name), "external_session_ref": ROOM}
            for name in ([SESSION] if sessions is None else sessions)
        ]
        + [{**_row("other-session"), "external_session_ref": "another-room"}],
        operations=[
            {**_row(op["name"]), "session_id": SESSION, **op}
            for op in (
                [{"name": "OP-1", "target_doctype": "Appointment", "target_name": "APPT-0001"}]
                if operations is None
                else operations
            )
        ]
        + [{**_row("OP-ELSE"), "session_id": "other-session"}],
        appointments=[{**_row("APPT-0001"), "calendar_event": "EV-0001"}]
        if appointments is None
        else appointments,
    )


def test_resolve_session_maps_the_room_to_its_session_and_operations() -> None:
    assert resolve_session(_session_snap(), ROOM) == {
        "room": ROOM,
        "session": SESSION,
        "operations": [
            {
                "name": "OP-1",
                "target_doctype": "Appointment",
                "target_name": "APPT-0001",
                "calendar_event": "EV-0001",
            }
        ],
    }


@pytest.mark.parametrize(
    "operation,appointments",
    [
        ({"target_doctype": "HD Ticket", "target_name": "HD-1"}, None),
        ({"target_doctype": "Appointment"}, None),
        ({}, None),
        ({"target_doctype": "Appointment", "target_name": "APPT-0001"}, []),
        ({"target_doctype": "Appointment", "target_name": "APPT-0001"}, [_row("APPT-0001")]),
    ],
)
def test_resolve_session_links_no_event_without_a_linked_appointment(
    operation: dict[str, Any], appointments: list[dict[str, Any]] | None
) -> None:
    snap = _session_snap(operations=[{"name": "OP-2", **operation}], appointments=appointments)
    assert resolve_session(snap, ROOM)["operations"] == [
        {
            "name": "OP-2",
            "target_doctype": operation.get("target_doctype"),
            "target_name": operation.get("target_name"),
            "calendar_event": None,
        }
    ]


@pytest.mark.parametrize("sessions", [[], ["S1", "S2"]])
def test_resolve_session_refuses_zero_or_several_sessions(sessions: list[str]) -> None:
    with pytest.raises(ValueError, match="exactly one"):
        resolve_session(_session_snap(sessions=sessions), ROOM)


@pytest.mark.parametrize("room", ["", "room with spaces", "x" * 141, "../etc"])
def test_resolve_session_refuses_a_bad_room_name(room: str) -> None:
    with pytest.raises(ValueError, match="record-safe"):
        resolve_session(_session_snap(), room)


def test_resolve_session_command_writes_on_pass_and_nothing_on_failure(tmp_path: Path) -> None:
    snap = tmp_path / "post-hangup.json"
    snap.write_text(json.dumps(_session_snap()), encoding="utf-8")
    out = tmp_path / "session-lookup.json"
    argv = ["resolve-session", "--snapshot", str(snap), "--out", str(out), "--room"]
    assert main([*argv, "no-such-room"]) == EXIT_FAIL
    assert not out.exists()
    assert main([*argv, ROOM]) == EXIT_PASS
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["status"] == "PASS" and data["session"] == SESSION
