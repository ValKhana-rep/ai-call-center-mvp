"""X-10 post-call Hub-side ordering proof: clock offset, ordering rules, hub-snapshot, dry run.

No network: every database read is a stub. The clock is rebuilt from raw Date headers and
timestamps, so
these tests pass raw evidence (not harness offsets). The fixture folder holds captures written by
the
Node dry run (agent/tests/voice/harness/ordering-dry-run.mjs), so the JS and Python sides share a
schema."""

from __future__ import annotations

import copy
import json
import re
import subprocess
from datetime import UTC, datetime, timedelta
from email.utils import formatdate
from pathlib import Path
from typing import Any

import pytest

import acc_voice_ordering_dryrun as dryrun
import acc_voice_records as rec

CLOCK_RULE = (
    "site clock offset recomputed from the raw Date headers (no drift, round trip within cap)"
)
FIXTURES = Path(__file__).parent / "fixtures" / "voice_ordering"
BASE_MS = 1_800_000_000_000  # a whole second: the Date header of a raw sample is exact at this base


def _sample(offset_ms: int, rtt: int = 80, phase: str = "start") -> dict[str, Any]:
    """A raw clock sample (what the harness records) for a site offset_ms ahead of the harness.

    The harness mid-point is placed so the Date header's whole second has its centre at exactly
    harness + offset, so the recomputed offset equals offset_ms."""
    mid = BASE_MS + 500 - offset_ms
    return {
        "phase": phase,
        "t_send_ms": mid - rtt // 2,
        "t_recv_ms": mid - rtt // 2 + rtt,
        "date_header": formatdate(BASE_MS / 1000, usegmt=True),
        "rtt_ms": rtt,
        "offset_ms": offset_ms + 987,  # a harness value the checker must never trust
        "uncertainty_ms": 500 + rtt // 2,
    }


# ---- clock: recomputed from the raw evidence (never the harness's own numbers) -----


def test_clock_ok_is_recomputed_from_the_raw_date_headers() -> None:
    out = rec.clock_summary(_sample(1000), _sample(1400, phase="end"))
    assert out["status"] == "OK"
    assert out["offset_ms"] == 1200
    assert out["drift_ms"] == 400
    assert out["band_ms"] == 3000  # max(T, uncertainty 540 + drift 400)


def test_the_harness_offset_field_is_never_read() -> None:
    start = _sample(1000)
    end = _sample(1400, phase="end")
    start["offset_ms"] = -50_000  # a lying harness value
    out = rec.clock_summary(start, end)
    assert out["status"] == "OK" and out["offset_ms"] == 1200


def test_clock_drift_of_exactly_the_tolerance_is_ok_and_one_more_is_drift() -> None:
    assert rec.clock_summary(_sample(0), _sample(3000, phase="end"))["status"] == "OK"
    assert rec.clock_summary(_sample(0), _sample(3001, phase="end"))["status"] == "DRIFT"


def test_band_grows_with_drift_and_uses_the_worst_sample_never_an_average() -> None:
    out = rec.clock_summary(_sample(0, rtt=900), _sample(2500, phase="end"))
    assert out["status"] == "OK"
    assert out["uncertainty_ms"] == 500 + 450  # the worse of the two samples
    assert out["band_ms"] == 950 + 2500  # uncertainty + drift, above T
    assert rec.clock_summary(_sample(0), _sample(0, phase="end"))["band_ms"] == 3000


@pytest.mark.parametrize(
    "start,end",
    [
        (None, _sample(0, phase="end")),
        (_sample(0), None),
        ({"phase": "start", "error": "clock request failed"}, _sample(0, phase="end")),
        (
            {k: v for k, v in _sample(0).items() if k != "date_header"},
            _sample(0, phase="end"),
        ),  # raw Date header removed
        ({**_sample(0), "date_header": None}, _sample(0, phase="end")),
        ({**_sample(0), "date_header": "Tomorrow at noon"}, _sample(0, phase="end")),
        ({**_sample(0), "date_header": "Tue, 08 Dec 2026 12:00:00 -0000"}, _sample(0, phase="end")),
        ({k: v for k, v in _sample(0).items() if k != "t_send_ms"}, _sample(0, phase="end")),
        ("not a sample", _sample(0, phase="end")),
    ],
)
def test_clock_missing_or_unusable_raw_evidence_is_never_ok(start: Any, end: Any) -> None:
    assert rec.clock_summary(start, end)["status"] == "MISSING"


def test_round_trip_above_the_cap_is_unreliable_and_at_the_cap_is_usable() -> None:
    assert (
        rec.clock_summary(_sample(0, rtt=1001), _sample(0, phase="end"))["status"] == "UNRELIABLE"
    )
    assert (
        rec.clock_summary(_sample(0), _sample(0, rtt=1001, phase="end"))["status"] == "UNRELIABLE"
    )
    assert (
        rec.clock_summary(_sample(0, rtt=1000), _sample(0, rtt=1000, phase="end"))["status"] == "OK"
    )


def test_sols_clock_case_two_three_second_round_trips_with_drift_fails() -> None:
    """Two 3 s round trips, asymmetric delays and a 3 s drift: the proof cannot be established."""
    start = _sample(0, rtt=3000)
    end = _sample(3000, rtt=3000, phase="end")
    assert rec.clock_summary(start, end)["status"] == "UNRELIABLE"


def test_harness_against_server_inside_the_band_is_inconclusive() -> None:
    assert rec.order_of(10_000, 10_000 + 3000, same_clock=False) == "inconclusive"  # exactly T
    assert rec.order_of(10_000 + 3001, 10_000, same_clock=False) == "after"
    assert rec.order_of(10_000, 10_000 + 3001, same_clock=False) == "before"
    assert rec.order_of(10_000, 10_000 + 3400, same_clock=False, band_ms=3450) == "inconclusive"


def test_two_server_times_are_compared_exactly_with_a_same_second_tie() -> None:
    assert rec.order_of(5000, 5000, same_clock=True) == "same"
    assert rec.order_of(5001, 5000, same_clock=True) == "after"
    assert rec.order_of(4999, 5000, same_clock=True) == "before"


def test_site_clock_is_read_as_america_jamaica_with_no_daylight_saving() -> None:
    # 09:00 in Jamaica (UTC-5 all year) is 14:00 UTC.
    assert rec.site_text_to_utc_ms("2026-12-09 09:00:00") == rec.utc_text_to_ms(
        "2026-12-09T14:00:00+00:00"
    )
    assert rec.site_text_to_utc_ms("2026-07-09 09:00:00") == rec.utc_text_to_ms(
        "2026-07-09T14:00:00+00:00"
    ), "no DST in summer"
    assert (
        rec.site_text_to_utc_ms("2026-12-09 09:00:00.250000")
        == rec.utc_text_to_ms("2026-12-09T14:00:00+00:00") + 250
    )


def test_time_parsers_refuse_the_wrong_kind_of_timestamp() -> None:
    with pytest.raises(ValueError):
        rec.site_text_to_utc_ms(
            "2026-12-09T09:00:00+00:00"
        )  # has an offset: not a naive site clock value
    with pytest.raises(ValueError):
        rec.utc_text_to_ms("2026-12-09T14:00:00")  # naive: no offset
    with pytest.raises(ValueError):
        rec.site_text_to_utc_ms(None)


# ---- the proof on synthetic fixtures (the dry run, through the real CLI path) ------------------


def _write_case(tmp_path: Path, call: str, mode: str) -> Path:
    capture, pre, post = dryrun.build(call, mode)
    folder = tmp_path / f"{call}-{mode}"
    dryrun._write(folder, copy.deepcopy(capture), copy.deepcopy(pre), copy.deepcopy(post))
    return folder


def _check(
    folder: Path, call: str, *, dry_run: bool = True, expect: list[str] | None = None
) -> int:
    argv = ["check-call", "--run-dir", str(folder), "--call", call, "--run-id", dryrun.RUN_ID]
    if dry_run:
        argv.append("--dry-run")
    for item in dryrun.EXPECT[call] if expect is None else expect:
        argv += ["--expect", item]
    return rec.main(argv)


def _report(folder: Path, name: str = "records-check-call.json") -> dict[str, Any]:
    data: dict[str, Any] = json.loads((folder / name).read_text(encoding="utf-8"))
    return data


def test_the_dry_run_has_every_case_and_each_is_as_expected(tmp_path: Path) -> None:
    results = dryrun.run(tmp_path)
    assert len(results) == sum(len(modes) for modes in dryrun.MODES_BY_CALL.values())
    assert all(r["as_expected"] for r in results), [r for r in results if not r["as_expected"]]
    for call, modes in dryrun.MODES_BY_CALL.items():
        assert {r["mode"] for r in results if r["call"] == call} == set(modes)


def test_the_pass_case_is_proved_by_the_consumed_server_anchor(tmp_path: Path) -> None:
    dryrun.run(tmp_path)
    for name in ("records-ordering.json", "records-check-call.json"):
        assert _report(tmp_path / "call2-pass", name)["status"] == "PASS"
    assert _report(tmp_path / "call2-pass", "records-ordering.json")["anchor"] == "server"


def test_the_harness_only_fallback_cannot_pass_a_booking_inside_the_band(tmp_path: Path) -> None:
    """A booking written about the click time, with no server anchor, is inconclusive: it fails."""
    dryrun.run(tmp_path)
    report = _report(tmp_path / "call2-anchor-in-band-harness", "records-ordering.json")
    assert report["status"] == "FAIL"
    assert report["anchor"] == "none"
    assert ANCHOR_RULE in [r["rule"] for r in report["rules"] if not r["ok"]]


ANCHOR_RULE = (
    "confirmation anchor: exactly one confirmed or consumed AI Confirmation in window, "
    "stamped with confirmed_at"
)


def test_call2_has_no_click_fallback_when_the_anchor_is_missing(tmp_path: Path) -> None:
    """Round 4 (Sol): with no server anchor, call 2 FAILS even when the booking lands more than T
    after the click, the case the old harness fallback passed. The fixture is moved to that case."""
    capture, pre, post = dryrun.build("call2", "anchor-missing")
    assert post is not None and capture is not None
    # Sixty seconds after the click, on the server clock: far outside the band.
    click_server_ms = float(capture["markers"]["confirm_click"]) + dryrun.SYNTHETIC_OFFSET_MS
    late = datetime.fromtimestamp(click_server_ms / 1000 + 60, tz=UTC)
    for doctype in ("Appointment", "Event"):
        for row in post["records"][doctype]:
            row["creation"] = dryrun._site(late)
    folder = tmp_path / "call2-no-anchor-late-booking"
    dryrun._write(folder, capture, pre, post)
    assert _check(folder, "call2") == rec.EXIT_FAIL
    report = _report(folder, "records-ordering.json")
    assert report["status"] == "FAIL"
    assert report["anchor"] == "none"
    assert ANCHOR_RULE in [r["rule"] for r in report["rules"] if not r["ok"]]


def test_an_unstamped_consumed_confirmation_is_not_an_anchor(tmp_path: Path) -> None:
    """Consumed, but confirmed_at was never stamped: no anchor, and the row is named in a rule."""
    dryrun.run(tmp_path)
    report = _report(tmp_path / "call2-anchor-unstamped", "records-ordering.json")
    assert report["status"] == "FAIL"
    failing = [r["rule"] for r in report["rules"] if not r["ok"]]
    assert ANCHOR_RULE in failing
    assert "every confirmed or consumed AI Confirmation in window carries confirmed_at" in failing


def test_a_confirmed_but_never_consumed_confirmation_is_not_an_anchor(tmp_path: Path) -> None:
    dryrun.run(tmp_path)
    failing = [
        r["rule"]
        for r in _report(tmp_path / "call2-confirmed-not-consumed", "records-ordering.json")[
            "rules"
        ]
        if not r["ok"]
    ]
    assert "the anchored confirmation was consumed by a booking operation" in failing


def test_an_anchor_at_yes_plus_five_before_a_click_at_yes_plus_ten_fails(tmp_path: Path) -> None:
    dryrun.run(tmp_path)
    failing = [
        r["rule"]
        for r in _report(tmp_path / "call2-anchor-before-click", "records-ordering.json")["rules"]
        if not r["ok"]
    ]
    assert failing == ["confirmation is not before the Confirm click (beyond the band)"]


@pytest.mark.parametrize(
    "mode,rule",
    [
        (
            "clock-date-missing",
            CLOCK_RULE,
        ),
        (
            "clock-rtt-over-cap",
            CLOCK_RULE,
        ),
        ("run-id-mismatch", "pre-run snapshot: bound to the expected run"),
        ("shifted-run-start", "capture: markers occur in the required order (strictly increasing)"),
        (
            "malformed-creation",
            "record times are well formed (creation, confirmed_at, consumed_at, deleted rows)",
        ),
        (
            "deleted-without-creation",
            "record times are well formed (creation, confirmed_at, consumed_at, deleted rows)",
        ),
        ("pre-after-run-start", rec.PRE_WINDOW_RULE),
    ],
)
def test_each_fail_mode_fails_for_its_own_reason(tmp_path: Path, mode: str, rule: str) -> None:
    dryrun.run(tmp_path)
    failing = [
        r["rule"]
        for r in _report(tmp_path / f"call2-{mode}", "records-ordering.json")["rules"]
        if not r["ok"]
    ]
    assert rule in failing


def test_sols_case_fails_on_the_clock_alone(tmp_path: Path) -> None:
    """Two 3 s round trips, asymmetric delays, 3 s drift, booking 100 ms before the click: FAIL."""
    dryrun.run(tmp_path)
    folder = tmp_path / "call2-clock-rtt-over-cap"
    report = _report(folder, "records-ordering.json")
    assert report["status"] == "FAIL"
    assert report["clock"]["status"] == "UNRELIABLE"


def test_a_call2_labelled_capture_with_step_nineteen_after_hangup_fails_call3(
    tmp_path: Path,
) -> None:
    dryrun.run(tmp_path)
    assert (
        _report(tmp_path / "call3-step19-after-hangup", "records-ordering.json")["status"] == "FAIL"
    )
    assert _report(tmp_path / "call3-wrong-scenario", "records-ordering.json")["status"] == "FAIL"


def test_a_capture_that_is_not_live_fails_without_the_dry_run_flag(tmp_path: Path) -> None:
    folder = _write_case(tmp_path, "call2", "pass")
    assert _check(folder, "call2", dry_run=False) == rec.EXIT_FAIL
    assert _report(folder, "records-ordering.json")["status"] == "FAIL"


def test_a_capture_bound_to_another_run_fails_even_with_matching_snapshots(tmp_path: Path) -> None:
    folder = _write_case(tmp_path, "call2", "pass")
    capture = json.loads((folder / rec.ORDERING_CAPTURE_NAME).read_text(encoding="utf-8"))
    capture["run_id"] = "another-run"
    (folder / rec.ORDERING_CAPTURE_NAME).write_text(json.dumps(capture), encoding="utf-8")
    assert _check(folder, "call2") == rec.EXIT_FAIL


def test_unattributed_pass_is_exit_four_and_a_wrong_name_fails(tmp_path: Path) -> None:
    folder = _write_case(tmp_path, "call2", "pass")
    assert _check(folder, "call2", expect=[]) == rec.EXIT_UNATTRIBUTED
    assert _report(folder)["status"] == "PASS-UNATTRIBUTED"
    assert (
        _check(
            folder,
            "call2",
            expect=["appointments=APMT-WRONG", "events=EV00001", "call_logs=AI-CALL-1"],
        )
        == rec.EXIT_FAIL
    )


def test_check_call_refuses_an_expect_for_a_metric_with_no_positive_rule(tmp_path: Path) -> None:
    folder = _write_case(tmp_path, "call3", "pass")
    assert _check(folder, "call3", expect=["appointments=APMT-0001"]) == 2


def test_the_ordering_command_reads_the_folder_and_writes_the_report(tmp_path: Path) -> None:
    dryrun.run(tmp_path)
    args = ["ordering", "--run-id", dryrun.RUN_ID, "--dry-run"]
    assert (
        rec.main(
            ["ordering", "--run-dir", str(tmp_path / "call3-pass"), "--call", "call3", *args[1:]]
        )
        == 0
    )
    assert (
        rec.main(
            [
                "ordering",
                "--run-dir",
                str(tmp_path / "call2-clock-missing"),
                "--call",
                "call2",
                *args[1:],
            ]
        )
        == 1
    )
    assert _report(tmp_path / "call3-pass", "records-ordering.json")["status"] == "PASS"


def test_the_ordering_command_reads_files_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read-only and offline: the command never starts bench or any other process."""

    def refuse(*a: Any, **k: Any) -> None:
        raise AssertionError("ordering must not run a process")

    monkeypatch.setattr(subprocess, "run", refuse)
    dryrun.run(tmp_path)
    assert (
        rec.main(
            [
                "ordering",
                "--run-dir",
                str(tmp_path / "call2-pass"),
                "--call",
                "call2",
                "--run-id",
                dryrun.RUN_ID,
                "--dry-run",
            ]
        )
        == 0
    )


def test_a_missing_ordering_capture_fails_with_no_rules_evaluated() -> None:
    report = rec.evaluate_ordering("call2", None, None, None, expect_run_id=dryrun.RUN_ID)
    assert report["status"] == "FAIL"
    assert "prerequisite failed" in report["note"]


def test_evaluate_ordering_refuses_an_unknown_call() -> None:
    with pytest.raises(ValueError):
        rec.evaluate_ordering("call1", {}, {}, {}, expect_run_id=dryrun.RUN_ID)


def test_the_node_dry_run_capture_has_the_schema_and_clock_the_checker_reads() -> None:
    """Cross-language check: a capture the harness wrote (ordering-dry-run.mjs) is read here."""
    for name in ("call2", "call3"):
        capture = json.loads(
            (FIXTURES / f"node-dry-run-{name}-capture.json").read_text(encoding="utf-8")
        )
        assert capture["schema"] == rec.ORDERING_SCHEMA
        assert capture["tolerance_s"] == rec.ORDERING_TOLERANCE_S
        assert capture["min_gap_ms"] == rec.ORDERING_MIN_GAP_MS
        assert set(rec.ORDERING_MARKERS[name]) <= set(capture["markers"]), name
        summary = rec.clock_summary(capture["clock"]["start"], capture["clock"]["end"])
        assert summary["status"] == "OK", summary
    call2 = json.loads((FIXTURES / "node-dry-run-call2-capture.json").read_text(encoding="utf-8"))
    assert (
        call2["markers"]["confirm_click"] - call2["markers"]["yes_end"] >= rec.ORDERING_MIN_GAP_MS
    )


# ---- hub-snapshot: one consistent, read-only database read -------------------------------------


def _hub_lines(
    rows: dict[str, list[dict[str, Any]]] | None = None,
    deleted: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """What `bench mariadb` prints for HUB_SQL: one JSON object per line."""
    rows = rows or {}
    deleted = deleted or []
    lines: list[dict[str, Any]] = [
        {"t": "started_at", "utc": "2026-12-09T14:00:00.000100"},
        {"t": "taken_at", "utc": "2026-12-09T14:00:00.000123"},
    ]
    lines += [{"t": "engine", "table": t, "engine": "InnoDB"} for t in rec.HUB_TABLES]
    for doctype in rec.TIMELINE_FIELDS:
        listed = rows.get(doctype, [])
        lines.append({"t": "count", "doctype": doctype, "n": len(listed)})
        lines += [{"t": "row", "doctype": doctype, **r} for r in listed]
    lines.append({"t": "count", "doctype": rec.DELETED_DOCUMENT, "n": len(deleted)})
    lines += [{"t": "deleted", "doctype": rec.DELETED_DOCUMENT, **r} for r in deleted]
    lines.append({"t": "contact", "n": 0})
    lines.append({"t": "series", "name": "", "current": 5})
    lines.append({"t": "series", "name": "EV", "current": 12})
    lines.append({"t": "end"})
    return lines


def _text(lines: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(line) + "\n" for line in lines)


CALL_LOG_ROW = {
    "name": "AI-CALL-1",
    "creation": "2026-12-09 09:00:05.000000",
    "modified": "2026-12-09 09:00:05.000000",
}


def _run_hub_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stdout: str,
    *extra: str,
    returncode: int = 0,
) -> tuple[int, Path, list[dict[str, Any]]]:
    seen: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append({"cmd": cmd, "input": kwargs.get("input"), "shell": kwargs.get("shell")})
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="secret stderr")

    monkeypatch.setattr(subprocess, "run", fake_run)
    out = tmp_path / "record-snapshots" / "pre-run.json"
    argv = ["hub-snapshot", "--label", "pre-run", "--run-id", "run-1", "--out", str(out)]
    argv += ["--site", "acc-demo"] if "--site" not in extra else []
    return rec.main([*argv, *extra]), out, seen


def test_hub_snapshot_makes_one_call_and_writes_every_part_of_the_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deleted = [
        {
            "name": "d1",
            "deleted_doctype": "Event",
            "deleted_name": "EV00001",
            "creation": "2026-12-09 09:00:06.000000",
        }
    ]
    stdout = _text(_hub_lines({"TP Call Log": [CALL_LOG_ROW]}, deleted))
    code, out, seen = _run_hub_snapshot(tmp_path, monkeypatch, stdout)
    assert code == 0
    # One process, one database session: records, tombstones and counters cannot drift apart.
    assert len(seen) == 1
    assert seen[0]["input"] == rec.HUB_SQL and not seen[0]["shell"]
    assert seen[0]["cmd"][:4] == ["bench", "--site", "acc-demo", "mariadb"]
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["schema"] == rec.HUB_SCHEMA
    assert (data["label"], data["run_id"], data["site"]) == ("pre-run", "run-1", "acc-demo")
    assert data["started_at"] == "2026-12-09T14:00:00.000100+00:00"
    assert data["taken_at"] == "2026-12-09T14:00:00.000123+00:00"
    assert data["series"] == {"": 5, "EV": 12}
    assert data["names"]["call_logs"] == ["AI-CALL-1"] and data["counts"]["call_logs"] == 1
    assert data["records"]["TP Call Log"] == [CALL_LOG_ROW]
    assert data["deleted_documents"] == deleted
    assert rec._hub_problem(data, "pre-run") is None and rec._snapshot_problem(data) is None


def test_hub_snapshot_can_run_bench_inside_the_backend_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, _out, seen = _run_hub_snapshot(
        tmp_path, monkeypatch, _text(_hub_lines()), "--container", "acc-backend-1"
    )
    assert code == 0
    assert seen[0]["cmd"][:7] == ["docker", "exec", "-i", "--", "acc-backend-1", "bench", "--site"]


@pytest.mark.parametrize(
    "extra",
    [("--site", "-x"), ("--site", "a b"), ("--container=-v",), ("--container", "a;b")],
)
def test_hub_snapshot_refuses_a_bad_site_or_container_before_running_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: tuple[str, ...]
) -> None:
    if extra[0] == "--site":
        extra = (f"--site={extra[1]}", "--site", extra[1]) if extra[1] != "-x" else ("--site=-x",)
        code, out, seen = _run_hub_snapshot(tmp_path, monkeypatch, "", "--site", "ok", *extra)
    else:
        code, out, seen = _run_hub_snapshot(tmp_path, monkeypatch, "", *extra)
    assert code == 1 and not out.exists() and seen == []


def test_the_sql_is_one_read_only_consistent_transaction_without_deleted_data() -> None:
    sql = rec.HUB_SQL
    statements = [s for s in sql.split("\n") if s]
    assert statements[:2] == [
        "SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ;",
        "SET SESSION TRANSACTION READ ONLY;",
    ]
    assert "'started_at'" in statements[2] and "UTC_TIMESTAMP(6)" in statements[2]
    assert statements[3] == "START TRANSACTION WITH CONSISTENT SNAPSHOT;"
    assert "'taken_at'" in statements[4] and "UTC_TIMESTAMP(6)" in statements[4]
    assert statements[-2] == "COMMIT;" and statements.count("COMMIT;") == 1
    assert all(s.startswith("SELECT ") for s in statements[4:-2])
    assert not re.search(r"\b(UPDATE|INSERT|DELETE|DROP|ALTER|CREATE)\b", sql)
    assert not re.search(r"`data`", sql)
    for doctype in (*rec.TIMELINE_FIELDS, rec.DELETED_DOCUMENT):
        assert f"FROM `tab{doctype}`" in sql
    assert "FROM `tabSeries`" in sql
    # `bench mariadb` runs with --safe-updates: a listing without LIMIT would stop at 1000 rows.
    listings = [s for s in statements if "ORDER BY" in s]
    assert len(listings) == len(rec.TIMELINE_FIELDS) + 1
    assert all(s.endswith(f"LIMIT {rec.HUB_ROW_CAP};") for s in listings)
    columns = set(re.findall(r"CAST\(`(\w+)`|DATE_FORMAT\(`(\w+)`", sql))
    allowed = {f for fields in rec.TIMELINE_FIELDS.values() for f in fields}
    allowed |= {"deleted_doctype", "deleted_name"}
    assert {a or b for a, b in columns} <= allowed


def _without(lines: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    index = next(i for i, line in enumerate(lines) if line["t"] == kind)
    return lines[:index] + lines[index + 1 :]


@pytest.mark.parametrize(
    "damage",
    [
        lambda ls: ls[:-1],  # cut short: no end marker
        lambda ls: _without(ls, "taken_at"),
        lambda ls: _without(ls, "started_at"),
        lambda ls: _without(ls, "engine"),
        lambda ls: _without(ls, "count"),
        lambda ls: _without(ls, "row"),  # the listing disagrees with its count
        lambda ls: _without(ls, "contact"),
        lambda ls: [{**line, "engine": "Aria"} if line["t"] == "engine" else line for line in ls],
        lambda ls: [{"t": "series", "name": "", "current": 1}, *ls],  # duplicate counter
        lambda ls: [{"t": "series", "name": "X-", "current": 1}, *ls],
        lambda ls: [{"t": "surprise"}, *ls],
        lambda ls: [{**line, "creation": None} if line["t"] == "row" else line for line in ls],
        lambda ls: [{**line, "data": "x"} if line["t"] == "row" else line for line in ls],
    ],
)
def test_hub_output_that_is_partial_or_unexpected_is_refused(damage: Any) -> None:
    lines = _hub_lines({"TP Call Log": [CALL_LOG_ROW]})
    assert rec.parse_hub_output(_text(lines))["counts"]["call_logs"] == 1
    with pytest.raises(ValueError):
        rec.parse_hub_output(_text(damage(lines)))


@pytest.mark.parametrize(
    "stdout,returncode",
    [(_text(_hub_lines()), 1), ("not json\n", 0), ("", 0)],
)
def test_hub_snapshot_fails_closed_with_no_file_and_prints_no_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stdout: str,
    returncode: int,
) -> None:
    code, out, _seen = _run_hub_snapshot(tmp_path, monkeypatch, stdout, returncode=returncode)
    assert code == 1 and not out.exists()
    printed = capsys.readouterr().out
    assert "secret stderr" not in printed and "taken_at" not in printed


# ---- X-10 item 6: series-backed counters (a permanent delete leaves a gap) ----------------------


def _series_rules(folder: Path) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = _report(folder)["series"]["rules"]
    return rules


def _failing(folder: Path) -> list[str]:
    report = _report(folder)
    rules = [*report["ordering"]["rules"], *report["series"]["rules"]]
    return [r["rule"] for r in rules if not r["ok"]]


def _window(capture: dict[str, Any] | None, post: dict[str, Any] | None) -> tuple[float, float]:
    """The ordering window on the server clock for a dry-run case: the start is the run start less
    the band, the end is the timeline's taken_at. The synthetic offset is exact."""
    assert capture is not None and post is not None
    run_start = float(capture["markers"]["run_start"]) + float(dryrun.SYNTHETIC_OFFSET_MS)
    band = float(capture["clock"]["band_ms"])
    return run_start - band, rec.utc_text_to_ms(post["taken_at"])


def test_a_series_gap_fails_on_the_counter_rule_and_nothing_else(tmp_path: Path) -> None:
    folder = _write_case(tmp_path, "call2", "series-gap")
    assert _check(folder, "call2") == rec.EXIT_FAIL
    failing = _failing(folder)
    assert failing and all(name.startswith("counter ''") for name in failing)
    assert _report(folder)["ordering_status"] == "PASS"


def test_missing_counters_another_run_or_an_http_file_fail(tmp_path: Path) -> None:
    for mode, detail in (
        ("series-missing", "counter rows missing or malformed"),
        ("series-run-id-mismatch", "not bound to the expected run"),
        ("not-a-hub-snapshot", "not a hub-snapshot file"),
    ):
        for call in rec.ORDERING_CALLS:
            folder = _write_case(tmp_path, call, mode)
            assert _check(folder, call) == rec.EXIT_FAIL
            assert detail in {r.get("detail") for r in _series_rules(folder)}


def test_snapshots_from_two_sites_fail_the_site_label_match(tmp_path: Path) -> None:
    folder = _write_case(tmp_path, "call2", "series-other-site")
    assert _check(folder, "call2") == rec.EXIT_FAIL
    assert _failing(folder) == [
        "site label match: the pre-run and post-hangup snapshots carry the same site label"
    ]


def test_a_created_name_outside_its_series_pattern_fails_the_series_check() -> None:
    capture, pre, post = dryrun.build("call2", "pass")
    assert post is not None
    window = _window(capture, post)
    ok = rec.evaluate_series(pre, post, expect_run_id=dryrun.RUN_ID, window=window)
    assert ok["status"] == "PASS"
    post["records"]["Appointment"][0]["name"] = "APMT-NO-COUNTER"
    dryrun._set_names(post)
    result = rec.evaluate_series(pre, post, expect_run_id=dryrun.RUN_ID, window=window)
    assert result["status"] == "FAIL"
    assert any("follow the series pattern" in r["rule"] and not r["ok"] for r in result["rules"])


def test_the_series_check_without_a_window_fails_closed() -> None:
    _capture, pre, post = dryrun.build("call2", "pass")
    result = rec.evaluate_series(pre, post, expect_run_id=dryrun.RUN_ID)
    assert result["status"] == "FAIL"


def test_an_expected_appointment_name_may_carry_the_customer_name_with_a_space() -> None:
    assert rec.parse_expect(["appointments=APMT-Alex Rivera-0001"], set(rec.COUNTED)) == {
        "appointments": "APMT-Alex Rivera-0001"
    }
    with pytest.raises(ValueError):
        rec.parse_expect(["appointments=APMT-bad;name-0001"], set(rec.COUNTED))


def test_residual_newest_hd_ticket_deleted_by_delete_doc_passes_series() -> None:
    """KNOWN RESIDUAL, pinned, not a guarantee. Frappe's delete_doc reverts the "" counter when the
    deleted name is the last one issued (revert_series_if_last), even for delete_permanently=True,
    and writes no Deleted Document row. An HD Ticket created in the window and then permanently
    deleted this way leaves the counter where it was and the name absent from the timeline, so the
    series check sees delta 0 and 0 surviving names and PASSES. The series check alone cannot
    detect it. Mitigation (a claim to verify, not a proof): AI principals hold no delete right
    (docs/12 section 2; scripts/acceptance/README.md, "Records these scripts leave behind"). A
    human delete in the window is not covered. Non-last deletes, Appointment deletes and raw-SQL
    deletes are caught (see test_a_series_gap_fails_on_the_counter_rule_and_nothing_else)."""
    capture, pre, full_post = dryrun.build("call2", "pass")
    assert full_post is not None
    # The window's surviving records: none. The only thing created was the HD Ticket, now gone.
    post = dryrun._snapshot("post-hangup", datetime.fromisoformat(full_post["taken_at"]))
    window = _window(capture, post)
    # Counter back at its pre-run value, no row, no Deleted Document: nothing read has moved.
    result = rec.evaluate_series(pre, post, expect_run_id=dryrun.RUN_ID, window=window)
    assert result["status"] == "PASS"  # the residual: a PASS that is not a guarantee
    # The same window with the counter NOT reverted (a non-last or raw-SQL delete) fails.
    post["series"] = {"": 1}
    result = rec.evaluate_series(pre, post, expect_run_id=dryrun.RUN_ID, window=window)
    assert result["status"] == "FAIL"


# ---- bracket edges, and the round 6 review cases -------------------------------------------------


@pytest.mark.parametrize("call", rec.ORDERING_CALLS)
@pytest.mark.parametrize(
    "mode,rule",
    [
        ("pre-late", rec.PRE_WINDOW_RULE),
        ("pre-plus-2s", rec.PRE_WINDOW_RULE),
        ("post-early", rec.POST_WINDOW_RULE),
        ("post-inside-band", rec.POST_WINDOW_RULE),
    ],
)
def test_snapshots_that_do_not_bracket_the_window_fail(
    tmp_path: Path, call: str, mode: str, rule: str
) -> None:
    folder = _write_case(tmp_path, call, mode)
    assert _check(folder, call) == rec.EXIT_FAIL
    assert rule in _failing(folder)


def test_the_window_edges_are_checked_to_the_microsecond() -> None:
    capture, pre, post = dryrun.build("call2", "pass")
    assert capture is not None and pre is not None and post is not None
    # The edges on the server clock, with the offset the checker recomputes from the raw samples.
    base = rec.evaluate_ordering(
        "call2", capture, pre, post, expect_run_id=dryrun.RUN_ID, dry_run=True
    )
    window_start = base["window"]["start_server_ms"]
    hangup = capture["markers"]["hangup"] + base["clock"]["offset_ms"]
    post_edge = hangup + base["clock"]["band_ms"]

    def at(ms: float, plus_us: int = 0) -> str:
        moment = dryrun._from_ms(int(ms)) + timedelta(microseconds=plus_us)
        return moment.isoformat(timespec="microseconds")

    def failing(pre_at: str, post_at: str) -> list[str]:
        report = rec.evaluate_ordering(
            "call2",
            capture,
            {**pre, "started_at": pre_at, "taken_at": pre_at},
            {**post, "started_at": post_at, "taken_at": post_at},
            expect_run_id=dryrun.RUN_ID,
            dry_run=True,
        )
        return [r["rule"] for r in report["rules"] if not r["ok"]]

    edges = (rec.PRE_WINDOW_RULE, rec.POST_WINDOW_RULE)
    assert not set(edges) & set(failing(at(window_start), at(post_edge)))
    assert rec.PRE_WINDOW_RULE in failing(at(window_start, 100), post["taken_at"])
    assert rec.POST_WINDOW_RULE in failing(pre["taken_at"], at(post_edge, -100))


@pytest.mark.parametrize("call", rec.ORDERING_CALLS)
def test_a_ticket_created_after_the_pre_run_read_but_before_the_window_fails(
    tmp_path: Path, call: str
) -> None:
    """Sol round 6 #1: the counter movement is explained only by rows created INSIDE the window."""
    folder = _write_case(tmp_path, call, "ticket-before-window")
    assert _check(folder, call) == rec.EXIT_FAIL
    failing = _failing(folder)
    assert "rows new since the pre-run snapshot are exactly the in-window creations: HD Ticket" in (
        failing
    )
    assert any(name.startswith("counter ''") for name in failing)


@pytest.mark.parametrize("call", rec.ORDERING_CALLS)
def test_a_stamped_pre_window_confirmation_consumed_in_the_window_fails(
    tmp_path: Path, call: str
) -> None:
    """Sol round 6 #3 / Opus L1: beside a valid anchor, whatever its confirmed_at."""
    folder = _write_case(tmp_path, call, "consumed-in-window")
    assert _check(folder, call) == rec.EXIT_FAIL
    if call == "call8":
        assert set(_failing(folder)) == {
            rec.STRAY_CONSUMED_RULE,
            "no AI Confirmation confirmed or consumed in the call window",
        }
    else:
        assert _failing(folder) == [rec.STRAY_CONSUMED_RULE]


def test_the_series_window_fails_closed_on_a_missing_or_non_numeric_bound() -> None:
    assert rec._series_window(None) is None
    assert rec._series_window({"start_server_ms": 1.0}) is None
    assert rec._series_window({"start_server_ms": "1", "end_server_ms": 2.0}) is None
    assert rec._series_window({"start_server_ms": True, "end_server_ms": 2.0}) is None
    assert rec._series_window({"start_server_ms": 3.0, "end_server_ms": 2.0}) is None
    assert rec._series_window({"start_server_ms": 1.0, "end_server_ms": 2.0}) == (1.0, 2.0)


def test_an_older_unstamped_consumed_row_beside_a_valid_anchor_fails(tmp_path: Path) -> None:
    dryrun.run(tmp_path)
    report = _report(tmp_path / "call2-anchor-older-unstamped-consumed", "records-ordering.json")
    assert report["status"] == "FAIL"
    failing = [r["rule"] for r in report["rules"] if not r["ok"]]
    assert "every confirmed or consumed AI Confirmation in window carries confirmed_at" in failing
    # The valid anchor is still the one and only anchor; the older row is named, not counted as one.
    assert ANCHOR_RULE not in failing
    assert report["anchor"] == "server"


# ---- round 7 review cases: disappearance, anchor times, call 3 record set -----------------------


def _gone_rule(doctype: str) -> str:
    return f"{rec.NOT_GONE_RULE}: {doctype}"


def _failing_rules(call: str, capture: Any, pre: Any, post: Any) -> list[str]:
    report = rec.evaluate_ordering(
        call, capture, pre, post, expect_run_id=dryrun.RUN_ID, dry_run=True
    )
    return [r["rule"] for r in report["rules"] if not r["ok"]]


@pytest.mark.parametrize("call", rec.ORDERING_CALLS)
def test_rewound_counter_hiding_a_deleted_appointment_fails(tmp_path: Path, call: str) -> None:
    """Neon: delete the newest HD Ticket in [pre-run, window start), which rewinds counter "",
    then create and permanently delete an Appointment in the window. The counters balance."""
    folder = _write_case(tmp_path, call, "rewind-then-delete")
    assert _check(folder, call) == rec.EXIT_FAIL
    assert _report(folder)["series"]["status"] == "PASS"  # the counter alone cannot see it
    assert _failing(folder) == [_gone_rule("HD Ticket")]


@pytest.mark.parametrize("call", rec.ORDERING_CALLS)
@pytest.mark.parametrize("metric", rec.ORDERING_NAME_KEYS)
def test_a_pre_existing_row_that_disappears_fails(call: str, metric: str) -> None:
    capture, pre, post = dryrun.build(call, "pass")
    assert pre is not None and post is not None
    doctype = rec.COUNTED[metric]
    pre["records"][doctype].append(dryrun._row("OLD-1", dryrun.RUN_START - timedelta(days=1)))
    pre["names"][metric].append("OLD-1")
    pre["counts"][metric] += 1
    assert _failing_rules(call, capture, pre, post) == [_gone_rule(doctype)]


@pytest.mark.parametrize("call", rec.ORDERING_CALLS)
def test_a_tombstone_written_before_the_window_fails(tmp_path: Path, call: str) -> None:
    folder = _write_case(tmp_path, call, "deleted-before-window")
    assert _check(folder, call) == rec.EXIT_FAIL
    assert _failing(folder) == [rec.NEW_TOMBSTONE_RULE]


def test_a_tombstone_already_in_the_pre_run_read_is_not_new() -> None:
    capture, pre, post = dryrun.build("call2", "deleted-before-window")
    assert pre is not None and post is not None
    pre["deleted_documents"] = list(post["deleted_documents"])
    assert _failing_rules("call2", capture, pre, post) == []


@pytest.mark.parametrize("mode", ["consumed-before-confirmed", "consumed-before-window"])
def test_an_anchor_consumed_before_it_was_confirmed_fails(tmp_path: Path, mode: str) -> None:
    folder = _write_case(tmp_path, "call2", mode)
    assert _check(folder, "call2") == rec.EXIT_FAIL
    assert _failing(folder) == [rec.CONSUMED_ORDER_RULE]


@pytest.mark.parametrize("call", rec.ORDERING_CALLS)
def test_a_consumed_confirmation_with_no_consumed_at_fails(tmp_path: Path, call: str) -> None:
    folder = _write_case(tmp_path, call, "consumed-without-time")
    assert _check(folder, call) == rec.EXIT_FAIL
    assert rec.STRAY_CONSUMED_RULE in _failing(folder)


def test_an_empty_session_id_does_not_match_the_anchor(tmp_path: Path) -> None:
    folder = _write_case(tmp_path, "call2", "operation-session-empty")
    assert _check(folder, "call2") == rec.EXIT_FAIL
    assert _failing(folder) == [
        "the consuming operation is recorded in the same session as the confirmation"
    ]


@pytest.mark.parametrize(
    "mode,doctype",
    [("ticket-created", "HD Ticket"), ("challenge-created", "AI Verification Challenge")],
)
def test_call3_creates_no_ticket_and_no_verification_challenge(
    tmp_path: Path, mode: str, doctype: str
) -> None:
    folder = _write_case(tmp_path, "call3", mode)
    assert _check(folder, "call3") == rec.EXIT_FAIL
    assert f"no {doctype} created in the call window" in _failing(folder)


def test_the_post_hangup_cutoff_is_the_clock_read_before_the_transaction() -> None:
    capture, pre, post = dryrun.build("call2", "pass")
    assert capture is not None and post is not None
    hangup_ms = capture["markers"]["hangup"] + dryrun.SYNTHETIC_OFFSET_MS
    post["started_at"] = dryrun._from_ms(hangup_ms + 1000).isoformat()
    assert _failing_rules("call2", capture, pre, post) == [rec.POST_WINDOW_RULE]


@pytest.mark.parametrize("started_at", [None, "2099-01-01T00:00:00+00:00"])
def test_a_snapshot_with_no_or_a_later_started_at_is_unusable(started_at: str | None) -> None:
    _capture, pre, _post = dryrun.build("call2", "pass")
    assert pre is not None
    pre["started_at"] = started_at
    assert rec._hub_problem(pre, "pre-run") == "started_at missing, malformed or after taken_at"


@pytest.mark.parametrize(
    "call,mode",
    [
        ("call4", "pass"),
        ("call4", "pass-with-ticket"),
        ("call5", "pass"),
        ("call6", "pass"),
        ("call7", "pass"),
        ("call7b", "pass"),
        ("call8", "pass"),
        ("call8", "pass-pending-confirmation"),
        ("call8", "pass-revoked-confirmation"),
    ],
)
def test_calls_4_to_8_pass_cases_pass_check_call(tmp_path: Path, call: str, mode: str) -> None:
    folder = _write_case(tmp_path, call, mode)
    assert _check(folder, call) == rec.EXIT_PASS


@pytest.mark.parametrize(
    "call,mode",
    [
        ("call4", "two-tickets"),
        ("call4", "appointment-created"),
        ("call4", "no-call-log"),
        ("call4", "deleted-document"),
        ("call5", "gap-short"),
        ("call5", "anchor-before-click"),
        ("call5", "new-appointment-created"),
        ("call5", "schedule-unchanged"),
        ("call5", "appointment-not-modified"),
        ("call5", "event-not-modified"),
        ("call5", "no-verification-challenge"),
        ("call5", "only-one-confirmation"),
        ("call6", "no-ticket"),
        ("call6", "two-tickets"),
        ("call6", "appointment-created"),
        ("call7", "ticket-created"),
        ("call7", "two-tickets"),
        ("call7", "handoff-grant-created"),
        ("call7", "appointment-created"),
        ("call7b", "no-ticket"),
        ("call7b", "two-tickets"),
        ("call7b", "handoff-grant-created"),
        ("call7b", "appointment-created"),
        ("call8", "confirmed-confirmation"),
        ("call8", "consumed-confirmation"),
        ("call8", "appointment-created"),
        ("call8", "ticket-created"),
    ],
)
def test_calls_4_to_8_fail_cases_fail_check_call(tmp_path: Path, call: str, mode: str) -> None:
    folder = _write_case(tmp_path, call, mode)
    assert _check(folder, call) == rec.EXIT_FAIL
