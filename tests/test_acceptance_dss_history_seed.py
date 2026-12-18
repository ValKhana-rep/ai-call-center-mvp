"""DSS history seed (S3-15): offline tests on InMemoryBackend with a fixed clock.

The fixture arithmetic is proven through the same bucketing algorithm as mis.staffing_rows. The
live report is checked by `verify` on Preview only. Nothing here opens a site or a socket.
"""

from __future__ import annotations

import ast
import datetime as dt
import json
from pathlib import Path

import pytest

from acc_dss_history_seed import (
    DOCTYPE,
    EXPECTED_DEFAULT,
    EXPECTED_ROW_COUNT,
    PREVIEW_MARKER_KEY,
    PREVIEW_MARKER_VALUE,
    REF_PREFIX,
    REF_RE,
    SEED_SERVICE_USER,
    SEED_TAG,
    InMemoryBackend,
    SeedRefused,
    SeedRow,
    apply_remove,
    apply_seed,
    compare_rows,
    expected_rows,
    generate_rows,
    local_to_utc_naive,
    main,
    note_kind_of,
    plan_seed,
    report_date,
    require_preview,
    staffing_from_rows,
    verify,
    window_for,
)

SITE = "preview-site.example.test"
ANCHOR = dt.date(2026, 12, 2)  # Wednesday -> window [2026-11-02, 2026-11-30)
ANCHOR_TEXT = "2026-12-02"
NOW = dt.datetime(2026, 12, 18, 15, 0, tzinfo=dt.UTC)
TODAY = dt.date(2026, 12, 18)
REPO_ROOT = Path(__file__).resolve().parents[1]
MIS_PATH = REPO_ROOT / "apps" / "ai_call_center" / "ai_call_center" / "mis.py"
MIS_TEST_PATH = REPO_ROOT / "apps" / "ai_call_center" / "ai_call_center" / "tests" / "test_mis.py"
SCRIPT_PATH = REPO_ROOT / "scripts" / "acceptance" / "acc_dss_history_seed.py"

DAY_START = local_to_utc_naive(dt.date(2026, 11, 10), dt.time(10, 0), 0)

# The same table as test_mis.S3_15_EXPECTED (without the note_kind column).
MIS_PIN_LINES = (
    '("Monday", 4, 4, 144, 36.0, 20.0, 0.5, 360.0, 1),',
    '("Tuesday", 4, 4, 160, 40.0, 15.0, 0.75, 450.0, 2),',
    '("Wednesday", 4, 2, 48, 12.0, 30.0, 0.5, 180.0, 1),',
    '("Thursday", 4, 1, 30, None, None, None, None, None),',
    '("Friday", 4, 4, 360, 90.0, 12.0, 0.5, 540.0, 2),',
    '("Saturday", 4, 4, 40, None, None, None, None, None),',
    '("Sunday", 4, 0, 0, None, None, None, None, None),',
)


def _backend(fail_insert_at: int | None = None) -> InMemoryBackend:
    return InMemoryBackend(
        site=SITE,
        config={PREVIEW_MARKER_KEY: PREVIEW_MARKER_VALUE},
        fail_insert_at=fail_insert_at,
    )


def _marker(tmp_path: Path, taken: dt.datetime | None = None, site: str = SITE) -> str:
    when = NOW - dt.timedelta(hours=1) if taken is None else taken
    path = tmp_path / f"marker-{site}-{when:%Y%m%d%H%M%S}.json"
    path.write_text(
        json.dumps({"site": site, "taken_at": when.strftime("%Y-%m-%dT%H:%M:%SZ")}),
        encoding="utf-8",
    )
    return str(path)


def _mappings(rows: list[SeedRow]) -> list[dict[str, object]]:
    return [
        {"started_at": r.started_at, "ended_at": r.ended_at, "outcome": r.outcome} for r in rows
    ]


def _as_tuple(row: dict[str, object]) -> tuple[object, ...]:
    keys = (
        "weekday",
        "comparable_days",
        "days_with_data",
        "sample_sessions",
        "expected_interactions",
        "mean_handling_minutes",
        "human_fraction",
        "workload_minutes",
        "suggested_staff",
        "note_kind",
    )
    return tuple(row[k] for k in keys)


def _seeded(backend: InMemoryBackend) -> InMemoryBackend:
    report = apply_seed(backend, ANCHOR, TODAY)
    assert report["ok"] is True
    return backend


def _run(
    argv: list[str],
    backend: InMemoryBackend,
    clock: dt.datetime = NOW,
) -> int:
    return main(argv, backend_factory=lambda _site: backend, clock=lambda: clock)


def _last_json(capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    out = capsys.readouterr().out.strip().splitlines()
    loaded: dict[str, object] = json.loads(out[-1])
    return loaded


# --- fixture and arithmetic -------------------------------------------------------------------


def test_window_matches_mis_rule() -> None:
    assert window_for(ANCHOR) == (dt.date(2026, 11, 2), dt.date(2026, 11, 30))
    monday = dt.date(2026, 11, 30)
    start, end = window_for(monday)
    assert end == monday
    assert start.weekday() == 0
    assert (end - start).days == 28


def test_generate_rows_counts_and_refs() -> None:
    rows = generate_rows(ANCHOR)
    assert len(rows) == EXPECTED_ROW_COUNT == 790
    assert sum(1 for r in rows if r.ended_at is not None) == 782
    refs = [r.ref for r in rows]
    assert len(set(refs)) == len(refs)
    indices: list[int] = []
    for ref in refs:
        match = REF_RE.fullmatch(ref)
        assert match is not None
        assert match.group(1) == "20261202"
        indices.append(int(match.group(2)))
    assert indices == list(range(790))


def test_generate_rows_deterministic() -> None:
    assert generate_rows(ANCHOR) == generate_rows(ANCHOR)


def test_rows_inside_window_and_jamaica_days() -> None:
    start, end = window_for(ANCHOR)
    for row in generate_rows(ANCHOR):
        day = report_date(row.started_at)
        assert start <= day < end
        assert day.weekday() in range(6)  # Sunday has no data
        assert 13 <= row.started_at.hour <= 23


def test_expected_rows_equal_pinned_table() -> None:
    assert tuple(_as_tuple(r) for r in expected_rows()) == EXPECTED_DEFAULT


def test_generated_rows_reproduce_fixture_arithmetic() -> None:
    window = window_for(ANCHOR)
    actual = staffing_from_rows(_mappings(generate_rows(ANCHOR)), window)
    assert compare_rows(actual, expected_rows()) == []


def test_hand_arithmetic() -> None:
    actual = staffing_from_rows(_mappings(generate_rows(ANCHOR)), window_for(ANCHOR))
    rows = {r["weekday"]: r for r in actual}
    assert rows["Monday"]["workload_minutes"] == 360.0
    assert rows["Monday"]["suggested_staff"] == 1
    assert rows["Tuesday"]["workload_minutes"] == 450.0
    assert rows["Tuesday"]["suggested_staff"] == 2
    assert rows["Wednesday"]["expected_interactions"] == 12.0
    assert rows["Friday"]["human_fraction"] == 0.5
    assert rows["Friday"]["sample_sessions"] == 360
    assert rows["Friday"]["workload_minutes"] == 540.0
    assert rows["Friday"]["suggested_staff"] == 2
    assert rows["Thursday"]["note_kind"] == "insufficient_days"
    assert rows["Sunday"]["note_kind"] == "insufficient_days"
    assert rows["Saturday"]["note_kind"] == "no_known_outcome"
    peak = max(r["suggested_staff"] or 0 for r in rows.values())
    assert peak == 2


def test_compare_rows_detects_drift() -> None:
    actual = staffing_from_rows(_mappings(generate_rows(ANCHOR)), window_for(ANCHOR))
    for row in actual:
        if row["weekday"] == "Friday":
            row["suggested_staff"] = 3
    assert compare_rows(actual, expected_rows()) == ["Friday.suggested_staff"]
    assert note_kind_of("") == "ok"
    fewer = "no recommendation: fewer than 2 comparable days with completed sessions"
    unknown = "no recommendation: no session with a known final outcome"
    assert note_kind_of(fewer) == "insufficient_days"
    assert note_kind_of(unknown) == "no_known_outcome"


# --- guards -----------------------------------------------------------------------------------


def test_site_guard_refuses_non_preview() -> None:
    with pytest.raises(SeedRefused) as missing:
        require_preview(InMemoryBackend(SITE, {}), SITE)
    assert missing.value.code == "not_preview"
    with pytest.raises(SeedRefused) as demo:
        require_preview(InMemoryBackend(SITE, {PREVIEW_MARKER_KEY: "demo"}), SITE)
    assert demo.value.code == "not_preview"
    with pytest.raises(SeedRefused) as mismatch:
        require_preview(
            InMemoryBackend("other.example.test", {PREVIEW_MARKER_KEY: "preview"}), SITE
        )
    assert mismatch.value.code == "site_mismatch"


@pytest.mark.parametrize(
    "argv",
    [
        ["seed", "--site", SITE, "--anchor-date", ANCHOR_TEXT],
        ["seed", "--site", SITE, "--anchor-date", ANCHOR_TEXT, "--apply", "--confirm-site", SITE],
        ["remove", "--site", SITE],
        ["verify", "--site", SITE, "--anchor-date", ANCHOR_TEXT],
    ],
)
def test_non_preview_site_refused_before_any_write(
    argv: list[str], capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    backend = InMemoryBackend(SITE, {PREVIEW_MARKER_KEY: "demo"})
    full = [*argv, "--backup-marker", _marker(tmp_path)] if "--apply" in argv else argv
    assert _run(full, backend) == 2
    assert _last_json(capsys) == {"ok": False, "refused": "not_preview"}
    assert backend.writes == []
    assert backend.commits == 0


def test_site_arg_and_confirm(capsys: pytest.CaptureFixture[str]) -> None:
    backend = _backend()
    assert _run(["seed", "--site", "bad site!", "--anchor-date", ANCHOR_TEXT], backend) == 2
    assert _last_json(capsys) == {"ok": False, "refused": "site_name"}
    assert _run(["seed", "--site", SITE, "--anchor-date", ANCHOR_TEXT, "--apply"], backend) == 2
    assert _last_json(capsys) == {"ok": False, "refused": "confirm_site"}
    assert backend.writes == []


def test_apply_requires_fresh_marker(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = ["seed", "--site", SITE, "--anchor-date", ANCHOR_TEXT, "--apply", "--confirm-site", SITE]
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("not json", encoding="utf-8")
    cases: list[tuple[list[str], str]] = [
        (base, "marker_missing"),
        ([*base, "--backup-marker", str(tmp_path / "absent.json")], "marker_missing"),
        ([*base, "--backup-marker", _marker(tmp_path, site="other.example.test")], "marker_site"),
        (
            [*base, "--backup-marker", _marker(tmp_path, taken=NOW - dt.timedelta(hours=7))],
            "marker_stale",
        ),
        (
            [*base, "--backup-marker", _marker(tmp_path, taken=NOW + dt.timedelta(hours=1))],
            "marker_future",
        ),
        ([*base, "--backup-marker", str(bad_json)], "marker_format"),
    ]
    for argv, code in cases:
        backend = _backend()
        assert _run(argv, backend) == 2
        assert _last_json(capsys) == {"ok": False, "refused": code}
        assert backend.writes == []
        assert backend.commits == 0


def test_dry_run_writes_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    backend = _backend()
    assert _run(["seed", "--site", SITE, "--anchor-date", ANCHOR_TEXT], backend) == 0
    report = _last_json(capsys)
    assert report["mode"] == "plan"
    expected_counts = {"create": 790, "existing": 0, "tagged_existing": 0, "total_expected": 790}
    assert report["counts"] == expected_counts
    assert backend.writes == []
    assert backend.commits == 0


def test_apply_creates_tags_and_commits_once() -> None:
    backend = _seeded(_backend())
    assert len(backend.sessions) == 790
    assert all(tags == {SEED_TAG} for tags in backend.tags.values())
    assert backend.commits == 1
    assert {doctype for doctype, _op in backend.writes} <= {DOCTYPE, "Tag Link"}


def test_apply_is_idempotent() -> None:
    backend = _seeded(_backend())
    again = apply_seed(backend, ANCHOR, TODAY)
    assert again["ok"] is True
    assert again["counts"]["create"] == 0
    assert again["counts"]["existing"] == 790
    assert len(backend.sessions) == 790


def test_refuses_other_anchor_and_non_empty_window(capsys: pytest.CaptureFixture[str]) -> None:
    backend = _seeded(_backend())
    later = ANCHOR + dt.timedelta(days=7)
    report = plan_seed(backend, later, TODAY)
    assert "seed_present_other_anchor" in report["problems"]
    assert report["ok"] is False

    fresh = _backend()
    fresh.add_session(
        "real-1",
        None,
        local_to_utc_naive(dt.date(2026, 11, 10), dt.time(10, 0), 0),
        local_to_utc_naive(dt.date(2026, 11, 10), dt.time(10, 30), 0),
        "resolved_by_ai",
    )
    assert _run(["seed", "--site", SITE, "--anchor-date", ANCHOR_TEXT], fresh) == 1
    assert _last_json(capsys)["problems"] == ["window_not_empty"]
    assert fresh.writes == []


def test_refuses_future_window(capsys: pytest.CaptureFixture[str]) -> None:
    backend = _backend()
    early = dt.datetime(2026, 11, 29, 12, 0, tzinfo=dt.UTC)
    assert _run(["seed", "--site", SITE, "--anchor-date", ANCHOR_TEXT], backend, early) == 2
    assert _last_json(capsys) == {"ok": False, "refused": "window_not_past"}


def test_insert_failure_rolls_back() -> None:
    backend = _backend(fail_insert_at=5)
    report = apply_seed(backend, ANCHOR, TODAY)
    assert report["ok"] is False
    assert report["problems"] == ["insert_failed:RuntimeError"]
    assert backend.sessions == {}
    assert backend.commits == 0
    assert backend.rollbacks >= 1


# --- verify -----------------------------------------------------------------------------------


def test_verify_pass_after_apply(capsys: pytest.CaptureFixture[str]) -> None:
    backend = _seeded(_backend())
    report = verify(backend, ANCHOR, None)
    assert report["ok"] is True
    assert all(report["checks"].values())
    assert report["mismatches"] == []
    assert _run(["verify", "--site", SITE, "--anchor-date", ANCHOR_TEXT], backend) == 0
    assert _last_json(capsys)["ok"] is True


def test_verify_fails_with_foreign_session(capsys: pytest.CaptureFixture[str]) -> None:
    backend = _seeded(_backend())
    backend.add_session(
        "real-2",
        None,
        local_to_utc_naive(dt.date(2026, 11, 10), dt.time(10, 0), 0),
        local_to_utc_naive(dt.date(2026, 11, 10), dt.time(10, 30), 0),
        "resolved_by_ai",
    )
    report = verify(backend, ANCHOR, None)
    assert report["checks"]["window_has_only_seed"] is False
    assert report["checks"]["report_staffing"] is False
    assert report["ok"] is False
    assert _run(["verify", "--site", SITE, "--anchor-date", ANCHOR_TEXT], backend) == 1
    assert _last_json(capsys)["ok"] is False


def test_verify_kpi_window() -> None:
    backend = _seeded(_backend())
    clear = verify(backend, ANCHOR, (dt.date(2026, 11, 30), dt.date(2026, 12, 6)))
    assert clear["checks"]["kpi_window_clear"] is True
    touching = verify(backend, ANCHOR, (dt.date(2026, 11, 29), dt.date(2026, 12, 6)))
    assert touching["checks"]["kpi_window_clear"] is False
    with pytest.raises(SeedRefused) as refused:
        verify(backend, ANCHOR, (dt.date(2026, 12, 6), dt.date(2026, 11, 30)))
    assert refused.value.code == "kpi_range"


def test_verify_kpi_arguments_must_pair(capsys: pytest.CaptureFixture[str]) -> None:
    backend = _seeded(_backend())
    argv = ["verify", "--site", SITE, "--anchor-date", ANCHOR_TEXT, "--kpi-from", "2026-11-30"]
    assert _run(argv, backend) == 2
    assert _last_json(capsys) == {"ok": False, "refused": "kpi_range"}


# --- remove -----------------------------------------------------------------------------------


def test_remove_deletes_only_seed_rows() -> None:
    backend = _seeded(_backend())
    backend.add_session("other-1", None, DAY_START, None, None)
    backend.tags["other-1"] = {"azure-haven-synthetic"}
    backend.add_session("real-1", None, DAY_START, None, "resolved_by_ai")
    report = apply_remove(backend)
    assert report["ok"] is True
    assert report["counts"] == {"removable": 790, "removed": 790, "remaining": 0}
    assert set(backend.sessions) == {"other-1", "real-1"}


def test_remove_fails_closed_on_foreign_tag() -> None:
    backend = _backend()
    backend.add_session("foreign-1", None, DAY_START, None, None, tagged=True)
    backend.add_session(
        "pref-1",
        f"{REF_PREFIX}20261202-0001",
        DAY_START,
        None,
        None,
        tagged=False,
        service_user=SEED_SERVICE_USER,
    )
    report = apply_remove(backend)
    assert report["ok"] is False
    assert report["problems"] == ["foreign_tagged", "untagged_prefixed"]
    assert report["counts"]["removed"] == 0
    assert set(backend.sessions) == {"foreign-1", "pref-1"}


def test_remove_cli_dry_run_then_apply(tmp_path: Path) -> None:
    backend = _seeded(_backend())
    assert _run(["remove", "--site", SITE], backend) == 0
    assert len(backend.sessions) == 790
    marker = _marker(tmp_path)
    argv = ["remove", "--site", SITE, "--apply", "--confirm-site", SITE, "--backup-marker", marker]
    assert _run(argv, backend) == 0
    assert backend.sessions == {}


# --- output and module shape ------------------------------------------------------------------


def test_output_has_no_values(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    backend = _backend()
    marker = _marker(tmp_path)
    runs = [
        ["seed", "--site", SITE, "--anchor-date", ANCHOR_TEXT],
        [
            "seed",
            "--site",
            SITE,
            "--anchor-date",
            ANCHOR_TEXT,
            "--apply",
            "--confirm-site",
            SITE,
            "--backup-marker",
            marker,
        ],
        ["verify", "--site", SITE, "--anchor-date", ANCHOR_TEXT],
        ["remove", "--site", SITE],
    ]
    forbidden = [SEED_SERVICE_USER, "mem-", f"{REF_PREFIX}20261202", PREVIEW_MARKER_VALUE, SITE]
    for argv in runs:
        assert _run(argv, backend) in (0, 1)
        out = capsys.readouterr().out
        for token in forbidden:
            assert token not in out
        parsed = json.loads(out)
        assert list(parsed) == sorted(parsed)


def test_module_is_stdlib_only_and_pipe_safe() -> None:
    source = SCRIPT_PATH.read_text(encoding="utf-8")
    allowed = {
        "__future__",
        "argparse",
        "collections.abc",
        "contextlib",
        "dataclasses",
        "datetime",
        "importlib",
        "json",
        "math",
        "pathlib",
        "re",
        "sys",
        "typing",
    }
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.Import):
            names = {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            names = {node.module or ""}
        else:
            continue
        assert names <= allowed, names
    assert "__file__" not in source


def test_mirrors_mis_constants() -> None:
    text = MIS_PATH.read_text(encoding="utf-8")
    for line in (
        "HISTORY_WEEKS = 4",
        "MIN_COMPARABLE_DAYS = 2",
        "DEFAULT_SHIFT_MINUTES = 480",
        "DEFAULT_TARGET_UTILIZATION = 0.75",
        'KNOWN_FINAL_OUTCOMES = ("resolved_by_ai", "escalated", "unresolved", "abandoned")',
    ):
        assert line in text


def test_mis_pin_matches() -> None:
    text = MIS_TEST_PATH.read_text(encoding="utf-8")
    assert "S3_15_EXPECTED = (" in text
    for line in MIS_PIN_LINES:
        assert line in text
