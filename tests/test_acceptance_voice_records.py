"""Record checks for the voice harness (Phase 1): offline, no site, no credentials.

Every site call is a stub. The tests cover the read-back identity gate, the UTC to site-clock
window conversion, post-hoc rules for call 1, snapshot rule checks, and attributed versus
unattributed passes.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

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
    IdentityMismatch,
    collect_posthoc_counts,
    evaluate_check,
    evaluate_posthoc,
    identity_names,
    main,
    parse_expect,
    resolve_session,
    utc_to_site_clock,
    verify_readback_identity,
)

READBACK = Credential("readback", "k-test", "s-test")
READBACK_USER = "acc.readback@example.test"
RECEPTIONIST_USER = "acc.receptionist@example.test"
# Documented example (RECORD-CHECKS-AND-CLEANUP.md): 2026-12-08T01:49:41Z is 20:49:41 site clock.
WINDOW_START_UTC = "2026-12-08T01:44:00Z"
WINDOW_END_UTC = "2026-12-08T01:56:00Z"
CALL_LOG = "AI-CALL-6f1c2a9e"


class FakeSite:
    """Stub site. Counts and names are fixed per doctype; every read is recorded."""

    def __init__(
        self,
        created: dict[str, int] | None = None,
        edited: dict[str, int] | None = None,
        names: dict[str, list[str]] | None = None,
        logged_user: Any = READBACK_USER,
    ) -> None:
        self.created = created or {}
        self.edited = edited or {}
        self.names = names or {}
        self.logged_user = logged_user
        self.count_calls: list[tuple[str, Any]] = []
        self.name_calls: list[tuple[str, Any]] = []
        self.message_calls: list[str] = []

    def get_count(self, doctype: str, filters: Any, principal: Credential) -> int:
        assert principal is READBACK
        self.count_calls.append((doctype, filters))
        if any(f[0] == "modified" for f in filters):
            return self.edited.get(doctype, 0)
        return self.created.get(doctype, 0)

    def list_names(self, doctype: str, filters: Any, principal: Credential) -> list[str]:
        assert principal is READBACK
        self.name_calls.append((doctype, filters))
        return list(self.names.get(doctype, []))

    def get_message(self, method: str, params: Any, principal: Credential) -> object:
        assert principal is READBACK
        self.message_calls.append(method)
        return self.logged_user

    def reads(self) -> int:
        return len(self.count_calls) + len(self.name_calls) + len(self.message_calls)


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


def test_collect_reads_creation_and_modified_windows_in_site_clock() -> None:
    fake = FakeSite(created={"TP Call Log": 1}, names={"TP Call Log": [CALL_LOG]})
    counts = collect_posthoc_counts(fake, READBACK, WINDOW_START_UTC, WINDOW_END_UTC)
    assert counts["created_in_window"]["TP Call Log"] == 1
    assert counts["created_names"] == {"TP Call Log": [CALL_LOG]}
    assert counts["window_site_clock"] == {
        "start": "2026-12-07 20:44:00",
        "end": "2026-12-07 20:56:00",
    }
    creations = [f for d, f in fake.count_calls if not any(x[0] == "modified" for x in f)]
    assert len(creations) == len(POSTHOC_NO_CREATE_CALL1) + 1
    assert creations[0] == [
        ["creation", ">=", "2026-12-07 20:44:00"],
        ["creation", "<", "2026-12-07 20:56:00"],
    ]
    edits = [f for _, f in fake.count_calls if any(x[0] == "modified" for x in f)]
    assert len(edits) == len(POSTHOC_NO_EDIT_CALL1)
    # Pre-existing means created before the window, so an edit is not a creation.
    assert ["creation", "<", "2026-12-07 20:44:00"] in edits[0]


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
def test_impossible_calendar_timestamp_is_rejected_before_any_read(start: str, end: str) -> None:
    fake = FakeSite()
    with pytest.raises(ValueError):
        collect_posthoc_counts(fake, READBACK, start, end)
    assert fake.reads() == 0


def test_inverted_window_is_rejected_before_any_read() -> None:
    fake = FakeSite()
    with pytest.raises(ValueError, match="earlier than"):
        collect_posthoc_counts(fake, READBACK, WINDOW_END_UTC, WINDOW_START_UTC)
    assert fake.reads() == 0


def test_zero_width_window_is_rejected_before_any_read() -> None:
    fake = FakeSite()
    with pytest.raises(ValueError, match="earlier than"):
        collect_posthoc_counts(fake, READBACK, WINDOW_START_UTC, WINDOW_START_UTC)
    assert fake.reads() == 0


# ---- read-back identity ------------------------------------------------------------------------


def test_identity_matching_the_readback_user_passes() -> None:
    fake = FakeSite(logged_user=READBACK_USER)
    verify_readback_identity(fake, READBACK, READBACK_USER, RECEPTIONIST_USER)
    assert fake.message_calls == ["frappe.auth.get_logged_user"]


def test_identity_of_another_user_is_refused() -> None:
    fake = FakeSite(logged_user="administrator@example.test")
    with pytest.raises(IdentityMismatch):
        verify_readback_identity(fake, READBACK, READBACK_USER, RECEPTIONIST_USER)


def test_identity_equal_to_the_receptionist_is_refused_even_if_it_is_the_readback_name() -> None:
    fake = FakeSite(logged_user=RECEPTIONIST_USER)
    with pytest.raises(IdentityMismatch, match="receptionist"):
        verify_readback_identity(fake, READBACK, RECEPTIONIST_USER, RECEPTIONIST_USER)


def test_unknown_receptionist_identity_fails_closed() -> None:
    fake = FakeSite(logged_user=READBACK_USER)
    with pytest.raises(ValueError, match="ACC_RECEPTIONIST_USER"):
        verify_readback_identity(fake, READBACK, READBACK_USER, None)


@pytest.mark.parametrize("answer", [None, "", 7, ["x"]])
def test_non_string_identity_answer_fails_closed(answer: Any) -> None:
    fake = FakeSite(logged_user=answer)
    with pytest.raises(RuntimeError):
        verify_readback_identity(fake, READBACK, READBACK_USER, RECEPTIONIST_USER)


def test_identity_names_default_and_environment_override() -> None:
    assert identity_names({}, None) == (READBACK_USER, None)
    assert identity_names({"ACC_RECEPTIONIST_USER": "r@example.test"}, None) == (
        READBACK_USER,
        "r@example.test",
    )
    env_text = "ACC_READBACK_USER=file.rb@example.test\nACC_RECEPTIONIST_USER=file.r@example.test\n"
    assert identity_names({"ACC_READBACK_USER": "env.rb@example.test"}, env_text) == (
        "env.rb@example.test",
        "file.r@example.test",
    )


def _stub_main(monkeypatch: pytest.MonkeyPatch, site: FakeSite) -> None:
    class Stub:
        def __init__(self, base_url: str) -> None:
            self.base_url = base_url

        def __getattr__(self, name: str) -> Any:
            return getattr(site, name)

    settings = SimpleNamespace(
        base_url="http://127.0.0.1:1", site="acc-demo", credential=lambda role: READBACK
    )
    monkeypatch.setattr(acc_voice_records, "load_settings", lambda *a, **k: settings)
    monkeypatch.setattr(acc_voice_records, "AcceptanceClient", Stub)
    monkeypatch.setenv("ACC_RECEPTIONIST_USER", RECEPTIONIST_USER)
    monkeypatch.delenv("ACC_READBACK_USER", raising=False)


def test_postcheck_refuses_wrong_identity_before_any_record_query(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    site = FakeSite(
        created={"TP Call Log": 1},
        names={"TP Call Log": [CALL_LOG]},
        logged_user="someone.else@example.test",
    )
    _stub_main(monkeypatch, site)
    code = main(
        [
            "postcheck",
            "--run-dir",
            str(tmp_path),
            "--call",
            "call1",
            "--window-start",
            WINDOW_START_UTC,
            "--window-end",
            WINDOW_END_UTC,
        ]
    )
    report = json.loads((tmp_path / "records-postcheck.json").read_text(encoding="utf-8"))
    assert code == EXIT_FAIL
    assert report == {"call": "call1", "status": "FAIL", "error": "IdentityMismatch"}
    assert site.count_calls == [] and site.name_calls == []


def test_snapshot_refuses_wrong_identity_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    site = FakeSite(logged_user=RECEPTIONIST_USER)
    _stub_main(monkeypatch, site)
    out = tmp_path / "pre-run.json"
    code = main(["snapshot", "--label", "pre-run", "--out", str(out)])
    assert code == EXIT_FAIL
    assert not out.exists()
    assert site.count_calls == [] and site.name_calls == []


def test_snapshot_with_matching_identity_writes_counts_and_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    site = FakeSite(created={"TP Call Log": 0}, names={"TP Call Log": []})
    _stub_main(monkeypatch, site)
    out = tmp_path / "pre-run.json"
    assert main(["snapshot", "--label", "pre-run", "--out", str(out)]) == EXIT_PASS
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["counts"]["call_logs"] == 0
    assert data["names"]["call_logs"] == []


def test_snapshot_records_taken_at_as_iso_8601_utc(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The harness freshness check reads taken_at: it must be a whole-second ISO-8601 UTC stamp.
    site = FakeSite(created={"TP Call Log": 0}, names={"TP Call Log": []})
    _stub_main(monkeypatch, site)
    out = tmp_path / "pre-run.json"
    before = datetime.now(UTC)
    assert main(["snapshot", "--label", "pre-run", "--out", str(out)]) == EXIT_PASS
    after = datetime.now(UTC)
    taken = json.loads(out.read_text(encoding="utf-8"))["taken_at"]
    assert taken.endswith("+00:00") and "." not in taken, taken
    parsed = datetime.fromisoformat(taken)
    assert parsed.utcoffset() == timedelta(0)
    assert before.replace(microsecond=0) <= parsed <= after


def test_postcheck_writes_attributed_pass_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    site = FakeSite(created={"TP Call Log": 1}, names={"TP Call Log": [CALL_LOG]})
    _stub_main(monkeypatch, site)
    code = main(
        [
            "postcheck",
            "--run-dir",
            str(tmp_path),
            "--call",
            "call1",
            "--window-start",
            WINDOW_START_UTC,
            "--window-end",
            WINDOW_END_UTC,
            "--expect-call-log",
            CALL_LOG,
        ]
    )
    report = json.loads((tmp_path / "records-postcheck.json").read_text(encoding="utf-8"))
    assert code == EXIT_PASS
    assert report["status"] == "PASS"
    assert report["window"] == {"start_utc": WINDOW_START_UTC, "end_utc": WINDOW_END_UTC}
    assert report["created_names"] == {"TP Call Log": [CALL_LOG]}


def test_postcheck_without_expected_name_is_unattributed_and_not_exit_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    site = FakeSite(created={"TP Call Log": 1}, names={"TP Call Log": [CALL_LOG]})
    _stub_main(monkeypatch, site)
    code = main(
        [
            "postcheck",
            "--run-dir",
            str(tmp_path),
            "--call",
            "call1",
            "--window-start",
            WINDOW_START_UTC,
            "--window-end",
            WINDOW_END_UTC,
        ]
    )
    report = json.loads((tmp_path / "records-postcheck.json").read_text(encoding="utf-8"))
    assert report["status"] == "PASS-UNATTRIBUTED"
    assert code == EXIT_UNATTRIBUTED


def test_postcheck_fails_closed_when_site_unreachable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class Unreachable:
        def __init__(self, base_url: str) -> None:
            self.base_url = base_url

        def get_message(self, method: str, params: Any, principal: Credential) -> object:
            raise RuntimeError("read could not reach the site")

    settings = SimpleNamespace(
        base_url="http://127.0.0.1:1", site="acc-demo", credential=lambda role: READBACK
    )
    monkeypatch.setattr(acc_voice_records, "load_settings", lambda *a, **k: settings)
    monkeypatch.setattr(acc_voice_records, "AcceptanceClient", Unreachable)
    monkeypatch.setenv("ACC_RECEPTIONIST_USER", RECEPTIONIST_USER)
    code = main(
        [
            "postcheck",
            "--run-dir",
            str(tmp_path),
            "--call",
            "call1",
            "--window-start",
            WINDOW_START_UTC,
            "--window-end",
            WINDOW_END_UTC,
        ]
    )
    report = json.loads((tmp_path / "records-postcheck.json").read_text(encoding="utf-8"))
    assert code == EXIT_FAIL
    assert report == {"call": "call1", "status": "FAIL", "error": "RuntimeError"}


def test_postcheck_rejects_naive_window_from_the_command_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    site = FakeSite(created={"TP Call Log": 1})
    _stub_main(monkeypatch, site)
    code = main(
        [
            "postcheck",
            "--run-dir",
            str(tmp_path),
            "--call",
            "call1",
            "--window-start",
            "2026-12-08 01:44:00",
            "--window-end",
            WINDOW_END_UTC,
        ]
    )
    assert code == EXIT_FAIL
    assert site.count_calls == []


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


# ---- snapshot consistency, name sets and unusable snapshots -----------------------------------


class ListingSite:
    """Every doctype has one row. The first `bad_listings` Appointment listings are short (torn)."""

    def __init__(self, bad_listings: int = 0, logged_user: Any = READBACK_USER) -> None:
        self.bad_listings = bad_listings
        self.logged_user = logged_user
        self.listings = 0

    def get_count(self, doctype: str, filters: Any, principal: Credential) -> int:
        assert principal is READBACK
        return 1 if doctype in acc_voice_records.COUNTED.values() else 0

    def list_names(self, doctype: str, filters: Any, principal: Credential) -> list[str]:
        assert principal is READBACK
        if doctype == "Appointment":
            self.listings += 1
            if self.listings <= self.bad_listings:
                return []
        return ["REC-1"] if doctype in acc_voice_records.COUNTED.values() else []

    def get_message(self, method: str, params: Any, principal: Credential) -> object:
        assert principal is READBACK
        return self.logged_user


def test_snapshot_rereads_a_torn_name_list_once_and_then_accepts() -> None:
    site = ListingSite(bad_listings=1)
    snap = acc_voice_records.snapshot_records(site, READBACK)
    assert snap["counts"]["appointments"] == 1
    assert snap["names"]["appointments"] == ["REC-1"]
    assert site.listings == 2


def test_snapshot_refuses_when_the_name_list_still_disagrees_after_one_reread() -> None:
    site = ListingSite(bad_listings=2)
    with pytest.raises(RuntimeError, match="disagrees"):
        acc_voice_records.snapshot_records(site, READBACK)
    assert site.listings == 2


def test_snapshot_command_exits_nonzero_and_writes_nothing_on_inconsistent_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_main(monkeypatch, ListingSite(bad_listings=2))  # type: ignore[arg-type]
    out = tmp_path / "pre-run.json"
    assert main(["snapshot", "--label", "pre-run", "--out", str(out)]) == EXIT_FAIL
    assert not out.exists()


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


class ResolveSite:
    def __init__(
        self,
        sessions: list[str] | None = None,
        operations: Any = None,
        logged_user: Any = READBACK_USER,
    ) -> None:
        self.sessions = [SESSION] if sessions is None else sessions
        self.operations = (
            [{"name": "OP-1", "target_doctype": "Appointment", "target_name": "APPT-0001"}]
            if operations is None
            else operations
        )
        self.logged_user = logged_user
        self.appointments: Any = [{"name": "APPT-0001", "calendar_event": "EV-0001"}]
        self.reads: list[str] = []
        self.appointment_filters: list[Any] = []

    def get_count(self, doctype: str, filters: Any, principal: Credential) -> int:
        raise AssertionError("resolve-session does not count records")

    def list_names(self, doctype: str, filters: Any, principal: Credential) -> list[str]:
        assert principal is READBACK
        self.reads.append(f"list:{doctype}")
        assert doctype == "AI Session" and filters == [["external_session_ref", "=", ROOM]]
        return list(self.sessions)

    def get_message(self, method: str, params: Any, principal: Credential) -> object:
        assert principal is READBACK
        self.reads.append(method)
        if method == "frappe.auth.get_logged_user":
            return self.logged_user
        if params["doctype"] == "Appointment":
            assert params["fields"] == ["name", "calendar_event"]
            self.appointment_filters.append(params["filters"])
            return self.appointments
        assert params["doctype"] == "AI Operation"
        assert params["filters"] == [["session_id", "=", SESSION]]
        return self.operations


def test_resolve_session_maps_the_room_to_its_session_and_operations() -> None:
    site = ResolveSite()
    found = resolve_session(site, READBACK, ROOM)
    assert found == {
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
    # The linked Event is read through the read-back principal, from the Appointment only.
    assert site.appointment_filters == [[["name", "in", ["APPT-0001"]]]]


def test_resolve_session_links_no_event_for_non_appointment_targets() -> None:
    site = ResolveSite()
    site.operations = [{"name": "OP-2", "target_doctype": "HD Ticket", "target_name": "HD-1"}]
    found = resolve_session(site, READBACK, ROOM)
    assert found["operations"] == [
        {
            "name": "OP-2",
            "target_doctype": "HD Ticket",
            "target_name": "HD-1",
            "calendar_event": None,
        }
    ]
    assert site.appointment_filters == []


def test_resolve_session_leaves_calendar_event_none_when_the_appointment_has_none() -> None:
    site = ResolveSite()
    site.appointments = [{"name": "APPT-0001", "calendar_event": None}]
    found = resolve_session(site, READBACK, ROOM)
    assert found["operations"][0]["calendar_event"] is None


def test_resolve_session_leaves_calendar_event_none_when_the_appointment_omits_the_field() -> None:
    site = ResolveSite()
    site.appointments = [{"name": "APPT-0001"}]
    found = resolve_session(site, READBACK, ROOM)
    assert found["operations"][0]["calendar_event"] is None


def test_resolve_session_normalises_operation_rows_that_omit_the_target_fields() -> None:
    site = ResolveSite()
    site.operations = [{"name": "OP-3", "target_doctype": "Appointment"}]
    found = resolve_session(site, READBACK, ROOM)
    assert found["operations"] == [
        {
            "name": "OP-3",
            "target_doctype": "Appointment",
            "target_name": None,
            "calendar_event": None,
        }
    ]
    assert site.appointment_filters == []


def test_resolve_session_leaves_calendar_event_none_when_the_appointment_is_not_listed() -> None:
    site = ResolveSite()
    site.appointments = []
    found = resolve_session(site, READBACK, ROOM)
    assert found["operations"][0]["calendar_event"] is None


def test_resolve_session_treats_an_absent_calendar_event_key_as_none_not_a_key_error() -> None:
    # PR #18 normalisation (ValKhana-rep bd7b258): a missing key reads as None, never KeyError.
    site = ResolveSite()
    site.appointments = [{"name": "APPT-0001"}]
    found = resolve_session(site, READBACK, ROOM)
    assert found["operations"][0]["calendar_event"] is None


def test_resolve_session_treats_absent_target_keys_as_no_target_not_a_key_error() -> None:
    site = ResolveSite()
    site.operations = [{"name": "OP-3"}]
    found = resolve_session(site, READBACK, ROOM)
    assert found["operations"] == [
        {"name": "OP-3", "target_doctype": None, "target_name": None, "calendar_event": None}
    ]
    assert site.appointment_filters == []


@pytest.mark.parametrize("appointments", ["APPT-0001", [{"name": 7}], [{"calendar_event": None}]])
def test_resolve_session_refuses_an_unexpected_appointment_shape(appointments: Any) -> None:
    site = ResolveSite()
    site.appointments = appointments
    with pytest.raises(RuntimeError):
        resolve_session(site, READBACK, ROOM)


@pytest.mark.parametrize("sessions", [[], ["S1", "S2"]])
def test_resolve_session_refuses_zero_or_several_sessions(sessions: list[str]) -> None:
    site = ResolveSite(sessions=sessions)
    with pytest.raises(ValueError, match="exactly one"):
        resolve_session(site, READBACK, ROOM)
    assert "frappe.client.get_list" not in site.reads


@pytest.mark.parametrize("room", ["", "room with spaces", "x" * 141, "../etc"])
def test_resolve_session_refuses_a_bad_room_name_before_any_read(room: str) -> None:
    site = ResolveSite()
    with pytest.raises(ValueError):
        resolve_session(site, READBACK, room)
    assert site.reads == []


@pytest.mark.parametrize(
    "operations",
    [None, "OP-1", [{"name": 7}], [{"name": "OP-1", "target_doctype": 3}]],
)
def test_resolve_session_refuses_an_unexpected_operation_shape(operations: Any) -> None:
    site = ResolveSite()
    site.operations = operations
    with pytest.raises(RuntimeError):
        resolve_session(site, READBACK, ROOM)


def test_resolve_session_command_writes_names_on_pass(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_main(monkeypatch, ResolveSite())  # type: ignore[arg-type]
    out = tmp_path / "session-lookup.json"
    assert main(["resolve-session", "--room", ROOM, "--out", str(out)]) == EXIT_PASS
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["status"] == "PASS" and data["session"] == SESSION


def test_resolve_session_command_refuses_the_wrong_identity_before_any_lookup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    site = ResolveSite(logged_user=RECEPTIONIST_USER)
    _stub_main(monkeypatch, site)  # type: ignore[arg-type]
    out = tmp_path / "session-lookup.json"
    assert main(["resolve-session", "--room", ROOM, "--out", str(out)]) == EXIT_FAIL
    assert not out.exists()
    assert site.reads == ["frappe.auth.get_logged_user"]
