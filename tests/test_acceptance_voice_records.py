"""Post-hoc record checks for the voice harness (call 1): offline, no site, no credentials."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import acc_voice_records
from acc_config import Credential
from acc_voice_records import (
    POSTHOC_CALL_LOG_CREATED_CALL1,
    POSTHOC_NO_CREATE_CALL1,
    POSTHOC_NO_EDIT_CALL1,
    collect_posthoc_counts,
    evaluate_posthoc,
    main,
    valid_window_ts,
)

START = "2026-12-08 01:44:00"
END = "2026-12-08 01:56:00"
READBACK = Credential("readback", "k-test", "s-test")


class FakeCounts:
    """Returns a fixed count per (doctype, kind); records every call for inspection."""

    def __init__(self, created: dict[str, int], edited: dict[str, int] | None = None) -> None:
        self.created = created
        self.edited = edited or {}
        self.calls: list[tuple[str, Any]] = []

    def get_count(self, doctype: str, filters: Any, principal: Credential) -> int:
        assert principal is READBACK
        self.calls.append((doctype, filters))
        if any(f[0] == "modified" for f in filters):
            return self.edited.get(doctype, 0)
        return self.created.get(doctype, 0)


def _clean_counts() -> dict[str, Any]:
    created = dict.fromkeys(POSTHOC_NO_CREATE_CALL1, 0)
    created["TP Call Log"] = POSTHOC_CALL_LOG_CREATED_CALL1
    edited = dict.fromkeys(POSTHOC_NO_EDIT_CALL1, 0)
    return {"created_in_window": created, "edited_existing_in_window": edited}


def test_clean_call1_window_passes() -> None:
    report = evaluate_posthoc(_clean_counts(), "call1")
    assert report["status"] == "PASS"
    assert all(r["ok"] for r in report["results"])


@pytest.mark.parametrize("doctype", POSTHOC_NO_CREATE_CALL1)
def test_any_creation_of_a_mutable_doctype_fails(doctype: str) -> None:
    counts = _clean_counts()
    counts["created_in_window"][doctype] = 1
    report = evaluate_posthoc(counts, "call1")
    assert report["status"] == "FAIL"
    failing = [r["rule"] for r in report["results"] if not r["ok"]]
    assert failing == [f"created in window: {doctype}"]


def test_missing_call_log_fails() -> None:
    counts = _clean_counts()
    counts["created_in_window"]["TP Call Log"] = 0
    report = evaluate_posthoc(counts, "call1")
    assert report["status"] == "FAIL"
    assert [r["rule"] for r in report["results"] if not r["ok"]] == [
        "created in window: TP Call Log"
    ]


def test_two_call_logs_fail_because_only_one_call_ran() -> None:
    counts = _clean_counts()
    counts["created_in_window"]["TP Call Log"] = 2
    assert evaluate_posthoc(counts, "call1")["status"] == "FAIL"


def test_edit_to_pre_existing_ticket_fails() -> None:
    counts = _clean_counts()
    counts["edited_existing_in_window"]["HD Ticket"] = 1
    report = evaluate_posthoc(counts, "call1")
    assert report["status"] == "FAIL"
    assert [r["rule"] for r in report["results"] if not r["ok"]] == [
        "edited existing in window: HD Ticket"
    ]


def test_collect_uses_creation_and_modified_windows_and_only_get_count() -> None:
    fake = FakeCounts(created={"TP Call Log": 1})
    counts = collect_posthoc_counts(fake, READBACK, START, END)
    assert counts["created_in_window"]["TP Call Log"] == 1
    creations = [f for d, f in fake.calls if not any(x[0] == "modified" for x in f)]
    assert len(creations) == len(POSTHOC_NO_CREATE_CALL1) + 1
    assert creations[0] == [["creation", ">=", START], ["creation", "<", END]]
    edits = [f for _, f in fake.calls if any(x[0] == "modified" for x in f)]
    assert len(edits) == len(POSTHOC_NO_EDIT_CALL1)
    # Pre-existing means created before the window, so an edit is not a creation.
    assert ["creation", "<", START] in edits[0]


@pytest.mark.parametrize(
    "value",
    ["2026-12-08T01:44:00Z", "2026-12-08 01:44", "08/12/2026 01:44:00", "", "2026-12-08 01:44:00 "],
)
def test_window_timestamps_must_be_site_clock_format(value: str) -> None:
    with pytest.raises(ValueError):
        valid_window_ts(value)


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2026-02-30 01:44:00", "2026-03-01 01:44:00"),
        (START, "2026-02-30 01:56:00"),
        ("2026-12-08 25:00:00", END),
    ],
)
def test_impossible_calendar_timestamp_is_rejected(start: str, end: str) -> None:
    fake = FakeCounts(created={})
    with pytest.raises(ValueError):
        collect_posthoc_counts(fake, READBACK, start, end)
    assert fake.calls == []


def test_inverted_window_is_rejected_before_any_count() -> None:
    fake = FakeCounts(created={})
    with pytest.raises(ValueError, match="earlier than"):
        collect_posthoc_counts(fake, READBACK, END, START)
    assert fake.calls == []


def test_zero_width_window_is_rejected_before_any_count() -> None:
    fake = FakeCounts(created={})
    with pytest.raises(ValueError, match="earlier than"):
        collect_posthoc_counts(fake, READBACK, START, START)
    assert fake.calls == []


def test_bad_window_never_reaches_the_site() -> None:
    fake = FakeCounts(created={})
    with pytest.raises(ValueError):
        collect_posthoc_counts(fake, READBACK, "2026-12-08T01:44:00Z", END)
    assert fake.calls == []


def test_postcheck_fails_closed_when_site_unreachable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class Unreachable:
        def __init__(self, base_url: str) -> None:
            self.base_url = base_url

        def get_count(self, doctype: str, filters: Any, principal: Credential) -> int:
            raise RuntimeError("count request could not reach the site")

    settings = SimpleNamespace(base_url="http://127.0.0.1:1", credential=lambda role: READBACK)
    monkeypatch.setattr(acc_voice_records, "load_settings", lambda *a, **k: settings)
    monkeypatch.setattr(acc_voice_records, "AcceptanceClient", Unreachable)
    code = main(
        [
            "postcheck",
            "--run-dir",
            str(tmp_path),
            "--call",
            "call1",
            "--window-start",
            START,
            "--window-end",
            END,
        ]
    )
    report = json.loads((tmp_path / "records-postcheck.json").read_text(encoding="utf-8"))
    assert code == 1
    assert report == {"call": "call1", "status": "FAIL", "error": "RuntimeError"}


def test_postcheck_writes_pass_report_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeCounts(created={"TP Call Log": 1})

    class Stub:
        def __init__(self, base_url: str) -> None:
            self.base_url = base_url

        def get_count(self, doctype: str, filters: Any, principal: Credential) -> int:
            return fake.get_count(doctype, filters, principal)

    settings = SimpleNamespace(base_url="http://127.0.0.1:1", credential=lambda role: READBACK)
    monkeypatch.setattr(acc_voice_records, "load_settings", lambda *a, **k: settings)
    monkeypatch.setattr(acc_voice_records, "AcceptanceClient", Stub)
    code = main(
        [
            "postcheck",
            "--run-dir",
            str(tmp_path),
            "--call",
            "call1",
            "--window-start",
            START,
            "--window-end",
            END,
        ]
    )
    report = json.loads((tmp_path / "records-postcheck.json").read_text(encoding="utf-8"))
    assert code == 0
    assert report["status"] == "PASS"
    assert report["window"] == {"start": START, "end": END}
