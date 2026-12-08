"""X-10 post-call Hub-side ordering proof: clock offset, ordering rules, timeline read, dry run.

No network: every site read is a stub. The fixture folder holds captures written by the Node dry run
(agent/tests/voice/harness/ordering-dry-run.mjs), so the JS and Python sides share one schema."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import acc_voice_ordering_dryrun as dryrun
import acc_voice_records as rec
from acc_config import Credential

FIXTURES = Path(__file__).parent / "fixtures" / "voice_ordering"
READBACK_USER = "acc.readback@example.test"
RECEPTIONIST_USER = "ai.receptionist@example.test"


def _sample(
    offset: int, rtt: int = 80, uncertainty: int = 540, phase: str = "start"
) -> dict[str, Any]:
    return {"phase": phase, "offset_ms": offset, "rtt_ms": rtt, "uncertainty_ms": uncertainty}


# ---- clock: the same verdicts as lib/timing.mjs summarizeClock -------------------------------


def test_clock_ok_uses_the_mean_offset_and_reports_the_drift() -> None:
    out = rec.clock_summary(_sample(1000), _sample(1400, phase="end"))
    assert out["status"] == "OK"
    assert out["offset_ms"] == 1200
    assert out["drift_ms"] == 400


def test_clock_drift_of_exactly_the_tolerance_is_ok_and_one_more_is_drift() -> None:
    assert rec.clock_summary(_sample(0), _sample(3000, phase="end"))["status"] == "OK"
    assert rec.clock_summary(_sample(0), _sample(3001, phase="end"))["status"] == "DRIFT"


@pytest.mark.parametrize(
    "start,end",
    [
        (None, _sample(0, phase="end")),
        (_sample(0), None),
        ({"phase": "start", "error": "no usable Date header"}, _sample(0, phase="end")),
        (
            {"phase": "start", "offset_ms": 0, "rtt_ms": 80},
            _sample(0, phase="end"),
        ),  # no uncertainty
        ("not a sample", _sample(0, phase="end")),
    ],
)
def test_clock_missing_or_unusable_samples_are_never_ok(start: Any, end: Any) -> None:
    assert rec.clock_summary(start, end)["status"] == "MISSING"


def test_clock_round_trip_above_tolerance_is_unreliable() -> None:
    assert (
        rec.clock_summary(_sample(0, rtt=3001), _sample(0, phase="end"))["status"] == "UNRELIABLE"
    )


def test_clock_offset_rounds_half_up_like_the_harness() -> None:
    assert (
        rec.clock_summary(_sample(1), _sample(2, phase="end"))["offset_ms"] == 2
    )  # (1+2)/2 = 1.5 -> 2


# ---- ordering comparisons ---------------------------------------------------------------------


def test_harness_against_server_inside_the_band_is_inconclusive() -> None:
    assert rec.order_of(10_000, 10_000 + 3000, same_clock=False) == "inconclusive"  # exactly T
    assert rec.order_of(10_000 + 3001, 10_000, same_clock=False) == "after"
    assert rec.order_of(10_000, 10_000 + 3001, same_clock=False) == "before"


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


def test_the_dry_run_has_every_case_and_each_is_as_expected(tmp_path: Path) -> None:
    results = dryrun.run(tmp_path)
    assert len(results) == len(dryrun.CALL2_MODES) + len(dryrun.CALL3_MODES) == 20
    assert [r["as_expected"] for r in results] == [True] * 20, results
    assert {r["mode"] for r in results if r["call"] == "call2"} == set(dryrun.CALL2_MODES)
    assert {r["mode"] for r in results if r["call"] == "call3"} == set(dryrun.CALL3_MODES)


def test_the_pass_case_is_proved_by_the_server_anchor(tmp_path: Path) -> None:
    dryrun.run(tmp_path)
    report = json.loads(
        (tmp_path / "call2-pass" / "records-ordering.json").read_text(encoding="utf-8")
    )
    assert report["status"] == "PASS"
    assert report["anchor"] == "server"


def test_the_harness_only_fallback_cannot_pass_a_booking_inside_the_band(tmp_path: Path) -> None:
    """A booking written about the click time, with no server anchor, is inconclusive: it fails."""
    dryrun.run(tmp_path)
    report = json.loads(
        (tmp_path / "call2-anchor-in-band-harness" / "records-ordering.json").read_text(
            encoding="utf-8"
        )
    )
    assert report["status"] == "FAIL"
    assert report["anchor"] == "harness"
    assert any("inconclusive" in r["detail"] for r in report["rules"] if not r["ok"])


def test_a_missing_ordering_capture_fails_with_no_rules_evaluated() -> None:
    report = rec.evaluate_ordering("call2", None, None, None)
    assert report["status"] == "FAIL"
    assert "prerequisite failed" in report["note"]


def test_evaluate_ordering_refuses_an_unknown_call() -> None:
    with pytest.raises(ValueError):
        rec.evaluate_ordering("call1", {}, {}, {})


def test_the_node_dry_run_capture_has_the_schema_and_clock_the_checker_reads() -> None:
    """Cross-language check: a capture the harness wrote (ordering-dry-run.mjs) is read here."""
    for name, markers in (
        ("call2", rec.ORDERING_MARKERS["call2"]),
        ("call3", rec.ORDERING_MARKERS["call3"]),
    ):
        capture = json.loads(
            (FIXTURES / f"node-dry-run-{name}-capture.json").read_text(encoding="utf-8")
        )
        assert capture["schema"] == rec.ORDERING_SCHEMA
        assert capture["tolerance_s"] == rec.ORDERING_TOLERANCE_S
        assert capture["min_gap_ms"] == rec.ORDERING_MIN_GAP_MS
        assert set(markers) <= set(capture["markers"]), (
            f"{name}: harness capture lacks a marker the checker needs"
        )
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

    settings = SimpleNamespace(base_url="http://127.0.0.1:1", credential=lambda role: object())
    monkeypatch.setattr(rec, "load_settings", lambda *a, **k: settings)
    monkeypatch.setattr(rec, "AcceptanceClient", Stub)
    monkeypatch.setenv("ACC_RECEPTIONIST_USER", RECEPTIONIST_USER)
    monkeypatch.delenv("ACC_READBACK_USER", raising=False)


def test_timeline_listing_asks_for_creation_times_and_the_deleted_document_filter() -> None:
    rows = {doctype: [] for doctype in rec.TIMELINE_FIELDS}
    site = TimelineSite(rows)
    out = rec.timeline_records(site, object())  # type: ignore[arg-type]
    assert set(out["records"]) == set(rec.TIMELINE_FIELDS)
    deleted_calls = [f for d, f in site.list_calls if d == rec.DELETED_DOCUMENT]
    assert deleted_calls == [[["deleted_doctype", "in", list(rec.COUNTED.values())]]]
    appointment_fields = [call for call in site.list_calls if call[0] == "Appointment"]
    assert appointment_fields, "the Appointment listing was read"


def test_timeline_refuses_a_listing_at_the_page_limit_and_a_malformed_row() -> None:
    rows = {doctype: [] for doctype in rec.TIMELINE_FIELDS}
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
    rows = {doctype: [] for doctype in rec.TIMELINE_FIELDS}
    rows["TP Call Log"] = [
        {"name": "AI-CALL-1", "creation": "2026-12-09 09:00:05", "modified": "2026-12-09 09:00:05"}
    ]
    _stub_site(monkeypatch, TimelineSite(rows))
    out = tmp_path / "record-snapshots" / "post-hangup.json"
    assert rec.main(["timeline", "--out", str(out)]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["label"] == "post-hangup"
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

    rows = {doctype: [] for doctype in rec.TIMELINE_FIELDS}
    site = Racing(rows)
    _stub_site(monkeypatch, site)
    out = tmp_path / "post-hangup.json"
    assert rec.main(["timeline", "--out", str(out)]) == 1
    assert not out.exists(), "a timeline that disagrees with the snapshot is never written"


# ---- the CLI on a run folder: read-only, no network ----------------------------------------------


def test_the_ordering_command_reads_the_folder_and_writes_the_report(tmp_path: Path) -> None:
    dryrun.run(tmp_path)
    assert rec.main(["ordering", "--run-dir", str(tmp_path / "call3-pass"), "--call", "call3"]) == 0
    assert (
        rec.main(
            ["ordering", "--run-dir", str(tmp_path / "call2-clock-missing"), "--call", "call2"]
        )
        == 1
    )
    assert (
        json.loads((tmp_path / "call3-pass" / "records-ordering.json").read_text(encoding="utf-8"))[
            "status"
        ]
        == "PASS"
    )


def test_the_ordering_command_needs_no_site_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read-only and offline: the command never loads site settings or builds a client."""

    def refuse(*a: Any, **k: Any) -> None:
        raise AssertionError("ordering must not load site settings")

    monkeypatch.setattr(rec, "load_settings", refuse)
    monkeypatch.setattr(rec, "AcceptanceClient", refuse)
    dryrun.run(tmp_path)
    assert rec.main(["ordering", "--run-dir", str(tmp_path / "call2-pass"), "--call", "call2"]) == 0
