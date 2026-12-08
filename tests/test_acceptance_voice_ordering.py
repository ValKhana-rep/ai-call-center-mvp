"""X-10 post-call Hub-side ordering proof: clock offset, ordering rules, timeline read, dry run.

No network: every site read is a stub. The clock is rebuilt from raw Date headers and timestamps, so
these tests pass raw evidence (not harness offsets). The fixture folder holds captures written by
the
Node dry run (agent/tests/voice/harness/ordering-dry-run.mjs), so the JS and Python sides share a
schema."""

from __future__ import annotations

import copy
import json
import re
import subprocess
from datetime import UTC, datetime
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import acc_voice_ordering_dryrun as dryrun
import acc_voice_records as rec
from acc_config import Credential

CLOCK_RULE = (
    "site clock offset recomputed from the raw Date headers (no drift, round trip within cap)"
)
FIXTURES = Path(__file__).parent / "fixtures" / "voice_ordering"
READBACK_USER = "acc.readback@example.test"
RECEPTIONIST_USER = "ai.receptionist@example.test"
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
    series_pre, series_post = dryrun.build_series(call, mode, pre, post, capture)
    folder = tmp_path / f"{call}-{mode}"
    dryrun._write(
        folder,
        copy.deepcopy(capture),
        copy.deepcopy(pre),
        copy.deepcopy(post),
        copy.deepcopy(series_pre),
        copy.deepcopy(series_post),
    )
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
    assert len(results) == len(dryrun.CALL2_MODES) + len(dryrun.CALL3_MODES)
    assert all(r["as_expected"] for r in results), [r for r in results if not r["as_expected"]]
    assert {r["mode"] for r in results if r["call"] == "call2"} == set(dryrun.CALL2_MODES)
    assert {r["mode"] for r in results if r["call"] == "call3"} == set(dryrun.CALL3_MODES)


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
    series_pre, series_post = dryrun.build_series("call2", "anchor-missing", pre, post, capture)
    # Sixty seconds after the click, on the server clock: far outside the band.
    click_server_ms = float(capture["markers"]["confirm_click"]) + dryrun.SYNTHETIC_OFFSET_MS
    late = datetime.fromtimestamp(click_server_ms / 1000 + 60, tz=UTC)
    for doctype in ("Appointment", "Event"):
        for row in post["records"][doctype]:
            row["creation"] = dryrun._site(late)
    folder = tmp_path / "call2-no-anchor-late-booking"
    dryrun._write(folder, capture, pre, post, series_pre, series_post)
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
        ("pre-after-run-start", "pre-run snapshot is not after the run started (beyond the band)"),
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


def test_the_ordering_command_needs_no_site_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read-only and offline: the command never loads site settings or builds a client."""

    def refuse(*a: Any, **k: Any) -> None:
        raise AssertionError("ordering must not load site settings")

    monkeypatch.setattr(rec, "load_settings", refuse)
    monkeypatch.setattr(rec, "AcceptanceClient", refuse)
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


# ---- Hub-side timeline read (read-only): listing shape and the consistency refusal ---------


class TimelineSite:
    """Stub read-only site for the timeline: rows per doctype, and every call is recorded."""

    def __init__(
        self, rows: dict[str, list[dict[str, Any]]], deleted: list[dict[str, Any]] | None = None
    ) -> None:
        self.rows = rows
        self.deleted = deleted or []
        self.list_calls: list[tuple[str, Any]] = []

    def get_count(self, doctype: str, filters: Any, principal: Credential) -> int:
        return len(self.rows.get(doctype, []))

    def list_names(self, doctype: str, filters: Any, principal: Credential) -> list[str]:
        return [r["name"] for r in self.rows.get(doctype, [])]

    def get_message(self, method: str, params: Any, principal: Credential) -> object:
        if method == "frappe.auth.get_logged_user":
            return READBACK_USER
        assert method == "frappe.client.get_list"
        self.list_calls.append((params["doctype"], params.get("filters")))
        if params["doctype"] == rec.DELETED_DOCUMENT:
            return self.deleted
        return self.rows.get(params["doctype"], [])


def _stub_site(monkeypatch: pytest.MonkeyPatch, site: TimelineSite) -> None:
    class Stub:
        def __init__(self, base_url: str) -> None:
            self.base_url = base_url

        def __getattr__(self, name: str) -> Any:
            return getattr(site, name)

    settings = SimpleNamespace(
        base_url="http://127.0.0.1:1", site="acc-demo", credential=lambda role: object()
    )
    monkeypatch.setattr(rec, "load_settings", lambda *a, **k: settings)
    monkeypatch.setattr(rec, "AcceptanceClient", Stub)
    monkeypatch.setenv("ACC_RECEPTIONIST_USER", RECEPTIONIST_USER)
    monkeypatch.delenv("ACC_READBACK_USER", raising=False)


def test_timeline_listing_asks_for_creation_times_and_the_deleted_document_filter() -> None:
    rows: dict[str, list[dict[str, Any]]] = {doctype: [] for doctype in rec.TIMELINE_FIELDS}
    site = TimelineSite(rows)
    out = rec.timeline_records(site, object())  # type: ignore[arg-type]
    assert set(out["records"]) == set(rec.TIMELINE_FIELDS)
    deleted_calls = [f for d, f in site.list_calls if d == rec.DELETED_DOCUMENT]
    assert deleted_calls == [[["deleted_doctype", "in", list(rec.COUNTED.values())]]]
    appointment_fields = [call for call in site.list_calls if call[0] == "Appointment"]
    assert appointment_fields, "the Appointment listing was read"


def test_timeline_refuses_a_listing_at_the_page_limit_and_a_malformed_row() -> None:
    rows: dict[str, list[dict[str, Any]]] = {doctype: [] for doctype in rec.TIMELINE_FIELDS}
    rows["Appointment"] = [
        {"name": f"A{i}", "creation": "2026-12-09 09:00:00"} for i in range(1000)
    ]
    with pytest.raises(RuntimeError, match="page limit"):
        rec.timeline_records(TimelineSite(rows), object())  # type: ignore[arg-type]
    rows = {doctype: [] for doctype in rec.TIMELINE_FIELDS}
    rows["Event"] = [{"name": "E1"}]  # no creation time
    with pytest.raises(RuntimeError, match="unexpected shape"):
        rec.timeline_records(TimelineSite(rows), object())  # type: ignore[arg-type]


def test_timeline_writes_a_post_hangup_file_when_names_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows: dict[str, list[dict[str, Any]]] = {doctype: [] for doctype in rec.TIMELINE_FIELDS}
    rows["TP Call Log"] = [
        {"name": "AI-CALL-1", "creation": "2026-12-09 09:00:05", "modified": "2026-12-09 09:00:05"}
    ]
    _stub_site(monkeypatch, TimelineSite(rows))
    out = tmp_path / "record-snapshots" / "post-hangup.json"
    assert rec.main(["timeline", "--run-id", "run-1", "--out", str(out)]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["label"] == "post-hangup"
    assert data["run_id"] == "run-1"
    assert data["names"]["call_logs"] == ["AI-CALL-1"]
    assert data["records"]["TP Call Log"][0]["creation"] == "2026-12-09 09:00:05"
    assert "taken_at" in data


def test_timeline_refuses_when_a_row_appears_between_the_two_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Racing(TimelineSite):
        def list_names(self, doctype: str, filters: Any, principal: Credential) -> list[str]:
            names = super().list_names(doctype, filters, principal)
            return [*names, "APMT-RACE"] if doctype == "Appointment" else names

    rows: dict[str, list[dict[str, Any]]] = {doctype: [] for doctype in rec.TIMELINE_FIELDS}
    site = Racing(rows)
    _stub_site(monkeypatch, site)
    out = tmp_path / "post-hangup.json"
    assert rec.main(["timeline", "--run-id", "run-1", "--out", str(out)]) == 1
    assert not out.exists(), "a timeline that disagrees with the snapshot is never written"


# ---- the CLI on a run folder: read-only, no network ----------------------------------------------
# ---- X-10 item 6: series-backed counters (a permanent delete leaves a gap) ----------------------
TAB = chr(9)
NL = chr(10)


def _series_rules(folder: Path) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = _report(folder)["series"]["rules"]
    return rules


def test_a_series_gap_fails_on_the_counter_rule_and_nothing_else(tmp_path: Path) -> None:
    folder = _write_case(tmp_path, "call2", "series-gap")
    assert _check(folder, "call2") == rec.EXIT_FAIL
    failing = [r["rule"] for r in _series_rules(folder) if not r["ok"]]
    assert failing and all(name.startswith("counter ''") for name in failing)
    assert _report(folder)["ordering_status"] == "PASS"


def test_missing_series_files_fail_for_both_calls(tmp_path: Path) -> None:
    for call in ("call2", "call3"):
        folder = _write_case(tmp_path, call, "series-missing")
        assert _check(folder, call) == rec.EXIT_FAIL
        details = {r.get("detail") for r in _series_rules(folder)}
        assert "file missing or unreadable" in details


def test_series_files_for_another_run_or_taken_long_before_the_snapshots_fail(
    tmp_path: Path,
) -> None:
    folder = _write_case(tmp_path, "call2", "series-run-id-mismatch")
    assert _check(folder, "call2") == rec.EXIT_FAIL
    assert "not bound to the expected run" in {r.get("detail") for r in _series_rules(folder)}
    folder = _write_case(tmp_path, "call3", "series-stale")
    assert _check(folder, "call3") == rec.EXIT_FAIL
    stale = [r for r in _series_rules(folder) if "within 300 s" in r["rule"]]
    assert stale and not stale[0]["ok"]


def test_a_pass_case_carries_series_rules_that_all_hold(tmp_path: Path) -> None:
    folder = _write_case(tmp_path, "call2", "pass")
    assert _check(folder, "call2") == rec.EXIT_PASS
    rules = _series_rules(folder)
    assert rules and all(r["ok"] for r in rules)


def test_a_created_name_outside_its_series_pattern_fails_the_series_check() -> None:
    _capture, pre, post = dryrun.build("call2", "pass")
    series_pre, series_post = dryrun.build_series("call2", "pass", pre, post)
    assert post is not None and series_post is not None
    post["names"]["appointments"] = ["APMT-NO-COUNTER"]
    result = rec.evaluate_series(series_pre, series_post, pre, post, expect_run_id=dryrun.RUN_ID)
    assert result["status"] == "FAIL"
    assert any("follow the series pattern" in r["rule"] and not r["ok"] for r in result["rules"])


def test_parse_series_rows_refuses_any_row_it_cannot_place() -> None:
    assert rec.parse_series_rows(TAB + "5" + NL + "EV" + TAB + "12" + NL) == {"": 5, "EV": 12}
    for bad in (
        "APMT-x" + TAB + "3" + NL,
        TAB + "5" + NL + TAB + "6" + NL,
        TAB + "five" + NL,
        "EV" + TAB + "1" + TAB + "extra" + NL,
    ):
        with pytest.raises(ValueError):
            rec.parse_series_rows(bad)


def test_series_snapshot_writes_a_bound_file_from_fixed_read_only_sql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen["cmd"] = cmd
        seen["input"] = kwargs.get("input")
        return subprocess.CompletedProcess(
            cmd, 0, stdout=TAB + "5" + NL + "EV" + TAB + "12" + NL, stderr=""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    out = tmp_path / "record-snapshots" / "series-pre-run.json"
    argv = [
        "series-snapshot",
        "--label",
        "pre-run",
        "--run-id",
        "run-1",
        "--site",
        "acc-demo",
        "--out",
        str(out),
    ]
    assert rec.main(argv) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["series"] == {"": 5, "EV": 12}
    assert data["run_id"] == "run-1" and data["label"] == "pre-run"
    # Round 5: the counter query's own start and finish, in milliseconds (no whole-second taken_at).
    assert "taken_at" not in data
    for key in ("query_started_at", "query_finished_at"):
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}\+00:00", data[key])
    assert seen["cmd"][:4] == ["bench", "--site", "acc-demo", "mariadb"]
    sql = str(seen["input"]).strip().rstrip(";").upper()
    assert sql.startswith("SELECT ") and "TABSERIES" in sql
    assert not any(word in sql for word in ("UPDATE", "INSERT", "DELETE", "DROP"))


def test_series_snapshot_fails_closed_with_no_file_when_bench_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="error text")

    monkeypatch.setattr(subprocess, "run", failing)
    out = tmp_path / "series-pre-run.json"
    argv = [
        "series-snapshot",
        "--label",
        "pre-run",
        "--run-id",
        "run-1",
        "--site",
        "acc-demo",
        "--out",
        str(out),
    ]
    assert rec.main(argv) == 1
    assert not out.exists()


def test_an_expected_appointment_name_may_carry_the_customer_name_with_a_space() -> None:
    assert rec.parse_expect(["appointments=APMT-Alex Rivera-0001"], set(rec.COUNTED)) == {
        "appointments": "APMT-Alex Rivera-0001"
    }
    with pytest.raises(ValueError):
        rec.parse_expect(["appointments=APMT-bad;name-0001"], set(rec.COUNTED))


# ---- round 4: series counters must bracket the call, name one site, and the residual -----------


def _window(capture: dict[str, Any] | None, post: dict[str, Any] | None) -> tuple[float, float]:
    """The ordering window on the server clock for a dry-run case (round 5): the start is the run
    start less the band, the end is the timeline's taken_at. The synthetic offset is exact."""
    assert capture is not None and post is not None
    run_start = float(capture["markers"]["run_start"]) + float(dryrun.SYNTHETIC_OFFSET_MS)
    band = float(capture["clock"]["band_ms"])
    return run_start - band, rec.utc_text_to_ms(post["taken_at"])


def test_series_pre_taken_one_second_before_the_hangup_fails_the_bracket(tmp_path: Path) -> None:
    folder = _write_case(tmp_path, "call2", "series-pre-late")
    assert _check(folder, "call2") == rec.EXIT_FAIL
    failing = [r["rule"] for r in _series_rules(folder) if not r["ok"]]
    assert rec.SERIES_PRE_WINDOW_RULE in failing
    # The 300 s pairing alone would have let it through: the window check is what catches it.
    within = [r for r in _series_rules(folder) if "within 300 s" in r["rule"]]
    assert within and within[0]["ok"]


def test_series_post_taken_twenty_seconds_before_the_hangup_fails_the_bracket(
    tmp_path: Path,
) -> None:
    folder = _write_case(tmp_path, "call3", "series-post-early")
    assert _check(folder, "call3") == rec.EXIT_FAIL
    failing = [r["rule"] for r in _series_rules(folder) if not r["ok"]]
    assert rec.SERIES_POST_WINDOW_RULE in failing


def test_series_snapshots_without_a_window_bracket_fail_closed() -> None:
    capture, pre, post = dryrun.build("call2", "pass")
    series_pre, series_post = dryrun.build_series("call2", "pass", pre, post, capture)
    assert post is not None and series_post is not None
    result = rec.evaluate_series(series_pre, series_post, pre, post, expect_run_id=dryrun.RUN_ID)
    assert result["status"] == "FAIL"
    assert any("series bracket" in r["rule"] and not r["ok"] for r in result["rules"])
    ok = rec.evaluate_series(
        series_pre,
        series_post,
        pre,
        post,
        expect_run_id=dryrun.RUN_ID,
        window=_window(capture, post),
    )
    assert ok["status"] == "PASS"


def test_series_post_from_another_site_fails_the_site_binding(tmp_path: Path) -> None:
    folder = _write_case(tmp_path, "call2", "series-other-site")
    assert _check(folder, "call2") == rec.EXIT_FAIL
    failing = [r["rule"] for r in _series_rules(folder) if not r["ok"]]
    assert "site label match: the two counter files carry the same site label" in failing
    assert (
        "site label match: counter files and record snapshots carry the same site label" in failing
    )


def test_series_files_must_match_the_record_snapshots_site() -> None:
    capture, pre, post = dryrun.build("call2", "pass")
    series_pre, series_post = dryrun.build_series("call2", "pass", pre, post, capture)
    assert pre is not None and post is not None and series_post is not None
    window = _window(capture, post)
    # The record snapshots name a different site than both counter files: refused.
    pre_other = {**pre, "site": "elsewhere"}
    result = rec.evaluate_series(
        series_pre,
        series_post,
        pre_other,
        post,
        expect_run_id=dryrun.RUN_ID,
        window=window,
    )
    assert result["status"] == "FAIL"
    failing = [r["rule"] for r in result["rules"] if not r["ok"]]
    assert (
        "site label match: counter files and record snapshots carry the same site label" in failing
    )
    # A record snapshot written before the site was recorded cannot be bound: fails closed.
    no_site = {k: v for k, v in post.items() if k != "site"}
    result = rec.evaluate_series(
        series_pre, series_post, pre, no_site, expect_run_id=dryrun.RUN_ID, window=window
    )
    assert result["status"] == "FAIL"


def test_a_series_file_without_a_site_is_malformed() -> None:
    capture, pre, post = dryrun.build("call2", "pass")
    series_pre, _series_post = dryrun.build_series("call2", "pass", pre, post, capture)
    assert series_pre is not None
    assert rec._series_problem(series_pre, "pre-run", dryrun.RUN_ID) is None
    assert (
        rec._series_problem({**series_pre, "site": ""}, "pre-run", dryrun.RUN_ID) == "site missing"
    )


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
    post = dryrun._empty_post(datetime.fromisoformat(full_post["taken_at"]))
    series_pre, series_post = dryrun.build_series("call2", "pass", pre, post, capture)
    assert series_post is not None and series_post["series"] == {}
    # The HD Ticket was numbered and then reverted: the counter is back at its pre-run value, no
    # row and no Deleted Document remain. Nothing the check reads has moved.
    result = rec.evaluate_series(
        series_pre,
        series_post,
        pre,
        post,
        expect_run_id=dryrun.RUN_ID,
        window=_window(capture, post),
    )
    assert result["status"] == "PASS"  # the residual: a PASS that is not a guarantee
    # The same window with the counter NOT reverted (a non-last or raw-SQL delete) fails.
    series_post["series"] = {"": 1}
    result = rec.evaluate_series(
        series_pre,
        series_post,
        pre,
        post,
        expect_run_id=dryrun.RUN_ID,
        window=_window(capture, post),
    )
    assert result["status"] == "FAIL"


# ---- round 5: the series window edges in milliseconds, and an older unstamped row --------------


def test_a_pre_counter_finishing_two_seconds_after_the_window_start_fails(tmp_path: Path) -> None:
    for call in ("call2", "call3"):
        folder = _write_case(tmp_path, call, "series-pre-plus-2s")
        assert _check(folder, call) == rec.EXIT_FAIL
        failing = [r["rule"] for r in _series_rules(folder) if not r["ok"]]
        assert rec.SERIES_PRE_WINDOW_RULE in failing
        assert rec.SERIES_POST_WINDOW_RULE not in failing


def test_a_post_counter_starting_two_seconds_before_the_window_end_fails(tmp_path: Path) -> None:
    folder = _write_case(tmp_path, "call3", "series-post-minus-2s")
    assert _check(folder, "call3") == rec.EXIT_FAIL
    failing = [r["rule"] for r in _series_rules(folder) if not r["ok"]]
    assert rec.SERIES_POST_WINDOW_RULE in failing
    assert rec.SERIES_PRE_WINDOW_RULE not in failing


def test_a_post_counter_between_the_hangup_and_the_timeline_end_fails(tmp_path: Path) -> None:
    """Read after the hangup but before the timeline: the tail of the window is not covered."""
    for call in ("call2", "call3"):
        folder = _write_case(tmp_path, call, "series-post-between")
        assert _check(folder, call) == rec.EXIT_FAIL
        failing = [r["rule"] for r in _series_rules(folder) if not r["ok"]]
        assert rec.SERIES_POST_WINDOW_RULE in failing


def test_the_window_edges_are_checked_to_the_millisecond() -> None:
    """Whole seconds would hide these: 400 ms late on the pre side, 1 ms early on the post side."""
    capture, pre, post = dryrun.build("call2", "pass")
    series_pre, series_post = dryrun.build_series("call2", "pass", pre, post, capture)
    assert pre is not None and post is not None and series_pre is not None and series_post
    window = _window(capture, post)
    window_start, window_end = window

    def at_ms(ms: float) -> str:
        return dryrun._utc_iso(dryrun._from_ms(int(ms)))

    def verdict(sp: dict[str, Any], spost: dict[str, Any]) -> str:
        result = rec.evaluate_series(
            sp, spost, pre, post, expect_run_id=dryrun.RUN_ID, window=window
        )
        status: str = result["status"]
        return status

    assert verdict(series_pre, series_post) == "PASS"
    late_pre = {**series_pre, "query_finished_at": at_ms(window_start + 400)}
    assert verdict(late_pre, series_post) == "FAIL"
    early_post = {**series_post, "query_started_at": at_ms(window_end - 1)}
    assert verdict(series_pre, early_post) == "FAIL"


def test_the_series_window_fails_closed_on_a_missing_or_non_numeric_bound() -> None:
    assert rec._series_window(None) is None
    assert rec._series_window({"start_server_ms": 1.0}) is None
    assert rec._series_window({"start_server_ms": "1", "end_server_ms": 2.0}) is None
    assert rec._series_window({"start_server_ms": True, "end_server_ms": 2.0}) is None
    assert rec._series_window({"start_server_ms": 3.0, "end_server_ms": 2.0}) is None
    assert rec._series_window({"start_server_ms": 1.0, "end_server_ms": 2.0}) == (1.0, 2.0)


def test_a_series_snapshot_with_a_finish_before_its_start_or_no_query_times_is_malformed() -> None:
    capture, pre, post = dryrun.build("call2", "pass")
    series_pre, _series_post = dryrun.build_series("call2", "pass", pre, post, capture)
    assert series_pre is not None
    swapped = {
        **series_pre,
        "query_started_at": series_pre["query_finished_at"],
        "query_finished_at": series_pre["query_started_at"],
    }
    assert rec._series_problem(swapped, "pre-run", dryrun.RUN_ID) == (
        "query finished before it started"
    )
    no_finish = {k: v for k, v in series_pre.items() if k != "query_finished_at"}
    assert rec._series_problem(no_finish, "pre-run", dryrun.RUN_ID) == (
        "query times missing or malformed"
    )


def test_an_older_unstamped_consumed_row_beside_a_valid_anchor_fails(tmp_path: Path) -> None:
    dryrun.run(tmp_path)
    report = _report(tmp_path / "call2-anchor-older-unstamped-consumed", "records-ordering.json")
    assert report["status"] == "FAIL"
    failing = [r["rule"] for r in report["rules"] if not r["ok"]]
    assert "every confirmed or consumed AI Confirmation in window carries confirmed_at" in failing
    # The valid anchor is still the one and only anchor; the older row is named, not counted as one.
    assert ANCHOR_RULE not in failing
    assert report["anchor"] == "server"
