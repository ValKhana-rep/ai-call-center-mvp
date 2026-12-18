"""The call supervisor against fake ports and a fake clock (no LiveKit, no network).

Each test drives :class:`receptionist.supervisor.CallSupervisor` with absolute times set on the
fake clock. ``settle`` lets the supervisor's spawned tasks (floor checks, recovery starts,
metadata writes) run to completion; they only await fakes, so a few loop turns are enough.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest

from receptionist import call_contract as cc
from receptionist.call_state import CallStateSettings, Event, Refused
from receptionist.floor import FloorController, Permission
from receptionist.supervisor import CallSupervisor, disconnect_reason

GUEST = "guest-1"
STAFF = "staff-1"
SECOND = 1_000
PUBLISHED_KEYS = {
    "state", "floor", "hold", "agent_phase", "notice", "escalations",
    "invite_attempt", "recovery_reason", "end", "grace", "staff_present",
}


class FakeFloor:
    def __init__(self) -> None:
        self.permissions: list[tuple[str, Permission]] = []
        self.muted: list[str] = []
        self.staff_silent_value = True
        self.ai_silent_value = True

    async def set_permission(self, identity: str, permission: Permission) -> None:
        self.permissions.append((identity, permission))

    async def mute(self, identity: str) -> None:
        self.muted.append(identity)

    def staff_silent(self, identity: str) -> bool:
        return self.staff_silent_value

    def ai_silent(self) -> bool:
        return self.ai_silent_value


class FakeSession:
    def __init__(self, log: list[str]) -> None:
        self._log = log

    async def aclose(self) -> None:
        self._log.append("session.close")


class FakePorts:
    def __init__(self) -> None:
        self.now = 0
        self.floor = FakeFloor()
        self.log: list[str] = []
        self.audits: list[str] = []
        self.metadata: list[dict[str, Any]] = []
        self.removed: list[tuple[str, int]] = []
        self.effects: list[str] = []
        self.start_errors: list[BaseException] = []
        self.rooms_deleted = 0
        self.unpublished = 0

    def now_ms(self) -> int:
        return self.now

    def audit(self, name: str) -> None:
        self.audits.append(name)

    async def start_ai_session(self) -> FakeSession:
        self.log.append("start")
        if self.start_errors:
            raise self.start_errors.pop(0)
        return FakeSession(self.log)

    async def unpublish_ai_audio(self) -> None:
        self.unpublished += 1

    async def revoke_pending_grants(self) -> None:
        self.log.append("revoke")

    async def remove_participant(self, identity: str, revoke_token_ts_ms: int) -> None:
        self.removed.append((identity, revoke_token_ts_ms))

    async def delete_room(self) -> None:
        self.rooms_deleted += 1

    async def write_metadata(self, payload: bytes) -> None:
        self.metadata.append(json.loads(payload))

    async def effect(self, name: str) -> None:
        self.effects.append(name)


async def settle() -> None:
    for _ in range(30):
        await asyncio.sleep(0)


def _supervisor(ports: FakePorts, **settings: int) -> CallSupervisor:
    return CallSupervisor(
        ports,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping(settings),
    )


async def _connected(sup: CallSupervisor, ports: FakePorts) -> None:
    ports.now = 1 * SECOND
    await sup.submit(Event(cc.EVENT_CALL_CONNECTED, 1 * SECOND, sid="g1"))


async def _transferred(sup: CallSupervisor, ports: FakePorts) -> None:
    await _connected(sup, ports)
    ports.now = 10 * SECOND
    await sup.submit(Event(cc.EVENT_AI_ESCALATE, 10 * SECOND, live=True, recipients=2))
    ports.now = 13 * SECOND
    await sup.submit(Event(cc.EVENT_AI_LINE_DONE, 13 * SECOND))
    ports.now = 20 * SECOND
    await sup.submit(Event(cc.EVENT_STAFF_CLAIMED, 20 * SECOND, sid="s1", identity=STAFF))
    await settle()
    ports.now = 22 * SECOND
    await sup.submit(Event(cc.EVENT_ADMISSION_COMPLETED, 22 * SECOND))
    assert sup.machine.state == cc.STATE_TRANSFERRED


async def test_the_transition_effects_run_in_their_listed_order() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    ports.now = 10 * SECOND
    await sup.submit(Event(cc.EVENT_AI_ESCALATE, 10 * SECOND, live=True, recipients=2))
    assert ports.effects == ["frappe.call_live_set", "ai.say:transition"]


async def test_a_full_permission_object_is_sent_on_revoke_and_restore() -> None:
    floor = FakeFloor()
    controller = FloorController(
        floor, identity_for=lambda role: {"guest": GUEST, "staff": STAFF}.get(role)
    )
    await controller.revoke("staff")
    await controller.restore("staff")
    revoked, restored = (perm.as_dict() for _, perm in floor.permissions)
    assert revoked == {
        "can_subscribe": True,
        "can_publish": False,
        "can_publish_sources": [],
        "can_update_metadata": False,
        "can_publish_data": False,
    }
    assert restored["can_publish"] is True and restored["can_publish_sources"] == ["microphone"]
    assert restored["can_subscribe"] is True and restored["can_update_metadata"] is False
    assert floor.muted == [STAFF]


async def test_a_floor_verification_that_times_out_removes_the_staff_and_ends_the_call() -> None:
    ports = FakePorts()
    ports.floor.ai_silent_value = False  # the AI never goes quiet
    sup = _supervisor(ports, floor_verify_ms=50)
    await _connected(sup, ports)
    ports.now = 10 * SECOND
    await sup.submit(Event(cc.EVENT_AI_ESCALATE, 10 * SECOND, live=True, recipients=2))
    ports.now = 13 * SECOND
    await sup.submit(Event(cc.EVENT_AI_LINE_DONE, 13 * SECOND))
    ports.now = 20 * SECOND
    await sup.submit(Event(cc.EVENT_STAFF_CLAIMED, 20 * SECOND, sid="s1", identity=STAFF))
    await settle()
    ports.now = 20 * SECOND + 100  # past the 50 ms verification deadline
    await sup.submit(None)
    await settle()
    assert sup.machine.ended and sup.machine.ctx.end_reason == "floor_unverifiable"
    assert ports.removed and ports.removed[0][0] == STAFF
    assert ports.floor.permissions == []  # never granted
    assert ports.rooms_deleted == 0 and sup.done.is_set() is False  # the end flush runs later
    ports.now += 3 * SECOND
    await sup.submit(None)
    await settle()
    assert ports.rooms_deleted == 1 and sup.done.is_set()


async def test_a_late_or_unknown_join_is_refused_and_removed() -> None:
    ports = FakePorts()
    sup = _supervisor(ports, initial_hold_max_ms=5_000)
    await _connected(sup, ports)
    await sup.guest_joined("intruder", "p9")
    assert ports.removed and ports.removed[-1][0] == "intruder"
    ports.now = 10 * SECOND
    await sup.submit(Event(cc.EVENT_AI_ESCALATE, 10 * SECOND, live=True, recipients=2))
    ports.now = 15 * SECOND
    await sup.submit(None)  # the initial hold runs out: admissions close
    assert not sup.admitting()
    await sup.staff_joined(STAFF, "s1")
    assert ports.removed[-1][0] == STAFF


async def test_a_stale_sid_disconnect_is_ignored() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    await sup.guest_left("g0", "CLIENT_INITIATED")
    assert sup.machine.state == cc.STATE_AI_ACTIVE
    assert "late_event.ignored" in ports.audits


async def test_recovery_revokes_pending_grants_before_the_session_starts() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    await _transferred(sup, ports)
    ports.now = 30 * SECOND
    await sup.staff_left(STAFF, "s1", "CLIENT_INITIATED")
    await settle()
    assert sup.machine.state == cc.STATE_AI_ACTIVE
    assert ports.log.index("revoke") < ports.log.index("start")
    assert ports.unpublished >= 1  # the AI's audio publication was unpublished on the way out


async def test_a_recovery_that_cannot_start_retries_then_ends_without_leaking_detail(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    ports = FakePorts()
    ports.start_errors = [RuntimeError("MARKER-provider-text"), RuntimeError("MARKER-again")]
    sup = _supervisor(ports)
    await _transferred(sup, ports)
    ports.now = 30 * SECOND
    await sup.staff_left(STAFF, "s1", "CLIENT_INITIATED")
    await settle()
    assert sup.machine.ended and sup.machine.ctx.end_reason == "recovery_failed"
    assert ports.log.count("start") == 2
    text = caplog.text + json.dumps(ports.metadata) + " ".join(ports.audits)
    assert "MARKER" not in text


async def test_room_metadata_is_monotonic_and_names_no_identity() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    ports.now = 10 * SECOND
    await sup.submit(Event(cc.EVENT_AI_ESCALATE, 10 * SECOND, live=True, recipients=2))
    await settle()
    epochs = [doc["epoch"] for doc in ports.metadata]
    assert epochs == sorted(epochs) and len(set(epochs)) == len(epochs)
    assert epochs and epochs[-1] == sup.machine.ctx.epoch
    for doc in ports.metadata:
        assert doc["v"] == cc.METADATA_VERSION
        assert set(doc) <= {"v", "epoch", *PUBLISHED_KEYS}
        assert GUEST not in json.dumps(doc)


async def test_the_fifteen_minute_maximum_ends_and_the_room_goes_after_finalization() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    ports.now = 901 * SECOND
    await sup.submit(None)
    await settle()
    assert sup.machine.ctx.end_reason == "max_duration"
    # The finalization task ran the end session and reported done (the normal case).
    assert "frappe.end_session" in ports.effects and sup.machine.ctx.finalized
    assert ports.rooms_deleted == 0  # the room waits for the end flush
    ports.now = 903 * SECOND
    await sup.submit(None)
    await settle()
    assert ports.rooms_deleted == 1 and sup.done.is_set()


async def test_a_floor_result_for_an_older_silence_check_changes_nothing() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    ports.now = 10 * SECOND
    await sup.submit(Event(cc.EVENT_AI_ESCALATE, 10 * SECOND, live=True, recipients=2))
    ports.now = 13 * SECOND
    await sup.submit(Event(cc.EVENT_AI_LINE_DONE, 13 * SECOND))
    ports.now = 20 * SECOND
    await sup.submit(Event(cc.EVENT_STAFF_CLAIMED, 20 * SECOND, sid="s1", identity=STAFF))
    before = (sup.machine.state, sup.machine.ctx.floor, sup.machine.ctx.epoch)
    old_check = sup.machine.ctx.verify_seq - 1
    stale = await sup.submit(
        Event(cc.EVENT_FLOOR_VERIFIED, 20 * SECOND, party="ai", check=old_check)
    )
    assert not isinstance(stale, Refused) and stale is not None and stale.row_id == "G10"
    assert (sup.machine.state, sup.machine.ctx.floor, sup.machine.ctx.epoch) == before


async def test_the_session_keepalive_runs_until_the_job_shuts_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cc, "SESSION_KEEPALIVE_MS", 1)
    ports = FakePorts()
    sup = _supervisor(ports)
    sup.start_keepalive()
    for _ in range(200):
        await asyncio.sleep(0.001)
        if "frappe.session_keepalive" in ports.effects:
            break
    assert "frappe.session_keepalive" in ports.effects
    await sup._run_effect("job.shutdown")  # the job's shutdown stops the keep-alive
    assert sup.done.is_set()


async def test_a_capability_refused_with_a_stale_epoch_changes_nothing() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    await _transferred(sup, ports)
    before = (sup.machine.state, sup.machine.ctx.epoch)
    result = await sup.capability(cc.EVENT_CAP_HOLD, epoch=sup.machine.ctx.epoch - 1)
    assert not isinstance(result, Refused) and result is not None
    assert result.row_id == "G01"
    assert (sup.machine.state, sup.machine.ctx.epoch) == before


def test_disconnect_reasons_map_to_the_contract_vocabulary() -> None:
    assert disconnect_reason("CLIENT_INITIATED") == cc.REASON_CLIENT_INITIATED
    assert disconnect_reason("DUPLICATE_IDENTITY") == cc.REASON_DUPLICATE_IDENTITY
    assert disconnect_reason("SIGNAL_CLOSE") == cc.REASON_TRANSIENT
    assert disconnect_reason("ROOM_DELETED") == cc.REASON_REMOVED


class GatedPorts(FakePorts):
    """The first recovery start waits on ``gate`` (a start that finishes after its timeout). It
    fails when ``fail_first`` is set. Later starts succeed at once."""

    def __init__(self, *, fail_first: bool = False) -> None:
        super().__init__()
        self.gate = asyncio.Event()
        self.fail_first = fail_first
        self.starts: list[FakeSession] = []

    async def start_ai_session(self) -> FakeSession:
        self.log.append("start")
        session = FakeSession(self.log)
        self.starts.append(session)
        if len(self.starts) == 1:
            await self.gate.wait()
            if self.fail_first:
                raise RuntimeError("MARKER-late-start")
        return session


async def _recovering(sup: CallSupervisor, ports: GatedPorts) -> None:
    await _transferred(sup, ports)
    ports.now = 30 * SECOND
    await sup.staff_left(STAFF, "s1", "CLIENT_INITIATED")
    await settle()  # the first start is now waiting on the gate


async def test_late_recovery_session_closed_after_retry() -> None:
    ports = GatedPorts()
    sup = _supervisor(ports)
    await _recovering(sup, ports)
    ports.now = 30 * SECOND + 10 * SECOND + 1  # T66: recovery_start expires, the retry starts
    await sup.submit(None)
    await settle()
    assert sup.machine.state == cc.STATE_AI_ACTIVE
    assert sup.ai_session is ports.starts[1]
    ports.gate.set()  # the first start finishes after its timeout
    await settle()
    assert ports.log.count("session.close") == 1  # the late session, and only it, is closed
    assert "recovery.late_session_closed" in ports.audits
    assert sup.ai_session is ports.starts[1]
    assert sup.machine.state == cc.STATE_AI_ACTIVE


async def test_recovery_session_after_end_closed() -> None:
    ports = GatedPorts()
    sup = _supervisor(ports)
    await _recovering(sup, ports)
    ports.now = 901 * SECOND  # the call's maximum ends it while the start is still pending
    await sup.submit(None)
    await settle()
    assert sup.machine.ended
    ports.gate.set()
    await settle()
    assert "recovery.late_session_closed" in ports.audits
    assert sup.ai_session is None  # never adopted, never spoken
    assert ports.log.count("session.close") == 1


async def test_stale_failure_not_submitted() -> None:
    ports = GatedPorts(fail_first=True)
    sup = _supervisor(ports)
    await _recovering(sup, ports)
    ports.now = 30 * SECOND + 10 * SECOND + 1
    await sup.submit(None)  # the retry starts and succeeds
    await settle()
    ports.gate.set()  # the first start now fails, after the retry has replaced it
    await settle()
    assert "recovery.start_failed" in ports.audits
    assert not sup.machine.ended
    assert sup.machine.state == cc.STATE_AI_ACTIVE
    assert sup.ai_session is ports.starts[1]
