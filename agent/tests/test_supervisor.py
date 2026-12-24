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
CALL_KEY = "acc-call-01jf3x8q2v7m4k9n6p5r3t2w1y"
SECOND = 1_000
PUBLISHED_KEYS = {
    "state",
    "floor",
    "hold",
    "agent_phase",
    "notice",
    "escalations",
    "invite_attempt",
    "recovery_reason",
    "end",
    "grace",
    "staff_present",
}
CLOCK_KEYS = {
    "call_elapsed_ms",
    "hold_elapsed_ms",
    "hold_warn_in_ms",
    "hold_limit_in_ms",
    "max_call_in_ms",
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

    def microphone_gone(self, identity: str) -> bool:
        return self.staff_silent_value  # asked instead while the grant still stands

    def ai_silent(self) -> bool:
        return self.ai_silent_value


class FakeSession:
    def __init__(self, log: list[str]) -> None:
        self._log = log

    def silence(self) -> None:
        return None  # an AI session's silence switch (only the close limit calls it)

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
        self.raw: list[bytes] = []
        self.frappe_down_until = 0
        self.effect_attempts: list[str] = []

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
        self.raw.append(payload)
        self.metadata.append(json.loads(payload))

    async def effect(self, name: str) -> None:
        if name.startswith("frappe.") and self.now < self.frappe_down_until:
            self.effect_attempts.append(name)
            raise RuntimeError("frappe unavailable")
        self.effects.append(name)

    async def sleep_ms(self, ms: int) -> None:
        self.now += ms  # the fake clock moves on while a retry waits

    def tool_refused(self, tool: str) -> bool:
        """The adapter turns `ai.tool_refuse:<tool>` into a refusal flag; the fake reads it back
        from the recorded effects."""
        return f"ai.tool_refuse:{tool}" in self.effects


def _assert_published_shape(raw: bytes) -> None:
    """The room-metadata.schema.json rules this suite can check without a JSON-schema library:
    the exact key set, the enums, the clock bounds, the compact form and the 1024-byte cap."""
    assert len(raw) <= 1024
    doc = json.loads(raw)
    assert json.dumps(doc, separators=(",", ":"), sort_keys=True).encode("utf-8") == raw
    assert set(doc) == {"v", "epoch", "call_key", "clock", *PUBLISHED_KEYS}
    assert doc["v"] == 1 and doc["call_key"] == CALL_KEY and 1 <= doc["epoch"] <= 1_000_000
    assert doc["state"] in cc.STATES and doc["floor"] in cc.FLOORS
    assert set(doc["escalations"]) == {"count", "max"}
    assert set(doc["clock"]) == CLOCK_KEYS
    for value in doc["clock"].values():
        assert value is None or (isinstance(value, int) and 0 <= value <= 3_600_000)


async def settle() -> None:
    for _ in range(30):
        await asyncio.sleep(0)


def _supervisor(ports: FakePorts, **settings: int) -> CallSupervisor:
    return CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping(settings),
    )


async def _connected(sup: CallSupervisor, ports: FakePorts) -> None:
    ports.now = 1 * SECOND
    await sup.submit(Event(cc.EVENT_CALL_CONNECTED, 1 * SECOND, sid="g1"))


async def _staff_joins(sup: CallSupervisor) -> None:
    """The admission path: handoff.validate returned STAFF (A01), then STAFF joins the room."""
    await sup.staff_token_request(STAFF)
    await sup.staff_joined(STAFF, "s1")


async def _transferred(sup: CallSupervisor, ports: FakePorts) -> None:
    await _connected(sup, ports)
    ports.now = 10 * SECOND
    await sup.submit(Event(cc.EVENT_AI_ESCALATE, 10 * SECOND, live=True, recipients=2))
    ports.now = 13 * SECOND
    await sup.submit(Event(cc.EVENT_AI_LINE_DONE, 13 * SECOND))
    ports.now = 20 * SECOND
    await _staff_joins(sup)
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
    # The connect row (call.connected) opens the call log; the escalation row (T10) follows.
    assert ports.effects == ["frappe.call_log_start", "frappe.call_live_set", "ai.say:transition"]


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
    await _staff_joins(sup)
    await settle()
    ports.now = 20 * SECOND + 100  # past the 50 ms verification deadline
    await sup.submit(None)
    await settle()
    assert sup.machine.ended and sup.machine.ctx.end_reason == "floor_unverifiable"
    assert ports.removed and ports.removed[0][0] == STAFF
    # The claim (T22) revokes the staff publish right; no grant was ever sent.
    assert ports.floor.permissions
    assert not any(perm.can_publish for _, perm in ports.floor.permissions)  # never granted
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
    ports.now = 11 * SECOND
    await sup.submit(Event(cc.EVENT_AI_LINE_DONE, 11 * SECOND))  # the initial hold begins
    ports.now = 15 * SECOND
    await sup.submit(None)  # the initial hold runs out (T31): admissions close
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
    for raw in ports.raw:
        _assert_published_shape(raw)
        assert GUEST not in raw.decode("utf-8") and STAFF not in raw.decode("utf-8")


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
    await _staff_joins(sup)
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
    assert disconnect_reason("ROOM_DELETED") == cc.REASON_TRANSIENT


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
    unpublished_before = ports.unpublished
    ports.gate.set()  # the first start finishes after its timeout
    await settle()
    assert ports.log.count("session.close") == 1  # the late session, and only it, is closed
    assert "recovery.late_session_closed" in ports.audits
    # The live AI's audio stays published: the late session must not unpublish it.
    assert ports.unpublished == unpublished_before
    assert sup.ai_session is ports.starts[1]
    assert sup.machine.state == cc.STATE_AI_ACTIVE


async def test_stale_late_session_leaves_a_pending_retry_published() -> None:
    class BothGatedPorts(GatedPorts):
        """The retry waits on its own gate, so two recovery starts overlap."""

        def __init__(self) -> None:
            super().__init__()
            self.retry_gate = asyncio.Event()

        async def start_ai_session(self) -> FakeSession:
            session = await super().start_ai_session()
            if len(self.starts) == 2 and session is self.starts[1]:
                await self.retry_gate.wait()
            return session

    ports = BothGatedPorts()
    sup = _supervisor(ports)
    await _recovering(sup, ports)
    ports.now = 30 * SECOND + 10 * SECOND + 1  # T66: recovery_start expires, the retry starts
    await sup.submit(None)
    await settle()
    assert len(ports.starts) == 2 and sup.ai_session is None  # both starts are in flight
    unpublished_before = ports.unpublished
    ports.gate.set()  # the stale start finishes while the retry is still pending
    await settle()
    assert "recovery.late_session_closed" in ports.audits
    # The track on the room may already be the retry's: the stale start must not unpublish it.
    assert ports.unpublished == unpublished_before
    ports.retry_gate.set()
    await settle()
    assert sup.ai_session is ports.starts[1]
    assert sup.machine.state == cc.STATE_AI_ACTIVE


async def _escalated_and_claimed(sup: CallSupervisor, ports: GatedPorts) -> None:
    """The retry has taken over from the hung first start; a second escalation hands the call to
    STAFF, which closes the retry's session."""
    await _recovering(sup, ports)
    ports.now = 30 * SECOND + 10 * SECOND + 1  # T66: recovery_start expires, the retry starts
    await sup.submit(None)
    await settle()
    assert sup.machine.state == cc.STATE_AI_ACTIVE
    assert sup.ai_session is ports.starts[1]
    ports.now = 60 * SECOND
    await sup.submit(Event(cc.EVENT_AI_ESCALATE, 60 * SECOND, live=True, recipients=1))
    ports.now = 63 * SECOND
    await sup.submit(Event(cc.EVENT_AI_LINE_DONE, 63 * SECOND))
    ports.now = 70 * SECOND
    await _staff_joins(sup)
    await settle()
    ports.now = 72 * SECOND
    await sup.submit(Event(cc.EVENT_ADMISSION_COMPLETED, 72 * SECOND))
    await settle()
    assert sup.machine.state == cc.STATE_TRANSFERRED
    assert sup.ai_session is None


async def test_stale_late_session_after_the_newer_one_was_closed_for_staff_is_unpublished() -> None:
    ports = GatedPorts()
    sup = _supervisor(ports)
    await _escalated_and_claimed(sup, ports)
    unpublished_before = ports.unpublished
    ports.gate.set()  # the first start finishes while STAFF holds the call
    await settle()
    assert "recovery.late_session_closed" in ports.audits
    # No newer AI owns the track: whatever the stale start published must come down.
    assert ports.unpublished == unpublished_before + 1
    assert sup.ai_session is None
    assert not sup.machine.ended


async def test_stale_late_session_leaves_a_start_pending_after_return_to_ai_published() -> None:
    class ReturnGatedPorts(GatedPorts):
        """The start made after the return to AI waits on its own gate."""

        def __init__(self) -> None:
            super().__init__()
            self.return_gate = asyncio.Event()

        async def start_ai_session(self) -> FakeSession:
            session = await super().start_ai_session()
            if len(self.starts) == 3 and session is self.starts[2]:
                await self.return_gate.wait()
            return session

    ports = ReturnGatedPorts()
    sup = _supervisor(ports)
    await _escalated_and_claimed(sup, ports)
    ports.now = 80 * SECOND
    await sup.capability(cc.EVENT_CAP_RETURN_TO_AI, epoch=sup.machine.ctx.epoch)
    await settle()
    assert sup.machine.state == "returned_to_ai"
    assert len(ports.starts) == 3 and sup.ai_session is None  # the new start is pending
    unpublished_before = ports.unpublished
    ports.gate.set()  # the first start finishes while the new one is still pending
    await settle()
    assert "recovery.late_session_closed" in ports.audits
    assert ports.unpublished == unpublished_before
    ports.return_gate.set()
    await settle()
    assert sup.ai_session is ports.starts[2]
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
    # At 901 s the recovery retry is due as well; it finds the call ended and starts nothing
    # (review round 4). The late first start is closed when it arrives, once.
    assert ports.log.count("session.close") == len(ports.starts) == 1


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


async def test_the_first_staff_join_with_a_validated_token_claims_the_escalation() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    ports.now = 10 * SECOND
    await sup.submit(Event(cc.EVENT_AI_ESCALATE, 10 * SECOND, live=True, recipients=2))
    ports.now = 13 * SECOND
    await sup.submit(Event(cc.EVENT_AI_LINE_DONE, 13 * SECOND))
    ports.now = 20 * SECOND
    await sup.staff_token_request(STAFF)
    await sup.staff_joined(STAFF, "s1")
    await settle()
    assert sup.machine.state == cc.STATE_STAFF_ADMITTING
    assert sup.machine.ctx.staff.identity == STAFF and sup.machine.ctx.staff.present
    assert ports.removed == []


async def test_a_join_without_a_validated_token_or_by_another_identity_is_removed() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    ports.now = 10 * SECOND
    await sup.submit(Event(cc.EVENT_AI_ESCALATE, 10 * SECOND, live=True, recipients=2))
    await sup.staff_joined(STAFF, "s1")  # no token was validated yet
    assert ports.removed[-1][0] == STAFF
    await sup.staff_token_request(STAFF)
    await sup.staff_joined("intruder", "s2")
    assert ports.removed[-1][0] == "intruder"
    assert sup.machine.ctx.staff.identity is None


async def test_a_transferred_staff_member_who_reconnects_is_readmitted() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    await _transferred(sup, ports)
    ports.now = 30 * SECOND
    await sup.staff_left(STAFF, "s1", "SIGNAL_CLOSE")
    assert cc.TIMER_STAFF_GRACE in sup.machine.ctx.timers
    ports.now = 35 * SECOND
    await sup.staff_joined(STAFF, "s2")
    assert sup.machine.state == cc.STATE_TRANSFERRED and sup.machine.ctx.staff.present
    assert cc.TIMER_STAFF_GRACE not in sup.machine.ctx.timers
    assert ports.removed == []


async def test_a_second_escalation_after_a_return_to_ai_admits_its_staff_member() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    await _transferred(sup, ports)
    ports.now = 40 * SECOND
    await sup.capability(cc.EVENT_CAP_RETURN_TO_AI, epoch=sup.machine.ctx.epoch)
    await settle()
    assert sup.machine.state == cc.STATE_AI_ACTIVE
    assert not sup.admitting()  # the recovery closed admissions for the current escalation
    ports.now = 60 * SECOND
    await sup.submit(Event(cc.EVENT_AI_ESCALATE, 60 * SECOND, live=True, recipients=1))
    assert sup.machine.ctx.escalations == 2 and sup.admitting()
    ports.now = 63 * SECOND
    await sup.submit(Event(cc.EVENT_AI_LINE_DONE, 63 * SECOND))
    ports.now = 70 * SECOND
    removed_before = len(ports.removed)
    await _staff_joins(sup)
    await settle()
    assert sup.machine.state == cc.STATE_STAFF_ADMITTING
    assert sup.machine.ctx.staff.identity == STAFF and sup.machine.ctx.staff.present
    assert ports.removed[removed_before:] == []


async def test_every_metadata_write_matches_the_published_shape() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    await _transferred(sup, ports)
    ports.now = 30 * SECOND
    await sup.staff_left(STAFF, "s1", "CLIENT_INITIATED")
    await settle()
    assert len(ports.raw) >= 3
    for raw in ports.raw:
        _assert_published_shape(raw)


async def test_final_writes_are_retried_through_a_three_minute_frappe_outage() -> None:
    ports = FakePorts()
    sup = _supervisor(ports, finalize_window_ms=600_000)
    await _connected(sup, ports)
    ports.frappe_down_until = 181 * SECOND
    ports.now = 2 * SECOND
    await sup.guest_left("g1", "CLIENT_INITIATED")
    await settle()
    assert sup.machine.ended and sup.machine.ctx.finalized
    assert ports.effects.index("frappe.call_log_end") < ports.effects.index("frappe.end_session")
    assert "frappe.store_transcript" in ports.effects
    assert "finalization.retry" in ports.audits and "finalization.write_lost" not in ports.audits


async def test_final_writes_that_outlast_the_finalize_window_are_logged_by_name_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    ports = FakePorts()
    sup = _supervisor(ports, finalize_window_ms=600_000)
    await _connected(sup, ports)
    ports.frappe_down_until = 661 * SECOND  # down for 11 minutes
    ports.now = 2 * SECOND
    await sup.guest_left("g1", "CLIENT_INITIATED")
    await settle()
    assert sup.machine.ctx.finalized  # the end still reports done once the window closes
    assert ports.audits.count("finalization.write_lost") == 5
    assert "frappe.end_session" in ports.effect_attempts
    assert "frappe.end_session" not in ports.effects
    assert ports.now <= 2 * SECOND + 600_000 + SECOND
    assert "frappe unavailable" not in caplog.text


# --- S1-4b: the worker's hooks (transition observer, metadata flush, close, admission) ----------


async def test_the_transition_observer_runs_before_the_effects_of_each_transition() -> None:
    ports = FakePorts()
    order: list[str] = []
    sup = CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        on_transition=lambda event, result: order.append("observer"),
    )
    original = ports.effect

    async def recording(name: str) -> None:
        order.append(f"effect:{name}")
        await original(name)

    ports.effect = recording  # type: ignore[method-assign]
    await _connected(sup, ports)
    ports.now = 10 * SECOND
    await sup.submit(Event(cc.EVENT_AI_ESCALATE, 10 * SECOND, live=True, recipients=2))
    assert order[0] == "observer"
    assert order.index("observer") < order.index("effect:frappe.call_live_set")


async def test_an_observer_that_raises_is_audited_and_the_call_carries_on() -> None:
    ports = FakePorts()

    def broken(event: Event, result: Any) -> None:
        raise ValueError("observer bug")

    sup = CallSupervisor(ports, call_key=CALL_KEY, guest_identity=GUEST, on_transition=broken)
    await _connected(sup, ports)
    assert sup.machine.state == cc.STATE_AI_ACTIVE
    assert "lifecycle.failed" in ports.audits


async def test_flush_metadata_is_true_when_nothing_is_pending() -> None:
    sup = _supervisor(FakePorts())
    assert await sup.flush_metadata(100) is True


async def test_aclose_is_idempotent_and_releases_done() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    await sup.aclose()
    await sup.aclose()
    assert sup.done.is_set()


async def test_admit_staff_is_true_only_for_the_admission_of_an_escalation() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    assert await sup.admit_staff(STAFF) is False  # nothing escalated: no A01
    ports2 = FakePorts()
    sup2 = _supervisor(ports2)
    await _connected(sup2, ports2)
    ports2.now = 10 * SECOND
    await sup2.escalate(live=True, recipients=2)
    assert await sup2.admit_staff(STAFF) is True


class _StuckMetadataPorts(FakePorts):
    async def write_metadata(self, payload: bytes) -> None:
        await asyncio.Event().wait()  # the room never confirms the write


async def test_flush_metadata_returns_false_on_timeout_and_audits_it() -> None:
    ports = _StuckMetadataPorts()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    assert await sup.flush_metadata(10) is False
    assert "metadata.flush_timeout" in ports.audits
    await sup.aclose()


async def test_an_ended_call_queues_its_metadata_before_its_first_effect() -> None:
    ports = FakePorts()
    queued_at_first_effect: list[bool] = []
    sup = _supervisor(ports)
    original = ports.effect

    async def recording(name: str) -> None:
        if not queued_at_first_effect:
            # The final metadata (this call's epoch, state ended) is already latest before any
            # effect of the ended row runs.
            latest = sup._meta_latest
            queued_at_first_effect.append(
                latest is not None
                and latest[0] == sup.machine.ctx.epoch
                and json.loads(latest[1])[cc.META_STATE] == "ended"
            )
        await original(name)

    ports.effect = recording  # type: ignore[method-assign]
    await _connected(sup, ports)
    await settle()
    queued_at_first_effect.clear()
    ports.now = 901 * SECOND
    await sup.submit(None)
    await settle()
    assert sup.machine.ctx.end_reason == "max_duration"
    assert queued_at_first_effect == [True]


async def test_aclose_closes_the_live_session_once() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    sup.attach_ai_session(FakeSession(ports.log))
    await sup.aclose()
    await sup.aclose()
    assert ports.log.count("session.close") == 1


class TwoGatedPorts(FakePorts):
    """Each recovery start waits on its own gate (S1-4c F2, P-327): the first one finishes after
    its timeout, and the retry that the timeout starts waits on the second."""

    def __init__(self) -> None:
        super().__init__()
        self.gates = [asyncio.Event(), asyncio.Event()]
        self.starts: list[FakeSession] = []

    async def start_ai_session(self) -> FakeSession:
        self.log.append("start")
        session = FakeSession(self.log)
        self.starts.append(session)
        if len(self.starts) <= len(self.gates):
            await self.gates[len(self.starts) - 1].wait()
        return session


async def test_a_start_returning_just_after_its_timeout_never_leaves_the_call_without_an_ai() -> (
    None
):
    """P-327, round 1 (B1): the start returns at 10 s + 1 ms and no timer callback has run. The
    timeout runs inside the one submit that carries recovery.ready: it closes the session just
    adopted, and the ready is then not dispatched (the claim is read again after the timers)."""
    ports = TwoGatedPorts()
    sup = _supervisor(ports)
    await _transferred(sup, ports)
    ports.now = 30 * SECOND
    await sup.staff_left(STAFF, "s1", "CLIENT_INITIATED")
    await settle()  # the first start waits on its gate
    ports.now = 30 * SECOND + 10 * SECOND + 1
    ports.gates[0].set()
    await settle()
    assert sup.machine.state == "ai_recovery"
    assert "ai.recovered" not in ports.audits
    assert sup.ai_session is None
    ports.gates[1].set()  # the retry the timeout started finishes
    await settle()
    assert sup.machine.state == cc.STATE_AI_ACTIVE
    assert sup.ai_session is ports.starts[1]
    assert ports.log.count("session.close") == 1


async def test_a_ready_due_while_the_call_is_stopping_never_moves_the_call_on() -> None:
    """P-327, round 1 (B2 claim): the session of a start is still adopted when the call starts to
    stop. The claim also needs this to be the newest live recovery, so no ready is dispatched."""
    ports = TwoGatedPorts()
    stopping = {"on": False}
    sup = CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping({}),
        stopping=lambda: stopping["on"],
    )
    await _transferred(sup, ports)
    ports.now = 30 * SECOND
    await sup.staff_left(STAFF, "s1", "CLIENT_INITIATED")
    await settle()
    async with sup._lock:  # the ready of the start waits behind this
        ports.gates[0].set()
        await settle()
        stopping["on"] = True
    await settle()
    assert sup.machine.state == "ai_recovery"
    assert "ai.recovered" not in ports.audits
