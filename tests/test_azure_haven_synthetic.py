"""S3-12: the Azure Haven synthetic data loader and its P-07 baseline check, offline.

Covers scripts/acceptance/azure_haven_synthetic.py with InMemoryBackend. No Frappe, database,
network or site is touched. The clock is fixed, so the tests do not depend on the run date.
"""

from __future__ import annotations

import ast
import datetime as dt
import json
import re
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest

import azure_haven_synthetic as azs
from azure_haven_synthetic import (
    EXPECTED,
    TREATMENTS,
    InMemoryBackend,
    ProtectedFieldError,
    baseline_check,
    check_site,
    load_fixtures,
    main,
    parse_args,
    run_load,
    validate_fixtures,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
MODULE = REPO_ROOT / "scripts" / "acceptance" / "azure_haven_synthetic.py"
SITE = "azure-haven-preview.localhost"
WINDOW = dt.date(2026, 12, 18)
NOW = dt.datetime(2026, 12, 18, 9, 0, 0)  # a Friday, Jamaica local
ALL_WRITTEN = {
    "Customer",
    "Contact",
    "HD Customer",
    "CRM Lead",
    "HD Ticket",
    "Appointment",
    "Event",
}


@pytest.fixture()
def fx() -> dict[str, Any]:
    return load_fixtures()


def _applied(
    fx: dict[str, Any], window: dt.date = WINDOW, **kwargs: Any
) -> tuple[InMemoryBackend, dict[str, Any]]:
    be = InMemoryBackend(**kwargs)
    report = run_load(be, fx, window_start=window, now=NOW, apply=True)
    return be, report


# ------------------------------------------------------------------------------- fixtures
def test_fixture_file_has_the_expected_shape(fx: dict[str, Any]) -> None:
    assert validate_fixtures(fx) == []
    assert len(fx["guests"]) == EXPECTED["Customer"] == 25
    assert len(fx["leads"]) == EXPECTED["CRM Lead"] == 12
    assert len(fx["tickets"]) == EXPECTED["HD Ticket"] == 30
    assert len(fx["appointments"]) == EXPECTED["Appointment"] == 20


# The S3-1 service catalogue (apps/ai_call_center/ai_call_center/service_catalogue.py, SPA_SERVICES,
# PR #108): code, display name and minutes. The loader writes these codes to ai_service_code.
S3_1_SPA_SERVICES = (
    ("sunrise-sound-bath", "Sunrise Sound Bath", 45),
    ("blue-mountain-coffee-scrub", "Blue Mountain Coffee Scrub", 60),
    ("sea-moss-body-wrap", "Sea Moss Body Wrap", 60),
    ("bamboo-deep-tissue", "Bamboo Deep Tissue", 75),
    ("salt-and-cedar-ritual", "Salt & Cedar Ritual", 90),
    ("twilight-couples-massage", "Twilight Couples\u2019 Massage", 90),
)


def test_treatment_codes_mirror_the_s3_1_catalogue() -> None:
    assert [(c, t["name"], t["minutes"]) for c, t in TREATMENTS.items()] == list(S3_1_SPA_SERVICES)


def test_treatment_prices_mirror_the_site_content() -> None:
    # US$ prices and units as published in the website content (currency USD).
    assert {code: (t["price_usd"], t["unit"]) for code, t in TREATMENTS.items()} == {
        "sunrise-sound-bath": (90, "per guest"),
        "blue-mountain-coffee-scrub": (120, None),
        "sea-moss-body-wrap": (140, None),
        "bamboo-deep-tissue": (160, None),
        "salt-and-cedar-ritual": (185, None),
        "twilight-couples-massage": (340, None),
    }


def test_loader_ai_fields_mirror_booking_setup() -> None:
    source = (REPO_ROOT / "apps/ai_call_center/ai_call_center/booking_setup.py").read_text(
        encoding="utf-8"
    )
    found = [
        ast.literal_eval(node.value)
        for node in ast.parse(source).body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "AI_APPOINTMENT_FIELDS" for t in node.targets)
    ]
    assert found == [azs.AI_APPOINTMENT_FIELDS]


def test_appointment_slots_are_unique_on_the_grid_and_inside_the_spa_day(
    fx: dict[str, Any],
) -> None:
    pairs = [azs.appointment_offset_and_start(i) for i in range(20)]
    assert len(set(pairs)) == 20
    for offset, start in pairs:
        assert 1 <= offset <= 13
        assert start in azs.GRID
    for index, a in enumerate(fx["appointments"]):
        slot_start = azs.appointment_start(index, WINDOW)
        slot_end = slot_start + dt.timedelta(minutes=TREATMENTS[a["treatment_code"]]["minutes"])
        assert slot_start.time() >= azs.SPA_OPEN and slot_end.time() <= azs.SPA_CLOSE


def test_validation_catches_a_wrong_count(fx: dict[str, Any]) -> None:
    short = dict(fx, guests=fx["guests"][:24])
    assert any("guests: 24 rows" in p for p in validate_fixtures(short))


def test_validation_catches_a_non_fictional_contact(fx: dict[str, Any]) -> None:
    bad = json.loads(json.dumps(fx))
    bad["guests"][0]["email"] = "someone@gmail.com"
    bad["guests"][1]["phone"] = "+1-876-555-0199x"
    problems = validate_fixtures(bad)
    assert any(p.startswith("G-001") for p in problems)
    assert any(p.startswith("G-002") for p in problems)


# ------------------------------------------------------------------- site and CLI refusals
@pytest.mark.parametrize(
    ("site", "confirm", "apply", "refused"),
    [
        ("", "", False, True),  # no site named
        ("AZURE-HAVEN-PREVIEW.localhost", "", False, True),  # not a lower-case site name
        ("bad name.localhost", "", False, True),  # not a site name
        ("demo-clinic.localhost", "", False, False),  # named explicitly; the site marker decides
        (SITE, "", True, True),  # apply without a confirmation
        (SITE, "azure-haven-other.localhost", True, True),  # confirmation names another site
        (SITE, "", False, False),  # dry-run on the named site
        (SITE, SITE, True, False),  # apply with a matching confirmation
    ],
)
def test_site_refusals(site: str, confirm: str, apply: bool, refused: bool) -> None:
    assert (check_site(site, confirm, apply) is not None) is refused


def test_site_has_no_default() -> None:
    with pytest.raises(SystemExit):
        parse_args(["--window-start", "2026-12-18"])


def test_cli_dry_run_is_the_default_and_writes_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    be = InMemoryBackend()
    code = main(
        ["--site", SITE, "--window-start", WINDOW.isoformat()],
        backend_factory=lambda site: be,
        clock=lambda: NOW,
    )
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["mode"] == "dry-run" and out["ok"] is True
    assert be.writes == 0 and be.commits == 0


def test_cli_apply_without_confirmation_is_refused(
    capsys: pytest.CaptureFixture[str],
) -> None:
    be = InMemoryBackend()
    code = main(
        ["--site", SITE, "--window-start", WINDOW.isoformat(), "--apply"],
        backend_factory=lambda site: be,
        clock=lambda: NOW,
    )
    assert code == 2 and be.writes == 0
    assert "confirm-site" in json.loads(capsys.readouterr().out)["refused"]


def test_cli_apply_with_confirmation_commits_once() -> None:
    be = InMemoryBackend()
    code = main(
        ["--site", SITE, "--confirm-site", SITE, "--window-start", WINDOW.isoformat(), "--apply"],
        backend_factory=lambda site: be,
        clock=lambda: NOW,
    )
    assert code == 0
    assert be.count_tagged("Customer") == 25 and be.commits == 1


def test_cli_rejects_a_malformed_window_start(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(
        ["--site", SITE, "--window-start", "18/12/2026"],
        backend_factory=lambda s: InMemoryBackend(),
        clock=lambda: NOW,
    )
    assert code == 2
    assert "YYYY-MM-DD" in json.loads(capsys.readouterr().out)["refused"]


def test_cli_baseline_mode_fails_on_an_empty_site(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(
        ["--site", SITE, "--window-start", WINDOW.isoformat(), "--check-baseline"],
        backend_factory=lambda s: InMemoryBackend(),
        clock=lambda: NOW,
    )
    assert code == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False


# ------------------------------------------------------------------------- load behaviour
def test_dry_run_counts_would_create_and_writes_nothing(fx: dict[str, Any]) -> None:
    be = InMemoryBackend()
    report = run_load(be, fx, window_start=WINDOW, now=NOW, apply=False)
    assert report["ok"] is True and report["mode"] == "dry-run"
    assert be.writes == 0
    assert {k: v["create"] for k, v in report["counts"].items()} == {
        "Customer": 25,
        "Contact": 25,
        "HD Customer": 25,
        "CRM Lead": 12,
        "HD Ticket": 30,
        "Appointment": 20,
    }


def test_apply_creates_the_baseline_and_the_baseline_check_passes(fx: dict[str, Any]) -> None:
    be, report = _applied(fx)
    assert report["ok"] is True and report["failures"] == []
    base = baseline_check(be, now=NOW)
    assert base["ok"] is True
    counts = {c["check"]: c["actual"] for c in base["checks"] if c["check"].startswith("count ")}
    assert counts == {f"count {k}": v for k, v in EXPECTED.items()}


def test_rerun_creates_nothing(fx: dict[str, Any]) -> None:
    be, _ = _applied(fx)
    writes = be.writes
    again = run_load(be, fx, window_start=WINDOW, now=NOW, apply=True)
    assert again["ok"] is True
    assert all(v["create"] == 0 for v in again["counts"].values())
    assert all(v["exists"] > 0 for v in again["counts"].values())
    assert be.writes == writes


def test_every_record_is_tagged_and_no_ai_doctype_is_written(fx: dict[str, Any]) -> None:
    be, _ = _applied(fx)
    written = {doctype for doctype, rows in be.records.items() if rows}
    assert written == ALL_WRITTEN
    for doctype in written:
        assert be.count_tagged(doctype) == len(be.records[doctype])


def test_dates_move_with_the_window_start(fx: dict[str, Any]) -> None:
    be1, _ = _applied(fx, WINDOW)
    be2, _ = _applied(fx, WINDOW + dt.timedelta(days=7))
    first1 = min(a["scheduled_time"] for a in be1.tagged_values("Appointment"))
    first2 = min(a["scheduled_time"] for a in be2.tagged_values("Appointment"))
    assert first1.date() == WINDOW + dt.timedelta(days=1)
    assert first2.date() == WINDOW + dt.timedelta(days=8)
    assert all(a["scheduled_time"] > NOW for a in be1.tagged_values("Appointment"))


def test_ticket_slas_are_anchored_before_the_window(fx: dict[str, Any]) -> None:
    be, _ = _applied(fx)
    tickets = be.tagged_values("HD Ticket")
    assert len(tickets) == 30
    for t in tickets:
        assert t["creation"].date() < WINDOW
        assert t["response_by"] == t["creation"] + dt.timedelta(hours=24)
        assert t["resolution_by"] == t["creation"] + dt.timedelta(hours=72)
        assert t["agent_group"] == azs.TEAM
    assert {t["status"] for t in tickets} == {"Open", "Paused", "Resolved", "Closed"}


def test_window_in_the_past_is_refused_before_any_write(fx: dict[str, Any]) -> None:
    be = InMemoryBackend()
    report = run_load(be, fx, window_start=dt.date(2026, 12, 10), now=NOW, apply=True)
    assert report["ok"] is False and be.writes == 0
    assert any("window start" in p for p in report["problems"])


def test_missing_native_reference_data_blocks_every_write(fx: dict[str, Any]) -> None:
    be = InMemoryBackend(missing_reference=frozenset({("Territory", "Jamaica")}))
    report = run_load(be, fx, window_start=WINDOW, now=NOW, apply=True)
    assert report["ok"] is False and be.writes == 0
    assert "missing reference record: Territory Jamaica" in report["problems"]


def test_untagged_clash_is_reported_and_never_adopted(fx: dict[str, Any]) -> None:
    be = InMemoryBackend()
    clash = fx["guests"][0]["customer_name"]
    be.records["Customer"][clash] = {"customer_name": clash}  # untagged, same name
    report = run_load(be, fx, window_start=WINDOW, now=NOW, apply=True)
    assert "Customer G-001: DuplicateNameError" in report["failures"]
    assert be.tags[("Customer", clash)] == set()
    assert be.count_tagged("Customer") == 24
    assert report["counts"]["Customer"]["failed"] == 1


def test_a_failed_contact_rolls_back_its_customer(fx: dict[str, Any]) -> None:
    be = InMemoryBackend(fail_refs=frozenset({("Contact", "G-003")}))
    report = run_load(be, fx, window_start=WINDOW, now=NOW, apply=True)
    assert "Customer G-003: RuntimeError" in report["failures"]
    assert be.count_tagged("Customer") == 24
    assert be.count_tagged("HD Customer") == 24
    assert report["ok"] is False


def test_missing_native_hd_customer_sync_fails_the_guest(fx: dict[str, Any]) -> None:
    be = InMemoryBackend(hd_sync=False)
    report = run_load(be, fx, window_start=WINDOW, now=NOW, apply=True)
    assert "Customer G-001: LoadError" in report["failures"]
    assert be.count_tagged("Customer") == 0


def test_failure_output_carries_type_names_only(fx: dict[str, Any]) -> None:
    be = InMemoryBackend(fail_refs=frozenset({("Contact", "G-004")}))
    report = run_load(be, fx, window_start=WINDOW, now=NOW, apply=True)
    assert report["failures"]
    for line in report["failures"]:
        assert re.fullmatch(r"[A-Za-z ]+ [A-Za-z0-9-]+: [A-Za-z]+", line), line


def test_output_has_counts_and_refs_only(fx: dict[str, Any]) -> None:
    be, report = _applied(fx)
    text = json.dumps(report, sort_keys=True)
    text += json.dumps(baseline_check(be, now=NOW), sort_keys=True)
    assert "@" not in text
    assert "555-01" not in text
    for guest in fx["guests"]:
        assert guest["customer_name"] not in text


# ----------------------------------------------------------------------- labels and baseline
def test_appointments_carry_us_dollar_labels_and_service_codes(fx: dict[str, Any]) -> None:
    be, _ = _applied(fx)
    appts = be.tagged_values("Appointment")
    assert len(appts) == 20
    assert all("US$" in a["customer_details"] for a in appts)
    assert all("JMD" not in a["customer_details"] for a in appts)
    assert {a["ai_service_code"] for a in appts} <= set(TREATMENTS)
    starts = {a["scheduled_time"] for a in appts}
    events = [be.records["Event"][a["calendar_event"]] for a in appts]
    assert all(e["starts_on"] in starts for e in events)


def test_baseline_fails_on_an_empty_site() -> None:
    base = baseline_check(InMemoryBackend(), now=NOW)
    assert base["ok"] is False
    failing = {c["check"]: c["actual"] for c in base["checks"] if not c["ok"]}
    assert failing["count Customer"] == 0 and failing["count Appointment"] == 0


def test_baseline_fails_on_a_jmd_label(fx: dict[str, Any]) -> None:
    be, _ = _applied(fx)
    first_appt = next(iter(be.records["Appointment"]))
    be.records["Appointment"][first_appt]["customer_details"] += " JMD 90"
    base = baseline_check(be, now=NOW)
    assert base["ok"] is False
    assert any(
        c["check"] == "no JMD labels on tagged records" and not c["ok"] for c in base["checks"]
    )


def test_baseline_fails_when_appointments_are_in_the_past(fx: dict[str, Any]) -> None:
    be, _ = _applied(fx)
    later = dt.datetime(2026, 12, 25, 9, 0)  # some appointments are now before the check
    assert baseline_check(be, now=later)["ok"] is False


def test_loader_has_no_delete_path_and_the_backend_has_no_delete() -> None:
    source = MODULE.read_text(encoding="utf-8")
    assert not re.search(r"\.delete\(|delete_doc\(|\bDELETE\b", source)
    assert not hasattr(InMemoryBackend, "delete")
    assert azs.TAG == "azure-haven-synthetic"


def test_a_guest_whose_customer_failed_gets_no_appointment(fx: dict[str, Any]) -> None:
    be = InMemoryBackend(fail_refs=frozenset({("Contact", "G-008")}))  # G-008 has a spa booking
    report = run_load(be, fx, window_start=WINDOW, now=NOW, apply=True)
    parties = {a["party"] for a in be.tagged_values("Appointment")}
    assert fx["guests"][7]["customer_name"] not in parties
    assert any(line.startswith("Appointment SPA-SYN") for line in report["failures"])


# ------------------------------------------------------- site marker, preflight and commit
@pytest.mark.parametrize("site", [SITE, "demo-clinic.localhost"])
@pytest.mark.parametrize("extra", [[], ["--apply", "--confirm-site"]])
def test_unmarked_site_is_refused_with_no_writes(
    site: str, extra: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    be = InMemoryBackend(marker=False)
    args = ["--site", site, "--window-start", WINDOW.isoformat(), *extra]
    if "--confirm-site" in extra:
        args.append(site)
    code = main(args, backend_factory=lambda s: be, clock=lambda: NOW)
    assert code == 2 and be.writes == 0 and be.commits == 0
    assert "azure_haven_synthetic_site" in json.loads(capsys.readouterr().out)["refused"]


def test_legacy_tagged_site_is_refused_with_no_writes(fx: dict[str, Any]) -> None:
    # The 12-11 load: the load tag only, no per-record ref tag, same guest names.
    be = InMemoryBackend()
    clash = fx["guests"][0]["customer_name"]
    be.records["Customer"][clash] = {"customer_name": clash, "customer_type": "Individual"}
    be.tags[("Customer", clash)] = {azs.TAG}
    report = run_load(be, fx, window_start=WINDOW, now=NOW, apply=True)
    assert report["ok"] is False and be.writes == 0
    assert any("without a ref tag" in p for p in report["problems"])
    assert report["counts"] == {}


def test_a_site_loaded_for_another_window_is_refused_not_shifted(fx: dict[str, Any]) -> None:
    be, first = _applied(fx, WINDOW)
    assert first["ok"] is True
    writes = be.writes
    later = run_load(be, fx, window_start=WINDOW + dt.timedelta(days=7), now=NOW, apply=True)
    assert later["ok"] is False and be.writes == writes
    assert any("another window start" in p for p in later["problems"])


def test_existing_synthetic_appointments_in_the_past_are_refused(fx: dict[str, Any]) -> None:
    be, _ = _applied(fx)
    writes = be.writes
    late = dt.datetime(2026, 12, 25, 9, 0)  # same window; some of its appointments have started
    report = run_load(be, fx, window_start=WINDOW, now=late, apply=True)
    assert report["ok"] is False and be.writes == writes
    assert any("not in the future" in p for p in report["problems"])


def test_a_failed_step_commits_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    be = InMemoryBackend(fail_refs=frozenset({("Contact", "G-003")}))
    code = main(
        ["--site", SITE, "--confirm-site", SITE, "--window-start", WINDOW.isoformat(), "--apply"],
        backend_factory=lambda s: be,
        clock=lambda: NOW,
    )
    assert code == 1 and be.commits == 0
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_appointment_insert_outside_the_booking_guard_is_refused() -> None:
    be = InMemoryBackend()
    values = {"scheduled_time": NOW, "ai_service_code": "sunrise-sound-bath"}
    with pytest.raises(ProtectedFieldError):
        be.insert("Appointment", values, "SPA-SYN-901")
    assert be.count_tagged("Appointment") == 0
    with be.booking_write():
        name = be.insert("Appointment", values, "SPA-SYN-901")
    assert be.records["Appointment"][name]["ai_service_code"] == "sunrise-sound-bath"


def test_without_the_booking_guard_every_appointment_fails(
    fx: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(InMemoryBackend, "booking_write", lambda self: nullcontext())
    be = InMemoryBackend()
    report = run_load(be, fx, window_start=WINDOW, now=NOW, apply=True)
    refused = [f for f in report["failures"] if f.endswith(": ProtectedFieldError")]
    assert len(refused) == EXPECTED["Appointment"] and report["ok"] is False
    assert be.count_tagged("Appointment") == 0
