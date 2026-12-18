"""Fixes from the first live Hub run of the Gate A drivers.

Resource-path encoding, the ``bench execute`` settings fallback on a REST 403, and evidence that is
still written when a run crashes.
"""

from __future__ import annotations

import datetime
import json
import urllib.parse
import urllib.request
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import acc_c01
import acc_c02_c07
import acc_c05
import acc_c12
import acc_frappe_boundary
from acc_client import AcceptanceClient, resource_path
from acc_docker import (
    BINDING_LIST_KWARGS,
    DEMO_ASSERTION,
    DockerRefused,
    backend_target,
    bench_read,
)
from acc_evidence import STATUS_PARTIAL, STATUS_PASS, find_leaks
from acc_flow import Outcome
from acc_gate_a import run_then_write
from tests.acceptance_fake_site import apply_env, container_id, make_docker
from tests.test_acceptance_gate_a import _gate_settings, _GateFakeTransport

OCCUPIED = "slot-20261214-1000-sunrise-sound-bath"
BOOKING = "Appointment Booking Settings"


def test_resource_path_encodes_each_segment() -> None:
    assert resource_path("Appointment", "APMT-Demo Clinic - Patient B-0152") == (
        "/api/resource/Appointment/APMT-Demo%20Clinic%20-%20Patient%20B-0152"
    )
    encoded = resource_path("Appointment", "a/b#c?d%e")
    assert encoded == "/api/resource/Appointment/a%2Fb%23c%3Fd%25e"
    assert resource_path("AI Settings") == "/api/resource/AI%20Settings"
    with pytest.raises(ValueError):
        resource_path("Appointment", "")


def test_native_verbs_send_the_encoded_path_unchanged() -> None:
    sent: list[str] = []

    def transport(request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        sent.append(request.selector)
        return 200, "{}"

    client = AcceptanceClient("https://hub.example.test", transport=transport)
    path = resource_path("Appointment", "APMT-A B/#-0001")
    staff = _gate_settings().credential("staff")
    client.get_native(path, staff)
    client.put_native(path, {}, staff)
    client.post_native(path, {}, staff)
    assert sent == ["/api/resource/Appointment/APMT-A%20B%2F%23-0001"] * 3


class _Forbidden(_GateFakeTransport):
    """The read-back identity gets HTTP 403 on the settings doctypes, as on the Hub."""

    def __init__(self, *, status: int = 403, doctypes: tuple[str, ...] = (), **kw: Any) -> None:
        super().__init__(**kw)
        self.status = status
        self.forbidden = doctypes or (BOOKING, "Holiday List", "System Settings")
        self.verbs: list[str] = []
        # A session an earlier run left behind: what the two read paths are bound on.
        name = uuid.uuid4().hex[:10]
        self.sessions["earlier"] = {"id": name, "creation": "2026-12-08 09:00:00.123456"}

    def __call__(self, request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        self.verbs.append(request.get_method())
        url = urllib.parse.urlsplit(request.full_url)
        doctype = dict(urllib.parse.parse_qsl(url.query)).get("doctype")
        reads = ("frappe.client.get", "frappe.client.get_value")
        if url.path.endswith(reads) and doctype in self.forbidden:
            return self.status, json.dumps({"exc_type": "PermissionError"})
        return super().__call__(request, timeout)


class _BenchDocker:
    """``make_docker`` plus answers for the ``bench execute`` reads, printed the way Frappe does."""

    def __init__(self, site: _GateFakeTransport, **overrides: tuple[int, str]) -> None:
        self.docker = make_docker()
        self.site = site
        self.overrides = overrides  # keys: sessions, booking, holidays, time_zone
        self.reads: list[list[str]] = []

    def runner(self, argv: list[str], timeout: float) -> tuple[int, str]:
        if "--kwargs" not in argv:
            return self.docker.runner(argv, timeout)
        self.reads.append(list(argv))
        method = argv[argv.index("execute") + 1]
        kwargs = json.loads(argv[argv.index("--kwargs") + 1])
        if method == "frappe.client.get_single_value":
            return self.overrides.get("time_zone", (0, "America/New_York\n"))
        if method == "frappe.get_list":
            assert kwargs == {**BINDING_LIST_KWARGS, "fields": list(BINDING_LIST_KWARGS["fields"])}
            rows = self.site.newest_sessions()
            # ``bench execute`` prints nothing for an empty list.
            return self.overrides.get("sessions", (0, json.dumps(rows) + "\n" if rows else ""))
        if kwargs["doctype"] == BOOKING:
            doc = {**self.site.booking_settings, "doctype": BOOKING, "name": BOOKING}
            return self.overrides.get("booking", (0, json.dumps(doc) + "\n"))
        listing = {**self.site.holiday_lists[kwargs["name"]], "doctype": "Holiday List"}
        return self.overrides.get("holidays", (0, json.dumps(listing) + "\n"))


def _c01(site: _GateFakeTransport, runner: Any) -> acc_c01.OccupiedSlotOutcome:
    return acc_c01.run_occupied_slot_check(
        AcceptanceClient("https://hub.example.test", transport=site),
        _gate_settings(),
        contact_ref="jordan.lee@example.test",
        local_date="2026-12-14",
        time_hhmm="10:00",
        run_id="hub-c01",
        now_fn=lambda: datetime.datetime(2026, 12, 9, 12, 0),
        runner=runner,
    )


def test_c01_rest_403_falls_back_to_bench_and_passes() -> None:
    site = _Forbidden(occupied_slots={OCCUPIED})
    bench = _BenchDocker(site)
    outcome = _c01(site, bench.runner)
    assert outcome.passed, outcome.checks
    assert outcome.settings_source == "bench-execute"
    record = acc_c01.build_records(outcome, "c01.md", "rev")[0]
    assert record.status == STATUS_PASS
    assert "booking settings source: bench-execute" in record.limitations
    prefix = ["docker", "exec", "--", container_id("demo-backend-1"), "bench", "--site"]
    assert [argv[:6] for argv in bench.reads] == [prefix] * 4
    assert [argv[8] for argv in bench.reads] == [
        "frappe.get_list",  # the newest AI Sessions, to bind the two sites
        "frappe.client.get",
        "frappe.client.get_single_value",
        "frappe.client.get",
    ]


def test_c01_rest_readable_never_runs_bench_and_records_rest() -> None:
    site = _GateFakeTransport(occupied_slots={OCCUPIED})
    bench = _BenchDocker(site)
    outcome = _c01(site, bench.runner)
    assert outcome.passed, outcome.checks
    assert outcome.settings_source == "rest"
    assert bench.reads == []


def test_c01_bench_full_day_holiday_is_honoured() -> None:
    site = _Forbidden(
        occupied_slots={OCCUPIED},
        holidays=[{"holiday_date": "2026-12-14", "is_half_day": 0}],
    )
    outcome = _c01(site, _BenchDocker(site).runner)
    assert not outcome.passed
    assert "is_holiday=True" in outcome.precondition_detail


@pytest.mark.parametrize(
    "overrides",
    [
        {"booking": (1, "")},
        {"booking": (0, "")},
        {"booking": (0, "Traceback (most recent call last):")},
        {"booking": (0, json.dumps({"doctype": BOOKING, "name": BOOKING}))},
        {"holidays": (0, "[]")},
        {"holidays": (1, "")},
        {"time_zone": (0, "")},
        {"time_zone": (0, "America/Jamaica\nWarning: something else")},
    ],
)
def test_c01_both_sources_failing_is_indeterminate(overrides: dict[str, tuple[int, str]]) -> None:
    site = _Forbidden(occupied_slots={OCCUPIED})
    outcome = _c01(site, _BenchDocker(site, **overrides).runner)
    record = acc_c01.build_records(outcome, "c01.md", "rev")[0]
    assert record.status == STATUS_PARTIAL
    assert record.missing[0].startswith("INDETERMINATE:")
    assert outcome.settings_source == "unavailable"
    assert "booking.propose_booking" not in site.calls


def test_non_403_rest_failure_does_not_use_docker() -> None:
    site = _Forbidden(occupied_slots={OCCUPIED}, status=500)
    bench = _BenchDocker(site)
    outcome = _c01(site, bench.runner)
    assert acc_c01.build_records(outcome, "c01.md", "rev")[0].status == STATUS_PARTIAL
    assert bench.reads == []


def test_bench_read_refuses_other_methods() -> None:
    with pytest.raises(DockerRefused):
        bench_read(lambda argv, timeout: (0, ""), "abc", "site", "frappe.client.delete", {})


def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "evidence"
    apply_env(
        monkeypatch,
        root,
        ACC_STAFF_KEY="st-key-value",
        ACC_STAFF_SECRET="st-secret-value",  # noqa: S106
    )
    return root


def _bundle(root: Path, run_id: str, name: str) -> dict[str, Any]:
    """The bundle's metadata with its ``records`` alongside."""
    data = json.loads((root / run_id / name).read_text(encoding="utf-8"))
    return {**data["metadata"], "records": data["records"]}


C02_ARGS = ["--date", "2026-12-15", "--time", "15:00", "--concurrency", "2"]
# 16:00 / 16:30 are in the fake site's ``find_slots`` grid.
C05_ARGS = ["--date", "2026-12-15", "--time", "16:00", "--reschedule-time", "16:30"]


@pytest.mark.parametrize(
    ("module", "args", "name"),
    [
        (acc_c02_c07, C02_ARGS, "c02_c07.records.json"),
        (acc_c05, C05_ARGS, "c05.records.json"),
    ],
)
def test_capacity_check_uses_bench_fallback_or_stops_before_booking(
    module: Any, args: list[str], name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _env(monkeypatch, tmp_path)
    site = _Forbidden()
    module.main(["--run-id", "ok-run", *args], transport=site, runner=_BenchDocker(site).runner)
    good = _bundle(root, "ok-run", name)
    assert good["settings_source"] == "bench-execute"

    site = _Forbidden()
    bench = _BenchDocker(site, booking=(0, "not json"))
    code = module.main(["--run-id", "bad-run", *args], transport=site, runner=bench.runner)
    bad = _bundle(root, "bad-run", name)
    assert code == 1
    assert bad["status"] == STATUS_PARTIAL
    assert bad["settings_source"] == "unavailable"
    assert {record["status"] for record in bad["records"]} == {STATUS_PARTIAL}
    assert bad["records_created"] == []
    assert site.appointments == {}


def test_c05_passes_end_to_end_on_the_bench_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(monkeypatch, tmp_path)
    site = _Forbidden()
    code = acc_c05.main(
        ["--run-id", "c05-bench", *C05_ARGS], transport=site, runner=_BenchDocker(site).runner
    )
    assert code == 0


class _CrashOnStaffPut(_GateFakeTransport):
    def __init__(self, error: BaseException, **kw: Any) -> None:
        super().__init__(**kw)
        self.error = error

    def __call__(self, request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        if request.get_method() == "PUT":
            raise self.error
        return super().__call__(request, timeout)


def test_c05_crash_in_staff_leg_still_writes_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _env(monkeypatch, tmp_path)
    site = _CrashOnStaffPut(KeyError("APMT-Jordan Lee-0001"))
    code = acc_c05.main(
        ["--run-id", "c05-crash", *C05_ARGS], transport=site, runner=make_docker().runner
    )
    assert code == 1
    bundle = _bundle(root, "c05-crash", "c05.records.json")
    assert bundle["exception_type"] == "KeyError"
    assert len(bundle["records_created"]) == 2  # A1 and A2
    assert all(item.startswith("APMT-<redacted>-") for item in bundle["records_created"])
    assert [record["status"] for record in bundle["records"]] == ["PASS", "FAIL"]
    text = (root / "c05-crash" / "c05.md").read_text(encoding="utf-8")
    assert "exception=KeyError" in text
    assert "Jordan Lee" not in text


@pytest.mark.parametrize("error", [KeyError("x"), KeyboardInterrupt()])
def test_c12_crash_or_interrupt_records_both_legs_bookings(
    error: BaseException, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _env(monkeypatch, tmp_path)
    argv = ["--run-id", "c12-crash", "--date", "2026-12-15"]
    argv += ["--source-time", "14:00", "--target-time", "14:30"]
    site = _CrashOnStaffPut(error)
    if isinstance(error, KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            acc_c12.main(argv, transport=site, runner=make_docker().runner)
    else:
        assert acc_c12.main(argv, transport=site, runner=make_docker().runner) == 1
    bundle = _bundle(root, "c12-crash", "c12.records.json")
    assert bundle["exception_type"] == type(error).__name__
    assert bundle["status"] == "FAIL"
    booked = [item.rsplit("=", 1)[-1] for item in bundle["records_created"]]
    assert booked == [
        "slot-20261215-1400-sunrise-sound-bath",
        "slot-20261215-1430-sunrise-sound-bath",
    ]


def test_boundary_crash_writes_evidence_and_never_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _env(monkeypatch, tmp_path)

    def probe(host: str, port: int, timeout: float) -> bool:
        raise TypeError("boom")

    code = acc_frappe_boundary.main(
        [
            "--run-id",
            "fb-crash",
            "--probe-host",
            "hub.example.test",
            "--ingress-port",
            "443",
            "--mcp-mode",
            "disabled",
        ],
        transport=_GateFakeTransport(),
        runner=make_docker().runner,
        port_probe=probe,
    )
    assert code == 1
    bundle = _bundle(root, "fb-crash", "frappe_boundary.records.json")
    assert bundle["exception_type"] == "TypeError"
    assert "PASS" not in {record["status"] for record in bundle["records"]}


@pytest.mark.parametrize(
    ("module", "args", "name"),
    [
        (acc_c02_c07, C02_ARGS, "c02_c07.records.json"),
        (acc_c05, C05_ARGS, "c05.records.json"),
    ],
)
def test_bench_site_other_than_the_http_site_writes_nothing_and_never_passes(
    module: Any, args: list[str], name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _env(monkeypatch, tmp_path)
    served = _Forbidden(number_of_agents=2)
    other_site = _Forbidden(number_of_agents=1)
    before = [dict(served.sessions), dict(other_site.sessions)]
    bench = _BenchDocker(other_site)
    code = module.main(["--run-id", "other-run", *args], transport=served, runner=bench.runner)
    assert code == 1
    bundle = _bundle(root, "other-run", name)
    assert bundle["status"] == STATUS_PARTIAL
    assert {record["status"] for record in bundle["records"]} == {STATUS_PARTIAL}
    assert bundle["settings_source"] == "unavailable"
    assert set(served.verbs) == {"GET"}
    assert other_site.verbs == []
    assert [served.sessions, other_site.sessions] == before
    for site in (served, other_site):
        assert (site.appointments, site.events, site.challenges, site.operations) == ({},) * 4
    # No settings are read from a site that is not shown to be the served one.
    assert [argv[8] for argv in bench.reads] == ["frappe.get_list"]


@pytest.mark.parametrize("case", ["http-403", "both-empty", "bench-garbage", "creation-differs"])
def test_unprovable_site_binding_is_indeterminate_and_writes_nothing(case: str) -> None:
    site = _Forbidden(occupied_slots={OCCUPIED})
    overrides: dict[str, tuple[int, str]] = {}
    if case == "http-403":
        site.fail_reads = {"AI Session"}
    elif case == "both-empty":
        site.sessions.clear()
    elif case == "bench-garbage":
        overrides["sessions"] = (0, "Traceback (most recent call last):")
    else:
        row = {**site.newest_sessions()[0], "creation": "2026-12-08 09:00:00.000001"}
        overrides["sessions"] = (0, json.dumps([row]))
    outcome = _c01(site, _BenchDocker(site, **overrides).runner)
    record = acc_c01.build_records(outcome, "c01.md", "rev")[0]
    assert record.status == STATUS_PARTIAL
    assert outcome.settings_source == "unavailable"
    assert set(site.verbs) == {"GET"}


def test_bench_fallback_reads_nothing_unless_the_demo_assertion_passes() -> None:
    site = _Forbidden(occupied_slots={OCCUPIED})
    bench = _BenchDocker(site)

    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        return (1, "") if argv[-1] == DEMO_ASSERTION else bench.runner(argv, timeout)

    outcome = _c01(site, runner)
    assert acc_c01.build_records(outcome, "c01.md", "rev")[0].status == STATUS_PARTIAL
    assert bench.reads == []


@pytest.mark.parametrize(
    "change",
    [
        {"doctype": "User"},
        {"fields": ["*"]},
        {"limit_page_length": 0},
        {"filters": "{}"},
        {"save_user_settings": True},
    ],
)
def test_bench_listing_accepts_only_the_fixed_arguments(change: dict[str, str]) -> None:
    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        raise AssertionError("must be refused before anything runs")

    with pytest.raises(DockerRefused):
        bench_read(runner, "abc", "site", "frappe.get_list", {**BINDING_LIST_KWARGS, **change})


def test_binding_list_never_persists_user_settings() -> None:
    """The binding uses the v2 document list and ``frappe.get_list``: no user-settings write."""
    site = _Forbidden(occupied_slots={OCCUPIED})
    bench = _BenchDocker(site)
    outcome = _c01(site, bench.runner)
    assert outcome.settings_source == "bench-execute"
    assert "/api/v2/document/AI%20Session" in site.calls
    assert not any(label.endswith("frappe.client.get_list") for label in site.calls)
    assert next(argv[8] for argv in bench.reads) == "frappe.get_list"
    assert not any("frappe.client.get_list" in argv for argv in bench.reads)
    with pytest.raises(TypeError):
        BINDING_LIST_KWARGS["limit_page_length"] = 6  # type: ignore[index]


def test_bench_listing_refuses_the_persisting_method() -> None:
    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        raise AssertionError("must be refused before anything runs")

    with pytest.raises(DockerRefused):
        bench_read(runner, "abc", "site", "frappe.client.get_list", BINDING_LIST_KWARGS)


def test_bench_listing_dispatches_the_canonical_arguments() -> None:
    """An equal-but-different value (5.0 == 5) passes the check; the fixed value is what is sent."""
    sent: list[list[str]] = []

    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        sent.append(argv)
        return 0, "[]"

    bench_read(
        runner, "abc", "site", "frappe.get_list", {**BINDING_LIST_KWARGS, "limit_page_length": 5.0}
    )
    payload = json.loads(sent[0][sent[0].index("--kwargs") + 1])
    assert payload["limit_page_length"] == 5
    assert type(payload["limit_page_length"]) is int


@pytest.mark.parametrize("site_name", ["all", "ALL"])
def test_bench_is_never_run_against_every_site(site_name: str) -> None:
    settings = replace(_gate_settings(), site=site_name, backend_container="demo-backend-1")
    with pytest.raises(DockerRefused, match="one concrete site"):
        backend_target(make_docker().runner, settings)


@pytest.mark.parametrize("is_half_day", [True, 1.0, "0", 2])
def test_c01_is_half_day_other_than_0_1_null_is_indeterminate(is_half_day: object) -> None:
    holidays = [{"holiday_date": "2026-12-14", "is_half_day": is_half_day}]
    outcome = _c01(_GateFakeTransport(occupied_slots={OCCUPIED}, holidays=holidays), None)
    assert acc_c01.build_records(outcome, "c01.md", "rev")[0].status == STATUS_PARTIAL


@pytest.mark.parametrize("forbidden", [True, False], ids=["bench", "rest"])
@pytest.mark.parametrize("holiday_date", ["2026/12/14", "", "20261214", "2026-13-01"])
def test_c01_unreadable_holiday_date_is_indeterminate(holiday_date: str, forbidden: bool) -> None:
    holidays = [{"holiday_date": holiday_date, "is_half_day": 0}]
    fake = _Forbidden if forbidden else _GateFakeTransport
    site = fake(occupied_slots={OCCUPIED}, holidays=holidays)
    outcome = _c01(site, _BenchDocker(site).runner)
    record = acc_c01.build_records(outcome, "c01.md", "rev")[0]
    assert record.status == STATUS_PARTIAL
    assert record.missing[0].startswith("INDETERMINATE:")
    assert "booking.propose_booking" not in site.calls


def test_bench_payload_is_the_last_line_of_stdout() -> None:
    site = _Forbidden(occupied_slots={OCCUPIED})
    doc = {**site.booking_settings, "doctype": BOOKING, "name": BOOKING}
    noisy = (0, "Warning: deprecated\n" + json.dumps(doc) + "\n\n")
    outcome = _c01(site, _BenchDocker(site, booking=noisy).runner)
    assert outcome.passed, outcome.checks


def test_docker_permission_error_in_the_fallback_is_indeterminate() -> None:
    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        raise PermissionError("docker.sock")

    outcome = _c01(_Forbidden(occupied_slots={OCCUPIED}), runner)
    record = acc_c01.build_records(outcome, "c01.md", "rev")[0]
    assert record.status == STATUS_PARTIAL


RAW_NAME = "APMT-Demo Clinic - Patient B-0152"


def test_c05_runtime_error_message_never_reaches_the_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _env(monkeypatch, tmp_path)
    site = _CrashOnStaffPut(RuntimeError(f"could not update {RAW_NAME}"))
    code = acc_c05.main(
        ["--run-id", "c05-raw", *C05_ARGS], transport=site, runner=make_docker().runner
    )
    assert code == 1
    for name in ("c05.records.json", "c05.md"):
        assert "Patient B" not in (root / "c05-raw" / name).read_text(encoding="utf-8")
    bundle = _bundle(root, "c05-raw", "c05.records.json")
    assert bundle["exception_type"] == "RuntimeError"
    assert "staff leg was interrupted" in bundle["records"][0]["actual"]


@pytest.mark.parametrize("event_id", [RAW_NAME, f"EV00001 {RAW_NAME}", "Patient B"])
def test_malformed_event_id_is_not_recorded(event_id: str) -> None:
    outcome = Outcome()
    outcome.note_created(RAW_NAME, event_id, OCCUPIED)
    assert outcome.created == [f"APMT-<redacted>-0152 event=<redacted-event> booked_at={OCCUPIED}"]


@pytest.mark.parametrize(
    "name",
    [RAW_NAME, "APMT-O'Brien, Jr.-0007", "APMT-Zoë-Ann-0007", urllib.parse.quote(RAW_NAME)],
)
def test_scanner_rejects_unmasked_appointment_names(name: str) -> None:
    assert find_leaks(json.dumps({"actual": f"booked {name}"}), [])
    masked = f"APMT-<redacted>-0152 event=EV00001 booked_at={OCCUPIED}"
    assert not find_leaks(json.dumps({"actual": masked}), [])


def test_run_then_write_keeps_the_original_exception() -> None:
    def run() -> None:
        raise KeyboardInterrupt

    def write() -> int:
        raise OSError("disk full")

    with pytest.raises(KeyboardInterrupt):
        run_then_write(Outcome(), run, write)
