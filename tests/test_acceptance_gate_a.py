"""Unit tests for Gate A acceptance drivers (C-01, C-02/C-07, C-05, C-12, Frappe boundary)."""

from __future__ import annotations

import datetime
import functools
import http.client
import json
import threading
import time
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
    return f"slot-{dt[:10].replace('-', '')}-{dt[11:16].replace(':', '')}-sunrise-sound-bath"


def _request_json_body(request: urllib.request.Request) -> dict[str, Any]:
    raw = request.data
    if raw is None:
        return {}
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("utf-8")
    elif isinstance(raw, memoryview):
        text = raw.tobytes().decode("utf-8")
    else:
        raise TypeError(f"unexpected request.data type: {type(raw)!r}")
    parsed = json.loads(text or "{}")
    return dict(parsed) if isinstance(parsed, dict) else {}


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
        staff_diagnostic_only_417: bool = False,
        staff_modified_by: str = "reception.staff@example.test",
        leave_event_open_on_cancel: bool = False,
        leave_src_event_closed_on_loss: bool = False,
        skip_event_sync: bool = False,
        mcp_status: int = 404,
        enable_mcp: int = 0,
        number_of_agents: int = 1,
        advance_booking_days: int = 30,
        holidays: list[dict[str, Any]] | None = None,
        stale_version_status: int = 409,
        stale_version_code: str = "version_conflict",
        c05_keep_new_slot_offered: bool = False,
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
        self.staff_diagnostic_only_417 = staff_diagnostic_only_417
        self.staff_modified_by = staff_modified_by
        self.leave_event_open_on_cancel = leave_event_open_on_cancel
        self.leave_src_event_closed_on_loss = leave_src_event_closed_on_loss
        self.skip_event_sync = skip_event_sync
        self.mcp_status = mcp_status
        self.system_settings["enable_mcp"] = enable_mcp
        self.system_settings["time_zone"] = "America/New_York"
        self.stale_version_status = stale_version_status
        self.stale_version_code = stale_version_code
        self.c05_keep_new_slot_offered = c05_keep_new_slot_offered
        self.race_barrier = race_barrier
        self.race_slot = race_slot
        self.serialize_sleep = serialize_sleep
        self.slot_appointments: dict[str, int] = dict.fromkeys(self.occupied_slots, 1)
        self.slot_events: dict[str, int] = dict.fromkeys(self.occupied_slots, 1)
        self.holiday_lists: dict[str, dict[str, Any]] = {
            "Demo Holidays": {"name": "Demo Holidays", "holidays": list(holidays or [])}
        }
        self.booking_settings: dict[str, Any] = {
            "enable_scheduling": 1,
            "appointment_duration": 30,
            "number_of_agents": number_of_agents,
            "advance_booking_days": advance_booking_days,
            "holiday_list": "Demo Holidays",
            "availability_of_slots": [
                {"day_of_week": d, "from_time": "09:00:00", "to_time": "17:00:00"}
                for d in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
            ],
        }

    def __call__(self, request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        if any(ch <= " " for ch in request.selector):  # what http.client refuses to send
            raise http.client.InvalidURL("URL can't contain control characters")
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
            raw_body = _request_json_body(request)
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
            ev_id = urllib.parse.unquote(path.rsplit("/", 1)[-1])
            ev = self.events.get(ev_id)
            if ev is None:
                return 404, json.dumps({"exc_type": "DoesNotExistError"})
            return 200, json.dumps({"data": ev})

        if path.endswith(".booking.find_slots"):
            status, raw = super().__call__(request, timeout)
            if status == 200:
                qs = urllib.parse.parse_qs(parsed.query)
                day = str(qs.get("local_date", ["2026-12-14"])[0]).replace("-", "")
                payload = json.loads(raw)
                all_slots = [
                    {"slot_id": f"slot-{day}-{hhmm}-sunrise-sound-bath"}
                    for hhmm in ("0900", "1000", "1100", "1500", "1600", "1630")
                ]
                payload["message"]["data"]["slots"] = [
                    s
                    for s in all_slots
                    if s["slot_id"] not in self.occupied_slots or self.c05_keep_new_slot_offered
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

        if path.endswith("frappe.client.get") and not is_receptionist:
            qs = urllib.parse.parse_qs(parsed.query)
            doctype = qs.get("doctype", [""])[0]
            name = qs.get("name", [""])[0]
            if doctype == "Appointment Booking Settings":
                return 200, json.dumps({"message": self.booking_settings})
            if doctype == "Holiday List":
                hl = self.holiday_lists.get(name)
                if hl is None:
                    return 404, json.dumps({"exc_type": "DoesNotExistError"})
                return 200, json.dumps({"message": hl})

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
        apmt_id = urllib.parse.unquote(path.rsplit("/", 1)[-1])
        doc = self.appointments.get(apmt_id)
        if doc is None:
            return 404, json.dumps({"exc_type": "DoesNotExistError"})
        if method == "GET":
            return 200, json.dumps({"data": doc})
        if method == "PUT":
            body = _request_json_body(request)
            if "scheduled_time" in body:
                if self.staff_reschedule_status != 200:
                    return self.staff_reschedule_status, json.dumps({"exc_type": "ValidationError"})
                new_dt = str(body["scheduled_time"])
                target_slot = _slot_from_dt(new_dt)
                if target_slot in self.occupied_slots and not self.force_both_win:
                    if self.leave_src_event_closed_on_loss:
                        src_ev = doc.get("calendar_event")
                        if src_ev and src_ev in self.events:
                            self.events[src_ev]["status"] = "Closed"
                    msg = (
                        "unrelated error"
                        if (self.staff_unrelated_417 or self.staff_diagnostic_only_417)
                        else "Time slot is not available"
                    )
                    err_body: dict[str, Any] = {
                        "exc_type": "ValidationError",
                        "exception": f"frappe.exceptions.ValidationError: {msg}",
                        "_server_messages": json.dumps([json.dumps({"message": msg})]),
                    }
                    if self.staff_diagnostic_only_417:
                        err_body["exc"] = '["Traceback: Time slot is not available"]'
                    return 417, json.dumps(err_body)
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
        body = _request_json_body(request)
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
            return self.stale_version_status, json.dumps(
                {"message": {"status": "rejected", "code": self.stale_version_code}}
            )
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
        body = _request_json_body(request)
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
        body = _request_json_body(request)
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
        body = _request_json_body(request)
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
    assert slot_id_for_local("2026-12-14", "10:00") == "slot-20261214-1000-sunrise-sound-bath"
    assert (
        slot_id_for_local("2026-12-14", "10:00", "bamboo-deep-tissue")
        == "slot-20261214-1000-bamboo-deep-tissue"
    )
    assert scheduled_time_for_slot("slot-20261214-1630-sunrise-sound-bath") == "2026-12-14 16:30:00"
    with pytest.raises(ValueError):
        scheduled_time_for_slot("slot-20261214-1630")
    with pytest.raises(ValueError):
        slot_id_for_local("2026-12-14", "25:00")
    with pytest.raises(ValueError):
        scheduled_time_for_slot("bad-slot")


def test_dry_run_modes_exit_zero_with_no_network(capsys: pytest.CaptureFixture[str]) -> None:
    assert acc_c01.main(["--run-id", "c01-dry", "--dry-run"]) == 0
    assert "slot-20261214-1000-sunrise-sound-bath" in capsys.readouterr().out

    assert acc_c02_c07.main(["--run-id", "c02-dry", "--dry-run"]) == 0
    assert "slot-20261214-1500-sunrise-sound-bath" in capsys.readouterr().out

    assert acc_c05.main(["--run-id", "c05-dry", "--dry-run"]) == 0
    assert "slot-20261214-1600-sunrise-sound-bath" in capsys.readouterr().out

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
    # main() takes no clock and the slot must be in the future: pin "now" before the slot date.
    monkeypatch.setattr(
        acc_c01,
        "run_occupied_slot_check",
        functools.partial(
            acc_c01.run_occupied_slot_check,
            now_fn=lambda: datetime.datetime(2026, 12, 10, 12, 0, 0),
        ),
    )
    site = _GateFakeTransport(occupied_slots={"slot-20261214-1000-sunrise-sound-bath"})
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
    offgrid_site = _GateFakeTransport(occupied_slots={"slot-20261214-1010-sunrise-sound-bath"})
    assert (
        acc_c01.main(
            ["--run-id", "c01-offgrid", "--date", "2026-12-14", "--time", "10:10"],
            transport=offgrid_site,
            runner=make_docker().runner,
        )
        == 1
    )
    offgrid_bundle = json.loads((tmp_path / "c01-offgrid" / "c01.records.json").read_text())
    assert offgrid_bundle["records"][0]["status"] == STATUS_PARTIAL
    assert "INDETERMINATE" in offgrid_bundle["records"][0]["missing"][0]
    assert "time=10:10 is off-grid for Monday (30m)" in offgrid_bundle["records"][0]["missing"][0]

    # Negative: occupied slot unexpectedly allowed to propose
    bad_site = _GateFakeTransport(
        occupied_slots={"slot-20261214-1000-sunrise-sound-bath"}, allow_occupied_propose=True
    )
    assert (
        acc_c01.main(
            ["--run-id", "c01-fail"],
            transport=bad_site,
            runner=make_docker().runner,
        )
        == 1
    )
    assert (
        json.loads((tmp_path / "c01-fail" / "c01.records.json").read_text())["records"][0]["status"]
        == STATUS_FAIL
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

    site = _GateFakeTransport(
        race_barrier=threading.Barrier(2), race_slot="slot-20261214-1130-sunrise-sound-bath"
    )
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
        race_slot="slot-20261214-1130-sunrise-sound-bath",
        staff_unrelated_417=True,
    )
    assert (
        acc_c12.main(["--run-id", "c12-bad-417"], transport=bad_417, runner=make_docker().runner)
        == 1
    )

    # Negative: Event mismatch (Event not synced / events_in_slot delta != 1)
    mismatch_site = _GateFakeTransport(
        race_barrier=threading.Barrier(2),
        race_slot="slot-20261214-1130-sunrise-sound-bath",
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
    seq_site = _GateFakeTransport(
        race_barrier=None, race_slot="slot-20261214-1130-sunrise-sound-bath"
    )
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
    # Missing explicit --probe-host / --ingress-port / --mcp-mode => exit 2
    assert acc_frappe_boundary.main(["--run-id", "fb-missing-args", "--skip-docker"]) == 2
    assert (
        acc_frappe_boundary.main(
            [
                "--run-id",
                "fb-missing-mcp",
                "--probe-host",
                "hub.example.test",
                "--ingress-port",
                "443",
                "--skip-docker",
            ]
        )
        == 2
    )

    site = _GateFakeTransport()

    def _ports_ok(host: str, port: int, timeout: float) -> bool:
        return port == 443

    rc = acc_frappe_boundary.main(
        [
            "--run-id",
            "fb-pass",
            "--probe-host",
            "hub.example.test",
            "--ingress-port",
            "443",
            "--mcp-mode",
            "disabled",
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
    assert bundle["metadata"]["observed_vantage"]

    # Negative: MCP disabled mode returns 403 (NOT a pass; must be 404)
    mcp_403_site = _GateFakeTransport(mcp_status=403)
    rc_403 = acc_frappe_boundary.main(
        [
            "--run-id",
            "fb-mcp-403",
            "--probe-host",
            "hub.example.test",
            "--ingress-port",
            "443",
            "--mcp-mode",
            "disabled",
            "--skip-docker",
        ],
        transport=mcp_403_site,
        port_probe=_ports_ok,
    )
    assert rc_403 == 1
    mcp_bundle = json.loads((tmp_path / "fb-mcp-403" / "frappe_boundary.records.json").read_text())
    statuses_403 = {r["element"]: r["status"] for r in mcp_bundle["records"]}
    assert statuses_403["FB-AUTH-01"] == STATUS_FAIL
    assert "--skip-docker" in mcp_bundle["records"][0]["limitations"]

    # Negative: disabled mode with enable_mcp=1 + 404 => FAIL
    mcp_on_404_site = _GateFakeTransport(enable_mcp=1, mcp_status=404)
    rc_on_404 = acc_frappe_boundary.main(
        [
            "--run-id",
            "fb-mcp-on-404",
            "--probe-host",
            "hub.example.test",
            "--ingress-port",
            "443",
            "--mcp-mode",
            "disabled",
            "--skip-docker",
        ],
        transport=mcp_on_404_site,
        port_probe=_ports_ok,
    )
    assert rc_on_404 == 1
    on_404_bundle = json.loads(
        (tmp_path / "fb-mcp-on-404" / "frappe_boundary.records.json").read_text()
    )
    assert {r["element"]: r["status"] for r in on_404_bundle["records"]}[
        "FB-AUTH-01"
    ] == STATUS_FAIL

    # Positive & negative: nod-allowlist mode (enable_mcp=1 + receptionist 403 => PASS; 200 => FAIL)
    nod_ok_site = _GateFakeTransport(enable_mcp=1, mcp_status=403)
    rc_nod_ok = acc_frappe_boundary.main(
        [
            "--run-id",
            "fb-nod-ok",
            "--probe-host",
            "hub.example.test",
            "--ingress-port",
            "443",
            "--mcp-mode",
            "nod-allowlist",
            "--skip-docker",
        ],
        transport=nod_ok_site,
        port_probe=_ports_ok,
    )
    assert rc_nod_ok == 0
    nod_bundle = json.loads((tmp_path / "fb-nod-ok" / "frappe_boundary.records.json").read_text())
    assert all(r["status"] == STATUS_PASS for r in nod_bundle["records"])
    assert "docs/12" in nod_bundle["records"][0]["limitations"]

    nod_bad_site = _GateFakeTransport(enable_mcp=1, mcp_status=200)
    rc_nod_bad = acc_frappe_boundary.main(
        [
            "--run-id",
            "fb-nod-bad",
            "--probe-host",
            "hub.example.test",
            "--ingress-port",
            "443",
            "--mcp-mode",
            "nod-allowlist",
            "--skip-docker",
        ],
        transport=nod_bad_site,
        port_probe=_ports_ok,
    )
    assert rc_nod_bad == 1

    # Negative (B1): probe-host/ingress-port mismatch against base_url => FB-NET-05 & FB-NET-01 FAIL
    rc_unbound = acc_frappe_boundary.main(
        [
            "--run-id",
            "fb-unbound",
            "--probe-host",
            "100.100.156.33",
            "--ingress-port",
            "8090",
            "--mcp-mode",
            "disabled",
            "--skip-docker",
        ],
        transport=site,
        port_probe=lambda h, p, t: p == 8090,
    )
    assert rc_unbound == 1
    unbound_bundle = json.loads(
        (tmp_path / "fb-unbound" / "frappe_boundary.records.json").read_text()
    )
    statuses_unbound = {r["element"]: r["status"] for r in unbound_bundle["records"]}
    assert statuses_unbound["FB-NET-05"] == STATUS_FAIL
    assert statuses_unbound["FB-NET-01"] == STATUS_FAIL

    # Negative: Port check without live control => FB-NET-01..04 INDETERMINATE (STATUS_PARTIAL)
    def _all_closed(host: str, port: int, timeout: float) -> bool:
        return False

    rc_no_ctrl = acc_frappe_boundary.main(
        [
            "--run-id",
            "fb-no-ctrl",
            "--probe-host",
            "hub.example.test",
            "--ingress-port",
            "443",
            "--mcp-mode",
            "disabled",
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
    run_dir.mkdir(mode=0o700)
    run_dir.chmod(0o700)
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


def test_sol_blocker_negative_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from acc_client import AcceptanceClient

    _apply_gate_env(monkeypatch, tmp_path)
    settings = _gate_settings()

    # B2: diagnostic-only "Time slot is not available" in exc traceback must FAIL C-12
    diag_site = _GateFakeTransport(staff_diagnostic_only_417=True, serialize_sleep=0.05)
    diag_outcome = acc_c12.run_staff_race(
        AcceptanceClient(settings.base_url, transport=diag_site),
        settings,
        contact_ref="acc-synthetic-001@example.test",
        local_date="2026-12-14",
        source_hhmm="11:00",
        target_hhmm="11:30",
        run_id="c12-diag",
    )
    assert not diag_outcome.passed
    assert len(diag_outcome.request_windows) == 2

    # B2: source Event closed when staff loses must FAIL C-12
    ev_closed_site = _GateFakeTransport(leave_src_event_closed_on_loss=True, serialize_sleep=0.05)
    ev_closed_outcome = acc_c12.run_staff_race(
        AcceptanceClient(settings.base_url, transport=ev_closed_site),
        settings,
        contact_ref="acc-synthetic-001@example.test",
        local_date="2026-12-14",
        source_hhmm="11:00",
        target_hhmm="11:30",
        run_id="c12-ev-closed",
    )
    assert not ev_closed_outcome.passed

    # B3: past / holiday / out-of-window slot => INDETERMINATE (STATUS_PARTIAL), never PASS
    c01_site = _GateFakeTransport(occupied_slots={"slot-20261214-1000-sunrise-sound-bath"})
    past_out = acc_c01.run_occupied_slot_check(
        AcceptanceClient(settings.base_url, transport=c01_site),
        settings,
        contact_ref="acc-synthetic-001@example.test",
        local_date="2026-12-14",
        time_hhmm="10:00",
        run_id="c01-past",
        now_fn=lambda: datetime.datetime(2026, 12, 14, 12, 0, 0),
    )
    assert not past_out.passed
    assert acc_c01.build_records(past_out, "loc", "rev")[0].status == STATUS_PARTIAL

    hol_site = _GateFakeTransport(
        occupied_slots={"slot-20261214-1000-sunrise-sound-bath"},
        holidays=[{"holiday_date": "2026-12-14", "is_half_day": 0}],
    )
    hol_out = acc_c01.run_occupied_slot_check(
        AcceptanceClient(settings.base_url, transport=hol_site),
        settings,
        contact_ref="acc-synthetic-001@example.test",
        local_date="2026-12-14",
        time_hhmm="10:00",
        run_id="c01-hol",
        now_fn=lambda: datetime.datetime(2026, 12, 10, 12, 0, 0),
    )
    assert not hol_out.passed
    assert acc_c01.build_records(hol_out, "loc", "rev")[0].status == STATUS_PARTIAL
    assert "in_future=True, in_window=True" in hol_out.precondition_detail
    assert "is_holiday=True" in hol_out.precondition_detail

    win_site = _GateFakeTransport(
        occupied_slots={"slot-20261214-1000-sunrise-sound-bath"},
        advance_booking_days=1,
    )
    win_out = acc_c01.run_occupied_slot_check(
        AcceptanceClient(settings.base_url, transport=win_site),
        settings,
        contact_ref="acc-synthetic-001@example.test",
        local_date="2026-12-14",
        time_hhmm="10:00",
        run_id="c01-win",
        now_fn=lambda: datetime.datetime(2026, 12, 10, 12, 0, 0),
    )
    assert not win_out.passed
    assert acc_c01.build_records(win_out, "loc", "rev")[0].status == STATUS_PARTIAL
    assert "in_future=True, in_window=False (days_ahead=4, max=1)" in win_out.precondition_detail
    assert "is_holiday=False" in win_out.precondition_detail

    # B4: pre-occupied slot => FAIL; pool capacity != 1 => C-07 INDETERMINATE (STATUS_PARTIAL)
    rc_busy = acc_c02_c07.main(
        ["--run-id", "c02-busy", "--date", "2026-12-14", "--time", "15:00"],
        transport=_GateFakeTransport(occupied_slots={"slot-20261214-1500-sunrise-sound-bath"}),
        runner=make_docker().runner,
    )
    assert rc_busy == 1

    rc_cap2 = acc_c02_c07.main(
        ["--run-id", "c02-cap2", "--date", "2026-12-14", "--time", "15:00"],
        transport=_GateFakeTransport(number_of_agents=2, serialize_sleep=0.05),
        runner=make_docker().runner,
    )
    assert rc_cap2 == 1
    cap2_bundle = json.loads((tmp_path / "c02-cap2" / "c02_c07.records.json").read_text())
    cap2_statuses = {r["element"]: r["status"] for r in cap2_bundle["records"]}
    assert cap2_statuses["C-07"] == STATUS_PARTIAL
    assert len(cap2_bundle["metadata"]["request_windows"]) == 4

    # B5: stale version wrong code => FAIL; find_slots after reschedule fails => FAIL
    rc_bad_ver = acc_c05.main(
        ["--run-id", "c05-bad-ver", "--date", "2026-12-14"],
        transport=_GateFakeTransport(
            stale_version_status=400, stale_version_code="invalid_request"
        ),
        runner=make_docker().runner,
    )
    assert rc_bad_ver == 1

    rc_bad_slots = acc_c05.main(
        ["--run-id", "c05-bad-slots", "--date", "2026-12-14"],
        transport=_GateFakeTransport(c05_keep_new_slot_offered=True),
        runner=make_docker().runner,
    )
    assert rc_bad_slots == 1


def test_frappe_boundary_alternate_control_port_ingress_closed_indeterminate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from acc_client import AcceptanceClient

    _apply_gate_env(monkeypatch, tmp_path)
    settings = _gate_settings()
    site = _GateFakeTransport()
    parsed = urllib.parse.urlsplit(settings.base_url)
    host = parsed.hostname or "localhost"
    ingress_port = parsed.port or 443
    # Alternate control_port (9443) is open, but direct ingress_port is closed.
    outcome = acc_frappe_boundary.run_boundary_probes(
        AcceptanceClient(settings.base_url, transport=site),
        settings,
        probe_host=host,
        ingress_port=ingress_port,
        control_port=9443,
        mcp_mode="disabled",
        port_probe=lambda _host, port, _timeout: port == 9443,
    )
    assert not outcome.live_control_ok
    records = {r.element: r for r in acc_frappe_boundary.build_records(outcome, "loc", "rev")}
    for grp in ("FB-NET-01", "FB-NET-02", "FB-NET-03", "FB-NET-04"):
        assert records[grp].status == STATUS_PARTIAL
    assert records["FB-NET-05"].status == STATUS_FAIL
    assert "no_proxy=True" in records["FB-NET-05"].actual


def test_c12_exact_native_refusal_rejects_extra_text_and_accepts_html_prefix() -> None:
    body_extra = json.dumps(
        {
            "exc_type": "ValidationError",
            "exception": (
                "frappe.exceptions.ValidationError: Time slot is not available for another reason"
            ),
        }
    )
    assert not acc_c12._is_native_capacity_refusal(417, body_extra)

    body_html = json.dumps(
        {
            "exc_type": "ValidationError",
            "exception": "frappe.exceptions.ValidationError: <p>Time slot is not available</p>",
        }
    )
    assert acc_c12._is_native_capacity_refusal(417, body_html)


def test_c01_negative_advance_days_half_day_holiday_and_missing_holidays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from acc_client import AcceptanceClient

    _apply_gate_env(monkeypatch, tmp_path)
    settings = _gate_settings()
    now_fixed = lambda: datetime.datetime(2026, 12, 10, 12, 0, 0)  # noqa: E731

    # Negative advance_booking_days must NOT be treated as unlimited (server rejects date_diff > -1)
    neg_adv_site = _GateFakeTransport(
        occupied_slots={"slot-20261214-1000-sunrise-sound-bath"}, advance_booking_days=-1
    )
    neg_adv_out = acc_c01.run_occupied_slot_check(
        AcceptanceClient(settings.base_url, transport=neg_adv_site),
        settings,
        contact_ref="acc-synthetic-001@example.test",
        local_date="2026-12-14",
        time_hhmm="10:00",
        run_id="c01-neg-adv",
        now_fn=now_fixed,
    )
    assert not neg_adv_out.passed
    assert acc_c01.build_records(neg_adv_out, "loc", "rev")[0].status == STATUS_PARTIAL

    # Half-day holiday is NOT a holiday in ERPNext is_holiday()
    half_hol_site = _GateFakeTransport(
        occupied_slots={"slot-20261214-1000-sunrise-sound-bath"},
        holidays=[{"holiday_date": "2026-12-14", "is_half_day": 1}],
    )
    half_hol_out = acc_c01.run_occupied_slot_check(
        AcceptanceClient(settings.base_url, transport=half_hol_site),
        settings,
        contact_ref="acc-synthetic-001@example.test",
        local_date="2026-12-14",
        time_hhmm="10:00",
        run_id="c01-half-hol",
        now_fn=now_fixed,
    )
    assert half_hol_out.passed
    assert acc_c01.build_records(half_hol_out, "loc", "rev")[0].status == STATUS_PASS

    # Holiday List missing holidays list => INDETERMINATE (STATUS_PARTIAL)
    missing_hol_site = _GateFakeTransport(occupied_slots={"slot-20261214-1000-sunrise-sound-bath"})
    missing_hol_site.holiday_lists["Demo Holidays"] = {"name": "Demo Holidays"}
    missing_hol_out = acc_c01.run_occupied_slot_check(
        AcceptanceClient(settings.base_url, transport=missing_hol_site),
        settings,
        contact_ref="acc-synthetic-001@example.test",
        local_date="2026-12-14",
        time_hhmm="10:00",
        run_id="c01-missing-hol",
        now_fn=now_fixed,
    )
    assert not missing_hol_out.passed
    assert acc_c01.build_records(missing_hol_out, "loc", "rev")[0].status == STATUS_PARTIAL


def test_c02_c07_overlap_precondition_missing_capacity_and_actual_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from acc_client import AcceptanceClient

    _apply_gate_env(monkeypatch, tmp_path)
    settings = _gate_settings()

    # Overlapping Open appointment at 15:15 (within [15:00, 15:30)) => INDETERMINATE
    overlap_site = _GateFakeTransport()
    overlap_site.appointments["APPT-OVERLAP"] = {
        "name": "APPT-OVERLAP",
        "scheduled_time": "2026-12-14 15:15:00",
        "status": "Open",
        "modified": "2026-12-10 10:00:00",
    }
    overlap_out = acc_c02_c07.run_concurrency_race(
        AcceptanceClient(settings.base_url, transport=overlap_site),
        settings,
        contact_ref="acc-synthetic-001@example.test",
        local_date="2026-12-14",
        time_hhmm="15:00",
        concurrency=2,
        run_id="c02-overlap",
    )
    assert not overlap_out.passed
    overlap_recs = {r.element: r for r in acc_c02_c07.build_records(overlap_out, "loc", "rev")}
    assert overlap_recs["C-02"].status == STATUS_PARTIAL
    assert overlap_recs["C-07"].status == STATUS_PARTIAL

    # Missing number_of_agents => capacity unknown => C-02 & C-07 INDETERMINATE
    missing_cap_site = _GateFakeTransport()
    missing_cap_site.booking_settings["number_of_agents"] = None
    cap_out = acc_c02_c07.run_concurrency_race(
        AcceptanceClient(settings.base_url, transport=missing_cap_site),
        settings,
        contact_ref="acc-synthetic-001@example.test",
        local_date="2026-12-14",
        time_hhmm="16:00",
        concurrency=2,
        run_id="c02-missing-cap",
    )
    assert cap_out.capacity_unknown
    cap_recs = {r.element: r for r in acc_c02_c07.build_records(cap_out, "loc", "rev")}
    assert cap_recs["C-02"].status == STATUS_PARTIAL
    assert cap_recs["C-07"].status == STATUS_PARTIAL
    assert "capacity unknown" in cap_recs["C-02"].missing[0]
    assert "16:00" in cap_recs["C-02"].method
    assert "15:00" not in cap_recs["C-02"].method
    assert "16:00" in cap_recs["C-07"].requirement
    assert "15:00" not in cap_recs["C-07"].requirement


def test_c02_c07_loser_leaving_overlapping_open_appointment_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from acc_client import AcceptanceClient

    class _LoserLeaves1515(_GateFakeTransport):
        def _book(self, request: urllib.request.Request, timeout: float) -> tuple[int, str]:
            status, raw = super()._book(request, timeout)
            if status == 409:
                self.appointments["APPT-LOSER"] = {
                    "name": "APPT-LOSER",
                    "scheduled_time": "2026-12-14 15:15:00",
                    "status": "Open",
                }
            return status, raw

    _apply_gate_env(monkeypatch, tmp_path)
    settings = _gate_settings()
    outcome = acc_c02_c07.run_concurrency_race(
        AcceptanceClient(
            settings.base_url,
            transport=_LoserLeaves1515(race_barrier=threading.Barrier(2)),
        ),
        settings,
        contact_ref="acc-synthetic-001@example.test",
        local_date="2026-12-14",
        time_hhmm="15:00",
        concurrency=2,
        run_id="c02-loser-1515",
    )
    assert "open_overlap=0->2" in outcome.counts_summary
    assert not outcome.passed
    records = acc_c02_c07.build_records(outcome, "loc", "rev")
    assert all(r.status == STATUS_FAIL for r in records)


def test_frappe_boundary_split_route_uses_direct_transport_for_every_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from acc_client import AcceptanceClient

    class _DirectExposesProbe(_GateFakeTransport):
        def __call__(self, request: urllib.request.Request, timeout: float) -> tuple[int, str]:
            if request.full_url.endswith(".testonly.journal_probe"):
                return 200, json.dumps({"message": {"status": "ok"}})
            return super().__call__(request, timeout)

    def _proxied_must_not_be_used(
        request: urllib.request.Request, timeout: float
    ) -> tuple[int, str]:
        proxied_urls.append(request.full_url)
        return _GateFakeTransport()(request, timeout)

    proxied_urls: list[str] = []
    _apply_gate_env(monkeypatch, tmp_path)
    settings = _gate_settings()
    parsed = urllib.parse.urlsplit(settings.base_url)
    outcome = acc_frappe_boundary.run_boundary_probes(
        AcceptanceClient(
            settings.base_url,
            transport=_proxied_must_not_be_used,
            no_proxy_transport=_DirectExposesProbe(),
        ),
        settings,
        probe_host=parsed.hostname or "",
        ingress_port=parsed.port or 443,
        mcp_mode="disabled",
        port_probe=lambda _h, port, _t: port == (parsed.port or 443),
    )
    assert proxied_urls == []
    assert outcome.identity_no_proxy
    records = {r.element: r for r in acc_frappe_boundary.build_records(outcome, "loc", "rev")}
    assert records["FB-AUTH-01"].status == STATUS_FAIL


def test_c12_native_refusal_accepts_source_shaped_server_messages_only() -> None:
    def _body(message: str, **extra: str) -> str:
        entry = json.dumps({"message": message, "raise_exception": 1, "indicator": "red"})
        return json.dumps({"_server_messages": json.dumps([entry]), **extra})

    assert acc_c12._is_native_capacity_refusal(417, _body("Time slot is not available"))
    assert not acc_c12._is_native_capacity_refusal(417, _body("Appointment date is a holiday"))
    assert not acc_c12._is_native_capacity_refusal(
        417, _body("Time slot is not available", exc_type="PermissionError")
    )
