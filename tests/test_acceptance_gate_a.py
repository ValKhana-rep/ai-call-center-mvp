"""Unit tests for Gate A acceptance drivers (C-01, C-02/C-07, C-05, C-12, Frappe boundary)."""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

import acc_c01
import acc_c02_c07
import acc_c05
import acc_c12
import acc_frappe_boundary
from acc_config import Settings, load_settings
from acc_evidence import (
    LABEL_LIVE,
    STATUS_FAIL,
    STATUS_PARTIAL,
    STATUS_PASS,
    EvidenceRecord,
    validate_records,
)
from acc_flow import Outcome
from acc_gate_a import (
    aggregate_status,
    scheduled_time_for_slot,
    slot_id_for_local,
    write_driver_evidence,
)
from tests.acceptance_fake_site import ENV, FakeSite, apply_env, make_docker

GATE_ENV = {
    **ENV,
    "ACC_STAFF_KEY": "st-key-value",
    "ACC_STAFF_SECRET": "st-secret-value",
}


def _gate_settings(*, include_staff: bool = True) -> Settings:
    roles = (
        ("trusted_runtime", "receptionist", "readback", "staff")
        if include_staff
        else ("trusted_runtime", "receptionist", "readback")
    )
    return load_settings(GATE_ENV, roles=roles)


def _slot_from_dt(dt: str) -> str:
    return f"slot-{dt[:10].replace('-', '')}-{dt[11:16].replace(':', '')}"


class _GateFakeTransport(FakeSite):
    """Thread-safe FakeSite extension supporting Gate A drivers and negative failure toggles."""

    def __init__(
        self,
        *,
        occupied_slots: set[str] | None = None,
        force_both_win: bool = False,
        allow_occupied_propose: bool = False,
        unauth_ping_200: bool = False,
        staff_reschedule_status: int = 200,
        staff_unrelated_417: bool = False,
        staff_modified_by: str = "reception.staff@example.test",
        leave_event_open_on_cancel: bool = False,
        skip_event_sync: bool = False,
        mcp_status: int = 404,
        enable_mcp: int = 0,
        race_barrier: threading.Barrier | None = None,
        race_slot: str | None = None,
        serialize_sleep: float = 0.0,
    ) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self.occupied_slots: set[str] = set(occupied_slots or set())
        self.force_both_win = force_both_win
        self.allow_occupied_propose = allow_occupied_propose
        self.unauth_ping_200 = unauth_ping_200
        self.staff_reschedule_status = staff_reschedule_status
        self.staff_unrelated_417 = staff_unrelated_417
        self.staff_modified_by = staff_modified_by
        self.leave_event_open_on_cancel = leave_event_open_on_cancel
        self.skip_event_sync = skip_event_sync
        self.mcp_status = mcp_status
        self.system_settings["enable_mcp"] = enable_mcp
        self.race_barrier = race_barrier
        self.race_slot = race_slot
        self.serialize_sleep = serialize_sleep
        self.slot_appointments: dict[str, int] = dict.fromkeys(self.occupied_slots, 1)
        self.slot_events: dict[str, int] = dict.fromkeys(self.occupied_slots, 1)
        self.booking_settings = {
            "enable_scheduling": 1,
            "appointment_duration": 30,
            "number_of_agents": 1,
        }

    def __call__(self, request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        parsed = urllib.parse.urlsplit(request.full_url)
        path = parsed.path
        method = request.get_method()
        auth = request.headers.get("Authorization", "")
        is_staff = "st-key-value" in auth
        is_receptionist = "rc-key-value" in auth

        is_raced = (path.endswith(".booking.book") and is_receptionist) or (
            is_staff and method == "PUT" and path.startswith("/api/resource/Appointment/")
        )
        if is_raced and self.race_slot is not None:
            raw_body = json.loads((request.data or b"{}").decode("utf-8"))
            req_slot = raw_body.get("slot_id") or (
                _slot_from_dt(str(raw_body["scheduled_time"]))
                if "scheduled_time" in raw_body
                else None
            )
            is_raced = req_slot == self.race_slot
        if is_raced and self.race_barrier is not None:
            self.race_barrier.wait(timeout=5.0)

        with self._lock:
            if is_raced and self.serialize_sleep > 0:
                time.sleep(self.serialize_sleep)
            return self._handle(request, timeout, parsed, path, method, auth)

    def _handle(
        self,
        request: urllib.request.Request,
        timeout: float,
        parsed: urllib.parse.SplitResult,
        path: str,
        method: str,
        auth: str,
    ) -> tuple[int, str]:
        if not auth:
            if path.endswith(".ping") and self.unauth_ping_200:
                return 200, json.dumps({"message": {"status": "ok"}})
            return 401, json.dumps({"exc_type": "AuthenticationError"})

        is_staff = "st-key-value" in auth
        is_receptionist = "rc-key-value" in auth

        if path.endswith(".testonly.journal_probe"):
            return 404, json.dumps({"message": {"status": "rejected", "code": "not_found"}})
        if path == "/api/v2/mcp":
            return self.mcp_status, json.dumps({"error": "mcp_status"})
        if path in (
            "/api/resource/AI%20Settings",
            "/api/resource/System%20Settings",
            "/api/resource/User",
        ):
            return 403, json.dumps({"exc_type": "PermissionError"})

        if is_staff and path.startswith("/api/resource/Appointment/"):
            return self._staff_appointment(request, path, method)

        if is_staff and path.startswith("/api/resource/Event/"):
            ev_id = path.rsplit("/", 1)[-1]
            ev = self.events.get(ev_id)
            if ev is None:
                return 404, json.dumps({"exc_type": "DoesNotExistError"})
            return 200, json.dumps({"data": ev})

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

        if path.endswith(".booking.get_my_appointments") and is_receptionist:
            items = [
                {
                    "appointment_id": name,
                    "starts_at": doc["scheduled_time"],
                    "service_code": "consultation",
                    "version": doc["modified"],
                }
                for name, doc in self.appointments.items()
                if doc.get("status") == "Open"
            ]
            return 200, json.dumps(
                {
                    "message": {
                        "status": "ok",
                        "correlation_id": "corr-1",
                        "data": {"appointments": items, "truncated": False},
                    }
                }
            )

        if path.endswith(".booking.propose_booking") and is_receptionist:
            return self._propose(request, timeout)

        if path.endswith(".booking.book") and is_receptionist:
            return self._book(request, timeout)

        if path.endswith(".booking.reschedule") and is_receptionist:
            return self._reschedule(request)

        if path.endswith(".booking.cancel") and is_receptionist:
            return self._cancel(request)

        if path.endswith("frappe.client.get_value") and not is_receptionist:
            qs = urllib.parse.parse_qs(parsed.query)
            doctype = qs.get("doctype", [""])[0]
            if doctype == "Appointment Booking Settings":
                return 200, json.dumps({"message": self.booking_settings})

        if path.endswith("frappe.client.get_count") and not is_receptionist:
            qs = urllib.parse.parse_qs(parsed.query)
            doctype = qs.get("doctype", [""])[0]
            filters = json.loads(qs.get("filters", ["{}"])[0])
            if (
                doctype == "Appointment"
                and isinstance(filters, dict)
                and "scheduled_time" in filters
                and "ai_operation" not in filters
            ):
                sid = _slot_from_dt(str(filters["scheduled_time"]))
                if filters.get("status") == "Open":
                    cnt = sum(
                        1
                        for d in self.appointments.values()
                        if d.get("status") == "Open"
                        and _slot_from_dt(str(d.get("scheduled_time", ""))) == sid
                    )
                    if cnt == 0 and sid in self.occupied_slots:
                        cnt = self.slot_appointments.get(sid, 1)
                    return 200, json.dumps({"message": cnt})
                return 200, json.dumps({"message": self.slot_appointments.get(sid, 0)})
            if doctype == "Event" and isinstance(filters, list):
                for flt in filters:
                    if isinstance(flt, list) and len(flt) == 3 and flt[0] == "starts_on":
                        sid = _slot_from_dt(str(flt[2]))
                        return 200, json.dumps({"message": self.slot_events.get(sid, 0)})

        return super().__call__(request, timeout)

    def _staff_appointment(
        self, request: urllib.request.Request, path: str, method: str
    ) -> tuple[int, str]:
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
                target_slot = _slot_from_dt(new_dt)
                if target_slot in self.occupied_slots and not self.force_both_win:
                    msg = (
                        "unrelated error"
                        if self.staff_unrelated_417
                        else "Time slot is not available"
                    )
                    return 417, json.dumps({"exc_type": "ValidationError", "message": msg})
                old_slot = _slot_from_dt(str(doc.get("scheduled_time", "")))
                self.occupied_slots.discard(old_slot)
                if target_slot not in self.occupied_slots:
                    self.occupied_slots.add(target_slot)
                    self.slot_appointments[target_slot] = (
                        self.slot_appointments.get(target_slot, 0) + 1
                    )
                    self.slot_events[target_slot] = self.slot_events.get(target_slot, 0) + 1
                doc["scheduled_time"] = new_dt
                doc["modified"] = self._tick()
                doc["modified_by"] = self.staff_modified_by
                ev_id = doc.get("calendar_event")
                if not self.skip_event_sync and ev_id and ev_id in self.events:
                    self.events[ev_id]["starts_on"] = new_dt
                    self.events[ev_id]["modified"] = doc["modified"]
            if "status" in body:
                doc["status"] = body["status"]
                doc["modified"] = self._tick()
                doc["modified_by"] = self.staff_modified_by
                if body["status"] == "Closed":
                    self.occupied_slots.discard(_slot_from_dt(str(doc.get("scheduled_time", ""))))
                    ev_id = doc.get("calendar_event")
                    if not self.leave_event_open_on_cancel and ev_id and ev_id in self.events:
                        self.events[ev_id]["status"] = "Closed"
                        self.events[ev_id]["modified"] = doc["modified"]
            return 200, json.dumps({"data": doc})
        return 405, "{}"

    def _propose(self, request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        body = json.loads((request.data or b"{}").decode("utf-8"))
        action = str(body.get("action", "book"))
        if action == "book":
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
            return super().__call__(request, timeout)

        apmt_id = str(body.get("appointment_id", ""))
        doc = self.appointments.get(apmt_id)
        if doc is None:
            return 404, json.dumps({"message": {"status": "rejected", "code": "not_found"}})
        if str(body.get("expected_version", "")) != str(doc.get("modified", "")):
            return 409, json.dumps({"message": {"status": "rejected", "code": "version_conflict"}})
        if action == "reschedule":
            slot_id = str(body.get("slot_id", ""))
            if slot_id in self.occupied_slots:
                return 409, json.dumps(
                    {"message": {"status": "rejected", "code": "slot_no_longer_available"}}
                )
        op_id = self._next("op")
        tok = self._next("ctok") + "-confirmation-token"
        self.confirmations[tok] = {
            "status": "pending",
            "action": action,
            "target_name": apmt_id,
            "slot_id": body.get("slot_id", ""),
            "proposal_operation": op_id,
            "modified": self._tick(),
        }
        return 200, json.dumps(
            {
                "message": {
                    "status": "committed",
                    "operation_id": op_id,
                    "correlation_id": "corr-1",
                    "data": {"action": action, "confirmation_token": tok},
                }
            }
        )

    def _book(self, request: urllib.request.Request, timeout: float) -> tuple[int, str]:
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
            if not self.skip_event_sync:
                self.slot_events[slot_id] = self.slot_events.get(slot_id, 0) + 1
            else:
                payload = json.loads(raw)
                ev_id = payload.get("message", {}).get("data", {}).get("calendar_event_id")
                if ev_id and ev_id in self.events:
                    self.events[ev_id]["starts_on"] = "2026-12-14 09:00:00"
        return status, raw

    def _reschedule(self, request: urllib.request.Request) -> tuple[int, str]:
        body = json.loads((request.data or b"{}").decode("utf-8"))
        apmt_id = str(body.get("appointment_id", ""))
        new_slot = str(body.get("new_slot_id", ""))
        doc = self.appointments.get(apmt_id)
        if doc is None:
            return 404, json.dumps({"message": {"status": "rejected", "code": "not_found"}})
        old_slot = _slot_from_dt(str(doc.get("scheduled_time", "")))
        new_dt = scheduled_time_for_slot(new_slot)
        self.occupied_slots.discard(old_slot)
        self.occupied_slots.add(new_slot)
        op_id = self._next("op")
        doc["scheduled_time"] = new_dt
        doc["modified"] = self._tick()
        doc["ai_last_operation"] = op_id
        ev_id = doc.get("calendar_event")
        if ev_id and ev_id in self.events:
            self.events[ev_id]["starts_on"] = new_dt
            self.events[ev_id]["modified"] = doc["modified"]
        return 200, json.dumps(
            {
                "message": {
                    "status": "committed",
                    "operation_id": op_id,
                    "correlation_id": "corr-1",
                    "data": {
                        "appointment_id": apmt_id,
                        "status": "Open",
                        "version": doc["modified"],
                    },
                }
            }
        )

    def _cancel(self, request: urllib.request.Request) -> tuple[int, str]:
        body = json.loads((request.data or b"{}").decode("utf-8"))
        apmt_id = str(body.get("appointment_id", ""))
        doc = self.appointments.get(apmt_id)
        if doc is None:
            return 404, json.dumps({"message": {"status": "rejected", "code": "not_found"}})
        old_slot = _slot_from_dt(str(doc.get("scheduled_time", "")))
        self.occupied_slots.discard(old_slot)
        op_id = self._next("op")
        doc["status"] = "Closed"
        doc["modified"] = self._tick()
        doc["ai_last_operation"] = op_id
        ev_id = doc.get("calendar_event")
        if not self.leave_event_open_on_cancel and ev_id and ev_id in self.events:
            self.events[ev_id]["status"] = "Closed"
            self.events[ev_id]["modified"] = doc["modified"]
        return 200, json.dumps(
            {
                "message": {
                    "status": "committed",
                    "operation_id": op_id,
                    "correlation_id": "corr-1",
                    "data": {
                        "appointment_id": apmt_id,
                        "status": "Closed",
                        "version": doc["modified"],
                    },
                }
            }
        )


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

    assert acc_frappe_boundary.main(["--run-id", "fb-dry", "--dry-run"]) == 0
    assert "FB-NET-01" in capsys.readouterr().out


def _apply_gate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    apply_env(monkeypatch, tmp_path)
    monkeypatch.setenv("ACC_STAFF_KEY", "st-key-value")
    monkeypatch.setenv("ACC_STAFF_SECRET", "st-secret-value")


def test_c01_happy_and_negative_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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

    # Negative: free (unoccupied) slot must NOT pass
    empty_site = _GateFakeTransport(occupied_slots=set())
    assert (
        acc_c01.main(
            ["--run-id", "c01-empty", "--date", "2026-12-14", "--time", "10:00"],
            transport=empty_site,
            runner=make_docker().runner,
        )
        == 1
    )
    assert (
        json.loads((tmp_path / "c01-empty" / "c01.records.json").read_text())["records"][0][
            "status"
        ]
        == STATUS_FAIL
    )

    # Negative: off-grid slot (10:10) must NOT pass even if occupied
    offgrid_site = _GateFakeTransport(occupied_slots={"slot-20261214-1010"})
    assert (
        acc_c01.main(
            ["--run-id", "c01-offgrid", "--date", "2026-12-14", "--time", "10:10"],
            transport=offgrid_site,
            runner=make_docker().runner,
        )
        == 1
    )
    assert (
        json.loads((tmp_path / "c01-offgrid" / "c01.records.json").read_text())["records"][0][
            "status"
        ]
        == STATUS_FAIL
    )

    # Negative: occupied slot unexpectedly allowed to propose
    bad_site = _GateFakeTransport(
        occupied_slots={"slot-20261214-1000"}, allow_occupied_propose=True
    )
    assert (
        acc_c01.main(
            ["--run-id", "c01-fail"],
            transport=bad_site,
            runner=make_docker().runner,
        )
        == 1
    )


def test_c02_c07_concurrency_happy_double_book_and_non_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _apply_gate_env(monkeypatch, tmp_path)
    assert acc_c02_c07.main(["--run-id", "bad-conc", "--concurrency", "1"]) == 2

    site = _GateFakeTransport(race_barrier=threading.Barrier(3))
    rc = acc_c02_c07.main(
        ["--run-id", "c02-pass", "--date", "2026-12-14", "--time", "15:00", "--concurrency", "3"],
        transport=site,
        runner=make_docker().runner,
    )
    assert rc == 0
    bundle = json.loads((tmp_path / "c02-pass" / "c02_c07.records.json").read_text())
    assert [r["element"] for r in bundle["records"]] == ["C-02", "C-07"]
    assert all(r["status"] == STATUS_PASS for r in bundle["records"])
    assert bundle["metadata"]["overlap_observed"] is True

    # Failure if two bookings succeed
    bad_site = _GateFakeTransport(force_both_win=True, race_barrier=threading.Barrier(2))
    assert (
        acc_c02_c07.main(
            ["--run-id", "c02-fail", "--concurrency", "2"],
            transport=bad_site,
            runner=make_docker().runner,
        )
        == 1
    )

    # Negative: non-overlapping timestamps => INDETERMINATE (STATUS_PARTIAL), never PASS
    seq_site = _GateFakeTransport(race_barrier=None)
    monkeypatch.setattr(acc_c02_c07, "windows_overlap", lambda _w: False)
    rc_ind = acc_c02_c07.main(
        ["--run-id", "c02-no-overlap", "--concurrency", "2"],
        transport=seq_site,
        runner=make_docker().runner,
    )
    assert rc_ind == 1
    ind_bundle = json.loads((tmp_path / "c02-no-overlap" / "c02_c07.records.json").read_text())
    assert all(r["status"] == STATUS_PARTIAL for r in ind_bundle["records"])
    assert "INDETERMINATE" in ind_bundle["records"][0]["missing"][0]


def test_c05_lifecycle_happy_and_negative_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _apply_gate_env(monkeypatch, tmp_path)
    assert (
        acc_c05.main(["--run-id", "c05-same", "--time", "16:00", "--reschedule-time", "16:00"]) == 2
    )

    site = _GateFakeTransport()
    rc = acc_c05.main(
        [
            "--run-id",
            "c05-pass",
            "--date",
            "2026-12-14",
            "--time",
            "16:00",
            "--reschedule-time",
            "16:30",
        ],
        transport=site,
        runner=make_docker().runner,
    )
    assert rc == 0
    bundle = json.loads((tmp_path / "c05-pass" / "c05.records.json").read_text())
    assert [r["element"] for r in bundle["records"]] == ["C-05 (AI E2E-29)", "C-05 (Staff native)"]
    assert all(r["status"] == STATUS_PASS for r in bundle["records"])

    # Negative: wrong modified_by after staff operations
    wrong_actor = _GateFakeTransport(staff_modified_by="Administrator")
    assert (
        acc_c05.main(
            ["--run-id", "c05-bad-actor"], transport=wrong_actor, runner=make_docker().runner
        )
        == 1
    )
    actor_bundle = json.loads((tmp_path / "c05-bad-actor" / "c05.records.json").read_text())
    assert actor_bundle["records"][1]["status"] == STATUS_FAIL

    # Negative: Event left Open after cancel
    open_ev = _GateFakeTransport(leave_event_open_on_cancel=True)
    assert (
        acc_c05.main(["--run-id", "c05-open-ev"], transport=open_ev, runner=make_docker().runner)
        == 1
    )


def test_c12_staff_race_happy_and_negative_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _apply_gate_env(monkeypatch, tmp_path)
    assert (
        acc_c12.main(["--run-id", "c12-same", "--source-time", "11:00", "--target-time", "11:00"])
        == 2
    )

    site = _GateFakeTransport(race_barrier=threading.Barrier(2), race_slot="slot-20261214-1130")
    rc = acc_c12.main(
        [
            "--run-id",
            "c12-pass",
            "--date",
            "2026-12-14",
            "--source-time",
            "11:00",
            "--target-time",
            "11:30",
        ],
        transport=site,
        runner=make_docker().runner,
    )
    assert rc == 0
    bundle = json.loads((tmp_path / "c12-pass" / "c12.records.json").read_text())
    assert bundle["records"][0]["status"] == STATUS_PASS
    assert bundle["metadata"]["overlap_observed"] is True

    # Negative: unrelated 417 staff refusal (not Time slot is not available)
    class _StaffLosesUnrelated417(_GateFakeTransport):
        def __call__(self, request: urllib.request.Request, timeout: float) -> tuple[int, str]:
            auth = request.headers.get("Authorization", "")
            if "st-key-value" in auth and request.get_method() == "PUT":
                assert self.race_barrier is not None
                self.race_barrier.wait(timeout=5.0)
                time.sleep(0.01)
                parsed = urllib.parse.urlsplit(request.full_url)
                with self._lock:
                    return self._handle(request, timeout, parsed, parsed.path, "PUT", auth)
            return super().__call__(request, timeout)

    bad_417 = _StaffLosesUnrelated417(
        race_barrier=threading.Barrier(2),
        race_slot="slot-20261214-1130",
        staff_unrelated_417=True,
    )
    assert (
        acc_c12.main(["--run-id", "c12-bad-417"], transport=bad_417, runner=make_docker().runner)
        == 1
    )

    # Negative: Event mismatch (Event not synced / events_in_slot delta != 1)
    mismatch_site = _GateFakeTransport(
        race_barrier=threading.Barrier(2),
        race_slot="slot-20261214-1130",
        skip_event_sync=True,
    )
    assert (
        acc_c12.main(
            ["--run-id", "c12-ev-mismatch"],
            transport=mismatch_site,
            runner=make_docker().runner,
        )
        == 1
    )

    # Negative: non-overlapping timestamps => INDETERMINATE (STATUS_PARTIAL)
    seq_site = _GateFakeTransport(race_barrier=None, race_slot="slot-20261214-1130")
    monkeypatch.setattr(acc_c12, "windows_overlap", lambda _w: False)
    rc_ind = acc_c12.main(
        ["--run-id", "c12-no-overlap"],
        transport=seq_site,
        runner=make_docker().runner,
    )
    assert rc_ind == 1
    ind_bundle = json.loads((tmp_path / "c12-no-overlap" / "c12.records.json").read_text())
    assert ind_bundle["records"][0]["status"] == STATUS_PARTIAL
    assert "INDETERMINATE" in ind_bundle["records"][0]["missing"][0]


def test_frappe_boundary_happy_and_negative_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _apply_gate_env(monkeypatch, tmp_path)
    # Missing explicit --probe-host / --ingress-port => exit 2
    assert acc_frappe_boundary.main(["--run-id", "fb-missing-args", "--skip-docker"]) == 2

    site = _GateFakeTransport()

    def _ports_ok(host: str, port: int, timeout: float) -> bool:
        return port == 8090

    rc = acc_frappe_boundary.main(
        [
            "--run-id",
            "fb-pass",
            "--probe-host",
            "100.100.156.33",
            "--ingress-port",
            "8090",
            "--vantage",
            "hub-test",
        ],
        transport=site,
        runner=make_docker().runner,
        port_probe=_ports_ok,
    )
    assert rc == 0
    bundle = json.loads((tmp_path / "fb-pass" / "frappe_boundary.records.json").read_text())
    assert len(bundle["records"]) == 7
    assert all(r["status"] == STATUS_PASS for r in bundle["records"])
    assert bundle["metadata"]["vantage"] == "hub-test"

    # Negative: MCP returns 403 (NOT a pass; must be 404)
    mcp_403_site = _GateFakeTransport(mcp_status=403)
    rc_403 = acc_frappe_boundary.main(
        [
            "--run-id",
            "fb-mcp-403",
            "--probe-host",
            "100.100.156.33",
            "--ingress-port",
            "8090",
            "--skip-docker",
        ],
        transport=mcp_403_site,
        port_probe=_ports_ok,
    )
    assert rc_403 == 1
    mcp_bundle = json.loads((tmp_path / "fb-mcp-403" / "frappe_boundary.records.json").read_text())
    statuses_403 = {r["element"]: r["status"] for r in mcp_bundle["records"]}
    assert statuses_403["FB-AUTH-01"] == STATUS_FAIL

    # Negative: Port check without live control => FB-NET-01..04 INDETERMINATE (STATUS_PARTIAL)
    def _all_closed(host: str, port: int, timeout: float) -> bool:
        return False

    rc_no_ctrl = acc_frappe_boundary.main(
        [
            "--run-id",
            "fb-no-ctrl",
            "--probe-host",
            "100.100.156.33",
            "--ingress-port",
            "8090",
            "--skip-docker",
        ],
        transport=site,
        port_probe=_all_closed,
    )
    assert rc_no_ctrl == 1
    no_ctrl_bundle = json.loads(
        (tmp_path / "fb-no-ctrl" / "frappe_boundary.records.json").read_text()
    )
    statuses_ctrl = {r["element"]: r["status"] for r in no_ctrl_bundle["records"]}
    assert statuses_ctrl["FB-NET-01"] == STATUS_PARTIAL
    assert statuses_ctrl["FB-NET-05"] == STATUS_FAIL
    assert (
        validate_records(
            acc_frappe_boundary.build_records(acc_frappe_boundary.BoundaryOutcome(), "loc", "rev")
        )
        == []
    )


def test_aggregate_summary_status_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _apply_gate_env(monkeypatch, tmp_path)
    settings = _gate_settings()
    r_pass = EvidenceRecord(
        element="FB-NET-01",
        requirement="req",
        method="method",
        tested_revision="rev",
        expected="exp",
        actual="act",
        evidence_location="loc",
        limitations="lim",
        label=LABEL_LIVE,
        tier="product-host scripted",
        status=STATUS_PASS,
    )
    r_fail = EvidenceRecord(
        element="FB-AUTH-01",
        requirement="req",
        method="method",
        tested_revision="rev",
        expected="exp",
        actual="act",
        evidence_location="loc",
        limitations="lim",
        label=LABEL_LIVE,
        tier="product-host scripted",
        status=STATUS_FAIL,
    )
    assert aggregate_status([r_pass, r_fail]) == (False, STATUS_FAIL)
    run_dir = tmp_path / "agg-test"
    run_dir.mkdir()
    outcome = Outcome(completed=True)
    outcome.check("one", True, "ok")
    rc = write_driver_evidence(
        run_dir=run_dir,
        run_id="agg-test",
        title="agg",
        md_name="agg.md",
        json_name="agg.records.json",
        records=[r_pass, r_fail],
        extra_json={"run_id": "agg-test"},
        settings=settings,
        outcome=outcome,
        passed=True,
    )
    assert rc == 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["passed"] is False
    assert summary["status"] == STATUS_FAIL
