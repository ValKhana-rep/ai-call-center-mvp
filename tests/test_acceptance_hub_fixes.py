"""Fixes from the first live Hub run of the Gate A drivers.

Resource-path encoding, the ``bench execute`` settings fallback on a REST 403, and evidence that is
still written when a run crashes.
"""

from __future__ import annotations

import datetime
import json
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pytest

import acc_c01
import acc_c02_c07
import acc_c05
import acc_c12
import acc_frappe_boundary
from acc_client import AcceptanceClient, resource_path
from acc_docker import DockerRefused, bench_read
from acc_evidence import STATUS_PARTIAL, STATUS_PASS
from tests.acceptance_fake_site import apply_env, container_id, make_docker
from tests.test_acceptance_gate_a import _gate_settings, _GateFakeTransport

OCCUPIED = "slot-20261214-1000"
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

    def __call__(self, request: urllib.request.Request, timeout: float) -> tuple[int, str]:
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
        self.overrides = overrides  # keys: booking, holidays, time_zone
        self.reads: list[list[str]] = []

    def runner(self, argv: list[str], timeout: float) -> tuple[int, str]:
        if "--kwargs" not in argv:
            return self.docker.runner(argv, timeout)
        self.reads.append(list(argv))
        method = argv[argv.index("execute") + 1]
        kwargs = json.loads(argv[argv.index("--kwargs") + 1])
        if method == "frappe.client.get_single_value":
            return self.overrides.get("time_zone", (0, "America/New_York\n"))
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
    assert [argv[:6] for argv in bench.reads] == [prefix] * 3
    assert [argv[8] for argv in bench.reads] == [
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
        {"time_zone": (0, "Warning: something\nAmerica/Jamaica")},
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
    assert booked == ["slot-20261215-1400", "slot-20261215-1430"]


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
