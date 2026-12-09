"""Unit tests for Gate A acceptance drivers (C-01, C-02/C-07, C-05, C-12, G-48)."""

from __future__ import annotations

import json
import threading
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pytest

import acc_c01
import acc_c02_c07
import acc_c05
import acc_c12
import acc_g48
from acc_config import Settings, load_settings
from acc_evidence import STATUS_FAIL, STATUS_PASS, validate_records
from acc_gate_a import scheduled_time_for_slot, slot_id_for_local
from tests.acceptance_fake_site import ENV, FakeSite, apply_env, make_docker

GATE_ENV = {
    **ENV,
    "ACC_STAFF_KEY": "st-key-value",
    "ACC_STAFF_SECRET": "st-secret-value",
}


def _gate_settings(*, include_staff: bool = True) -> Settings:
    roles = ("trusted_runtime", "receptionist", "readback", "staff") if include_staff else (
        "trusted_runtime",
        "receptionist",
        "readback",
    )
    return load_settings(GATE_ENV, roles=roles)


class _GateFakeTransport(FakeSite):
    """Thread-safe FakeSite extension supporting occupied slots, staff REST PUT/GET, and G-48 probes."""

    def __init__(
        self,
        *,
        occupied_slots: set[str] | None = None,
        staff_wins_race: bool = True,
        force_both_win: bool = False,
        allow_occupied_propose: bool = False,
        unauth_ping_200: bool = False,
        staff_reschedule_status: int = 200,
    ) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self.occupied_slots: set[str] = set(occupied_slots or set())
        self.staff_wins_race = staff_wins_race
        self.force_both_win = force_both_win
        self.allow_occupied_propose = allow_occupied_propose
        self.unauth_ping_200 = unauth_ping_200
        self.staff_reschedule_status = staff_reschedule_status
        self.slot_appointments: dict[str, int] = {}
        self.slot_events: dict[str, int] = {}

    def __call__(self, request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        with self._lock:
            parsed = urllib.parse.urlsplit(request.full_url)
            path = parsed.path
            method = request.get_method()
            auth = request.headers.get("Authorization", "")

            # Unauthenticated probes for G-48
            if not auth:
                if path.endswith(".ping") and self.unauth_ping_200:
                    return 200, json.dumps({"message": {"status": "ok"}})
                return 401, json.dumps({"exc_type": "AuthenticationError"})

            is_staff = "st-key-value" in auth
            is_receptionist = "rc-key-value" in auth

            # G-48 testonly / mcp / native probes
            if path.endswith(".testonly.journal_probe"):
                return 404, json.dumps({"message": {"status": "rejected", "code": "not_found"}})
            if path == "/api/v2/mcp":
                return 404, json.dumps({"error": "not_found"})
            if path in (
                "/api/resource/AI%20Settings",
                "/api/resource/System%20Settings",
                "/api/resource/User",
            ):
                return 403, json.dumps({"exc_type": "PermissionError"})

            # Staff native GET / PUT on Appointment & Event
            if is_staff and path.startswith("/api/resource/Appointment/"):
                apmt_id = path.rsplit("/", 1)[-1]
                doc = self.appointments.get(apmt_id)
                if doc is None:
                    return 404, json.dumps({"exc_type": "DoesNotExistError"})
                if method == "GET":
                    return 200, json.dumps({"data": doc})
                if method == "PUT":
                    body = json.loads((request.data or b"{}").decode("utf-8"))
                    if "scheduled_time" in body:
                        if self.staff_reschedule_status != 200:
                            return self.staff_reschedule_status, json.dumps({"exc_type": "ValidationError"})
                        new_dt = str(body["scheduled_time"])
                        target_slot = f"slot-{new_dt[:10].replace('-', '')}-{new_dt[11:16].replace(':', '')}"
                        if target_slot in self.occupied_slots and not self.force_both_win:
                            return 417, json.dumps({"exc_type": "ValidationError", "message": "slot full"})
                        if target_slot not in self.occupied_slots:
                            self.occupied_slots.add(target_slot)
                            self.slot_appointments[target_slot] = self.slot_appointments.get(target_slot, 0) + 1
                            self.slot_events[target_slot] = self.slot_events.get(target_slot, 0) + 1
                        doc["scheduled_time"] = new_dt
                        doc["modified"] = "2026-12-08 21:40:00"
                        doc["modified_by"] = "reception.staff@example.test"
                        ev_id = doc.get("calendar_event")
                        if ev_id and ev_id in self.events:
                            self.events[ev_id]["starts_on"] = new_dt
                            self.events[ev_id]["modified"] = "2026-12-08 21:40:00"
                    if "status" in body:
                        doc["status"] = body["status"]
                        doc["modified"] = "2026-12-08 21:41:00"
                        doc["modified_by"] = "reception.staff@example.test"
                    return 200, json.dumps({"data": doc})

            if is_staff and path.startswith("/api/resource/Event/"):
                ev_id = path.rsplit("/", 1)[-1]
                ev = self.events.get(ev_id)
                if ev is None:
                    return 404, json.dumps({"exc_type": "DoesNotExistError"})
                return 200, json.dumps({"data": ev})

            # Intercept find_slots to omit occupied_slots
            if path.endswith(".booking.find_slots"):
                status, raw = super().__call__(request, timeout)
                if status == 200:
                    payload = json.loads(raw)
                    slots = payload.get("message", {}).get("data", {}).get("slots", [])
                    payload["message"]["data"]["slots"] = [
                        s for s in slots if s.get("slot_id") not in self.occupied_slots
                    ]
                    return 200, json.dumps(payload)
                return status, raw

            # Intercept propose_booking to reject occupied_slots unless overridden
            if path.endswith(".booking.propose_booking") and is_receptionist:
                body = json.loads((request.data or b"{}").decode("utf-8"))
                slot_id = str(body.get("slot_id", ""))
                if slot_id in self.occupied_slots and not self.allow_occupied_propose:
                    return 409, json.dumps(
                        {
                            "message": {
                                "status": "rejected",
                                "code": "slot_no_longer_available",
                                "message": "slot full",
                            }
                        }
                    )

            # Intercept booking.book to enforce single winner on occupied_slots
            if path.endswith(".booking.book") and is_receptionist:
                body = json.loads((request.data or b"{}").decode("utf-8"))
                slot_id = str(body.get("slot_id", ""))
                if slot_id in self.occupied_slots and not self.force_both_win:
                    return 409, json.dumps(
                        {
                            "message": {
                                "status": "rejected",
                                "code": "slot_no_longer_available",
                                "message": "slot full",
                            }
                        }
                    )
                status, raw = super().__call__(request, timeout)
                if status == 200:
                    self.occupied_slots.add(slot_id)
                    self.slot_appointments[slot_id] = self.slot_appointments.get(slot_id, 0) + 1
                    self.slot_events[slot_id] = self.slot_events.get(slot_id, 0) + 1
                return status, raw

            # Intercept frappe.client.get_count for per-slot accuracy
            if path.endswith("frappe.client.get_count") and not is_receptionist:
                qs = urllib.parse.parse_qs(parsed.query)
                doctype = qs.get("doctype", [""])[0]
                filters = json.loads(qs.get("filters", ["{}"])[0])
                if doctype == "Appointment" and isinstance(filters, dict) and "scheduled_time" in filters and "ai_operation" not in filters:
                    dt = str(filters["scheduled_time"])
                    sid = f"slot-{dt[:10].replace('-', '')}-{dt[11:16].replace(':', '')}"
                    return 200, json.dumps({"message": self.slot_appointments.get(sid, 0)})
                if doctype == "Event" and isinstance(filters, list):
                    for flt in filters:
                        if isinstance(flt, list) and len(flt) == 3 and flt[0] == "starts_on":
                            dt = str(flt[2])
                            sid = f"slot-{dt[:10].replace('-', '')}-{dt[11:16].replace(':', '')}"
                            return 200, json.dumps({"message": self.slot_events.get(sid, 0)})

            return super().__call__(request, timeout)


def test_slot_helpers() -> None:
    assert slot_id_for_local("2026-12-14", "10:00") == "slot-20261214-1000"
    assert scheduled_time_for_slot("slot-20261214-1630") == "2026-12-14 16:30:00"
    with pytest.raises(ValueError):
        slot_id_for_local("2026-12-14", "25:00")
    with pytest.raises(ValueError):
        scheduled_time_for_slot("bad-slot")


def test_dry_run_modes_exit_zero_with_no_network(capsys: pytest.CaptureFixture[str]) -> None:
    assert acc_c01.main(["--run-id", "c01-dry", "--dry-run"]) == 0
    assert "slot-20261214-1000" in capsys.readouterr().out

    assert acc_c02_c07.main(["--run-id", "c02-dry", "--dry-run"]) == 0
    assert "slot-20261214-1500" in capsys.readouterr().out

    assert acc_c05.main(["--run-id", "c05-dry", "--dry-run"]) == 0
    assert "slot-20261214-1600" in capsys.readouterr().out

    assert acc_c12.main(["--run-id", "c12-dry", "--dry-run"]) == 0
    assert "C-12" in capsys.readouterr().out

    assert acc_g48.main(["--run-id", "g48-dry", "--dry-run"]) == 0
    assert "NET-01" in capsys.readouterr().out


def _apply_gate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    apply_env(monkeypatch, tmp_path)
    monkeypatch.setenv("ACC_STAFF_KEY", "st-key-value")
    monkeypatch.setenv("ACC_STAFF_SECRET", "st-secret-value")


def test_c01_happy_and_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _apply_gate_env(monkeypatch, tmp_path)
    site = _GateFakeTransport(occupied_slots={"slot-20261214-1000"})
    rc = acc_c01.main(
        ["--run-id", "c01-pass", "--date", "2026-12-14", "--time", "10:00"],
        transport=site,
        runner=make_docker().runner,
    )
    assert rc == 0
    bundle = json.loads((tmp_path / "c01-pass" / "c01.records.json").read_text())
    assert bundle["records"][0]["status"] == STATUS_PASS

    # Failure: occupied slot unexpectedly allowed to propose
    bad_site = _GateFakeTransport(occupied_slots={"slot-20261214-1000"}, allow_occupied_propose=True)
    rc_fail = acc_c01.main(
        ["--run-id", "c01-fail"],
        transport=bad_site,
        runner=make_docker().runner,
    )
    assert rc_fail == 1


def test_c02_c07_concurrency_happy_and_double_book_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _apply_gate_env(monkeypatch, tmp_path)
    assert acc_c02_c07.main(["--run-id", "bad-conc", "--concurrency", "1"]) == 2

    site = _GateFakeTransport()
    rc = acc_c02_c07.main(
        ["--run-id", "c02-pass", "--date", "2026-12-14", "--time", "15:00", "--concurrency", "3"],
        transport=site,
        runner=make_docker().runner,
    )
    assert rc == 0
    bundle = json.loads((tmp_path / "c02-pass" / "c02_c07.records.json").read_text())
    assert [r["element"] for r in bundle["records"]] == ["C-02", "C-07"]
    assert all(r["status"] == STATUS_PASS for r in bundle["records"])

    # Failure if two bookings succeed
    bad_site = _GateFakeTransport(force_both_win=True)
    rc_fail = acc_c02_c07.main(
        ["--run-id", "c02-fail", "--concurrency", "2"],
        transport=bad_site,
        runner=make_docker().runner,
    )
    assert rc_fail == 1


def test_c05_staff_lifecycle_happy_and_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _apply_gate_env(monkeypatch, tmp_path)
    assert acc_c05.main(["--run-id", "c05-same", "--time", "16:00", "--reschedule-time", "16:00"]) == 2

    site = _GateFakeTransport()
    rc = acc_c05.main(
        ["--run-id", "c05-pass", "--date", "2026-12-14", "--time", "16:00", "--reschedule-time", "16:30"],
        transport=site,
        runner=make_docker().runner,
    )
    assert rc == 0
    bundle = json.loads((tmp_path / "c05-pass" / "c05.records.json").read_text())
    assert bundle["records"][0]["status"] == STATUS_PASS

    bad_site = _GateFakeTransport(staff_reschedule_status=403)
    rc_fail = acc_c05.main(
        ["--run-id", "c05-fail"],
        transport=bad_site,
        runner=make_docker().runner,
    )
    assert rc_fail == 1


def test_c12_staff_race_happy_and_double_book_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _apply_gate_env(monkeypatch, tmp_path)
    assert acc_c12.main(["--run-id", "c12-same", "--source-time", "11:00", "--target-time", "11:00"]) == 2

    site = _GateFakeTransport()
    rc = acc_c12.main(
        ["--run-id", "c12-pass", "--date", "2026-12-14", "--source-time", "11:00", "--target-time", "11:30"],
        transport=site,
        runner=make_docker().runner,
    )
    assert rc == 0
    bundle = json.loads((tmp_path / "c12-pass" / "c12.records.json").read_text())
    assert bundle["records"][0]["status"] == STATUS_PASS

    bad_site = _GateFakeTransport(force_both_win=True)
    rc_fail = acc_c12.main(
        ["--run-id", "c12-fail"],
        transport=bad_site,
        runner=make_docker().runner,
    )
    assert rc_fail == 1


def test_g48_isolation_probes_happy_and_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _apply_gate_env(monkeypatch, tmp_path)
    site = _GateFakeTransport()

    def _ports_ok(host: str, port: int, timeout: float) -> bool:
        return port == 443

    rc = acc_g48.main(
        ["--run-id", "g48-pass"],
        transport=site,
        runner=make_docker().runner,
        port_probe=_ports_ok,
    )
    assert rc == 0
    bundle = json.loads((tmp_path / "g48-pass" / "g48.records.json").read_text())
    assert len(bundle["records"]) == 7
    assert all(r["status"] == STATUS_PASS for r in bundle["records"])

    # Failure: internal DB port 3306 open + unauthenticated ping returns 200
    bad_site = _GateFakeTransport(unauth_ping_200=True)

    def _ports_exposed(host: str, port: int, timeout: float) -> bool:
        return port in (443, 3306)

    rc_fail = acc_g48.main(
        ["--run-id", "g48-fail", "--skip-docker"],
        transport=bad_site,
        port_probe=_ports_exposed,
    )
    assert rc_fail == 1
    fail_bundle = json.loads((tmp_path / "g48-fail" / "g48.records.json").read_text())
    statuses = {r["element"]: r["status"] for r in fail_bundle["records"]}
    assert statuses["G-48 (NET-01)"] == STATUS_FAIL
    assert statuses["G-48 (AUTH-06)"] == STATUS_FAIL
    assert validate_records(acc_g48.build_records(acc_g48.IsolationOutcome(), "loc", "rev")) == []
