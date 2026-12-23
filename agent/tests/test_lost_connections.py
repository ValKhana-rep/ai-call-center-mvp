"""A lost connection is never ignored (A3) and who hung up is recorded (A6).

The real disconnect mapping, route functions, state machine, supervisor, effect handlers, session
runtime and call log run here, with the SDK's own ``DisconnectReason`` enum. The room ports and
Frappe are fakes. Row ids are those of docs/receptionist/contracts/call-state.md.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest
from livekit.protocol.models import DisconnectReason

from receptionist import call_contract as cc
from receptionist.call_log import CallLogWriter
from receptionist.call_state import CallStateMachine, Event, Refused, Transition
from receptionist.call_wiring import (
    CallShutdown,
    CurrentSession,
    EscalationMap,
    build_effects,
    route_joined,
    route_left,
)
from receptionist.config import ApiCredential
from receptionist.floor import Permission, permission_for
from receptionist.keepalive import SilenceKeepalive
from receptionist.room_adapter import LiveKitFloorPorts
from receptionist.supervisor import CallSupervisor, disconnect_reason
from tests import test_call_state_vectors as vectors
from tests.contract_fake import FakeSite
from tests.session_support import END, END_LOG, open_call
from tests.test_supervisor import (
    CALL_KEY,
    GUEST,
    STAFF,
    FakePorts,
    _connected,
    _staff_joins,
    _supervisor,
    settle,
)


class _Ports(FakePorts):
    def __init__(self) -> None:
        super().__init__()
        self.floor.forget = lambda identity: None  # type: ignore[attr-defined]


SECOND = 1_000
FUTURE_REASON = "SOMETHING_A_LATER_SDK_ADDS"
REASONS: tuple[str, ...] = tuple(DisconnectReason.keys())


def _participant(identity: str, sid: str, reason: str | None = None) -> Any:
    value = None if reason is None else DisconnectReason.Value(reason)
    return SimpleNamespace(identity=identity, sid=sid, disconnect_reason=value)


async def _leaves(sup: CallSupervisor, ports: Any, identity: str, sid: str, reason: str) -> None:
    """The real route for a reason the SDK has; an invented name goes straight to the supervisor
    (the SDK cannot carry a value it does not know)."""
    if reason in REASONS:
        await route_left(sup, ports, GUEST, _participant(identity, sid, reason))
    elif identity == GUEST:
        await sup.guest_left(sid, reason)
    else:
        await sup.staff_left(identity, sid, reason)
    await settle()


async def _joins(sup: CallSupervisor, ports: Any, identity: str, sid: str) -> None:
    await route_joined(sup, ports, GUEST, _participant(identity, sid))
    await settle()


async def _at(sup: CallSupervisor, ports: FakePorts, second: int, name: str, **kw: Any) -> None:
    ports.now = second * SECOND
    await sup.submit(Event(name, second * SECOND, **kw))
    await settle()


async def _in_state(state: str, floor: Any = None) -> tuple[CallSupervisor, FakePorts]:
    ports = _Ports()
    if floor is not None:
        ports.floor = floor
    sup = _supervisor(ports)
    if state == "connecting":
        return sup, ports
    await _connected(sup, ports)
    if state != "ai_active":
        await _at(sup, ports, 10, cc.EVENT_AI_ESCALATE, live=True, recipients=2)
    if state not in ("ai_active", "escalation_requested"):
        await _at(sup, ports, 13, cc.EVENT_AI_LINE_DONE)
    if state not in ("ai_active", "escalation_requested", "initial_hold"):
        ports.now = 20 * SECOND
        await _staff_joins(sup)
        await settle()
    if state in ("transferred", "staff_hold", "ai_recovery", "returned_to_ai"):
        await _at(sup, ports, 22, cc.EVENT_ADMISSION_COMPLETED)
    if state in ("staff_hold", "ai_recovery", "returned_to_ai"):
        ports.now = 30 * SECOND
    if state in ("ai_recovery", "returned_to_ai"):
        ports.floor.staff_silent_value = False  # the recovery waits for its silence check
    if state == "staff_hold":
        await sup.capability("cap.hold", sup.machine.ctx.epoch)
    elif state == "ai_recovery":
        await sup.staff_left(STAFF, "s1", "CLIENT_INITIATED")
    elif state == "returned_to_ai":
        await sup.capability("cap.return_to_ai", sup.machine.ctx.epoch)
    await settle()
    assert sup.machine.state == state
    return sup, ports


LIVE_STATES = tuple(s for s in cc.STATES if s != cc.TERMINAL_STATE)


def test_only_a_named_hang_up_is_not_a_lost_connection() -> None:
    assert disconnect_reason("CLIENT_INITIATED") == cc.REASON_CLIENT_INITIATED
    for name in (*REASONS, FUTURE_REASON):
        if name != "CLIENT_INITIATED":
            assert disconnect_reason(name) in cc.TRANSIENT_REASONS, name


@pytest.mark.parametrize("state", LIVE_STATES)
async def test_every_disconnect_reason_of_the_guest_ends_or_starts_the_grace(state: str) -> None:
    for name in (*REASONS, FUTURE_REASON):
        sup, ports = await _in_state(state)
        await _leaves(sup, ports, GUEST, "g1", name)
        ctx = sup.machine.ctx
        if name == "CLIENT_INITIATED":
            assert (ctx.state, ctx.end_reason) == (cc.TERMINAL_STATE, "guest_hangup"), name
        else:
            assert ctx.state == state and cc.TIMER_GUEST_GRACE in ctx.timers, name
        await sup.aclose()


@pytest.mark.parametrize("state", LIVE_STATES)
async def test_every_disconnect_reason_of_staff_is_handled_or_named(state: str) -> None:
    for name in (*REASONS, FUTURE_REASON):
        sup, ports = await _in_state(state)
        ports.floor.staff_silent_value = False  # a recovery would wait for its silence check
        before = (sup.machine.state, dict(sup.machine.ctx.timers))
        await _leaves(sup, ports, STAFF, "s1", name)
        ctx = sup.machine.ctx
        if state in ("transferred", "staff_hold"):
            if name == "CLIENT_INITIATED":  # T54, T75: back to the AI
                assert ctx.state == "ai_recovery", name
            else:  # T55, T76
                assert ctx.state == state and cc.TIMER_STAFF_GRACE in ctx.timers, name
        elif state == "staff_admitting":  # T45: the admission is released, back to the hold
            assert ctx.state == "initial_hold" and not ctx.staff.present, name
        else:  # no staff member is in the call: never there, or left it (after T52 as well)
            assert (ctx.state, ctx.timers) == before, name
        await sup.aclose()


@pytest.mark.parametrize(
    ("role", "state"),
    [
        ("guest", "ai_active"),
        ("guest", "transferred"),
        ("guest", "staff_hold"),
        ("staff", "transferred"),
        ("staff", "staff_hold"),
    ],
)
@pytest.mark.parametrize("new_first", [True, False])
async def test_a_duplicate_identity_in_both_event_orders(
    state: str, role: str, new_first: bool
) -> None:
    """``staff_admitting`` is not here: with the new connection first there, the join is ignored
    (Z01) and the old one's disconnect releases the admission (T45). The pinned SDK cannot deliver
    that order: ``rtc.Room`` raises for a participant that is still present."""
    sup, ports = await _in_state(state)
    identity, old, new = (GUEST, "g1", "g2") if role == "guest" else (STAFF, "s1", "s2")
    timer = cc.TIMER_GUEST_GRACE if role == "guest" else cc.TIMER_STAFF_GRACE
    ctx = sup.machine.ctx
    party = ctx.guest if role == "guest" else ctx.staff
    if new_first:
        await _joins(sup, ports, identity, new)
        assert party.sid == new  # C12, T56, T77 take the newer connection
        await _leaves(sup, ports, identity, old, "DUPLICATE_IDENTITY")  # G02, G03
        assert timer not in ctx.timers
    else:
        await _leaves(sup, ports, identity, old, "DUPLICATE_IDENTITY")
        assert timer in ctx.timers
        await _joins(sup, ports, identity, new)
        assert timer not in ctx.timers
    assert (ctx.state, party.present, party.sid) == (state, True, new)
    await sup.aclose()


@pytest.mark.parametrize("role", ["guest", "staff"])
async def test_a_second_connection_that_never_comes_ends_the_grace(role: str) -> None:
    sup, ports = await _in_state("transferred")
    identity, sid = (GUEST, "g1") if role == "guest" else (STAFF, "s1")
    await _leaves(sup, ports, identity, sid, "DUPLICATE_IDENTITY")
    ports.now += 25 * SECOND
    await sup.submit(None)
    expected = cc.TERMINAL_STATE if role == "guest" else "ai_recovery"
    assert sup.machine.state == expected
    await sup.aclose()


# --- a new connection starts from its token's permission -----------------------------------------


class _Floor(LiveKitFloorPorts):
    """The real floor ports, permission cache included, over a recording API. Silence is not under
    test."""

    def __init__(self) -> None:
        self.sent: list[Any] = []

        async def update_participant(request: Any) -> None:
            self.sent.append(request)

        api_client: Any = SimpleNamespace(
            room=SimpleNamespace(update_participant=update_participant)
        )
        room: Any = SimpleNamespace(remote_participants={})
        super().__init__(api_client, CALL_KEY, room)

    def staff_silent(self, identity: str) -> bool:
        return True

    def ai_silent(self) -> bool:
        return True


@pytest.mark.parametrize(("state", "publish"), [("transferred", True), ("staff_hold", False)])
@pytest.mark.parametrize("new_first", [True, False])
async def test_a_new_staff_connection_is_sent_the_permission_again(
    state: str, publish: bool, new_first: bool
) -> None:
    floor = _Floor()
    sup, ports = await _in_state(state, floor)
    assert floor.sent[-1].identity == STAFF  # the old connection was sent the same permission
    assert floor.sent[-1].permission.can_publish is publish
    before = len(floor.sent)
    if new_first:
        await _joins(sup, ports, STAFF, "s2")
        await _leaves(sup, ports, STAFF, "s1", "DUPLICATE_IDENTITY")
    else:
        await _leaves(sup, ports, STAFF, "s1", "DUPLICATE_IDENTITY")
        await _joins(sup, ports, STAFF, "s2")
    again = floor.sent[before:]
    assert [(r.identity, r.permission.can_publish) for r in again] == [(STAFF, publish)]
    assert bool(again[0].permission.can_publish_sources) is publish  # the microphone, or nothing
    assert sup.machine.state == state
    await sup.aclose()


@pytest.mark.parametrize("state", ["transferred", "staff_hold"])
async def test_a_resume_after_a_replaced_connection_has_left_still_grants(state: str) -> None:
    """P-358, the order "new first": the old connection's leave notice is not about the new one."""
    floor = _Floor()
    sup, ports = await _in_state(state, floor)
    await _joins(sup, ports, STAFF, "s2")
    await _leaves(sup, ports, STAFF, "s1", "DUPLICATE_IDENTITY")
    if state == "transferred":
        await sup.capability("cap.hold", sup.machine.ctx.epoch)
        await settle()
    before = len(floor.sent)
    await sup.capability("cap.resume", sup.machine.ctx.epoch)
    await settle()
    assert [r.permission.can_publish for r in floor.sent[before:]] == [True]
    assert sup.machine.state == "transferred"
    await sup.aclose()


async def test_a_guests_new_connection_drops_the_cached_permission() -> None:
    floor = _Floor()
    sup, ports = await _in_state("connecting", floor)
    await _joins(sup, ports, GUEST, "g1")
    assert sup.machine.state == "ai_active" and floor.sent == []  # a first join sends nothing
    permission: Permission = permission_for(cc.ROLE_GUEST, publishing=True)
    await floor.set_permission(GUEST, permission)
    await _joins(sup, ports, GUEST, "g2")
    await floor.set_permission(GUEST, permission)
    assert [r.identity for r in floor.sent] == [GUEST, GUEST]
    await sup.aclose()


# --- the worker's own removals ------------------------------------------------------------------


def _removes(effects: tuple[str, ...] | list[str]) -> bool:
    return any(effect.startswith("lk.remove_participant") for effect in effects)


def test_the_late_notice_of_our_own_removal_changes_nothing_in_any_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every vector is replayed. After each step, for every connection removed so far, the SDK's
    PARTICIPANT_REMOVED notice is fed to a copy of the machine."""
    checked: set[str] = set()
    reason = disconnect_reason("PARTICIPANT_REMOVED")

    class Probing(CallStateMachine):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.removed: dict[tuple[str, str | None], str] = {}

        def step(self, ev: Event) -> Transition | Refused:
            if ev.name in (cc.EVENT_STAFF_CLAIMED, cc.EVENT_STAFF_RECONNECTED):
                self.removed.pop((cc.ROLE_STAFF, ev.sid), None)  # that connection is new
            result = super().step(ev)
            if isinstance(result, Refused):
                return result
            for effect in result.effects:
                if not effect.startswith("lk.remove_participant"):
                    continue
                role = effect.partition(":")[2]
                if role == cc.ROLE_GUEST:
                    sid = self.ctx.guest.sid
                elif ev.name == cc.EVENT_STAFF_CLAIMED:
                    sid = ev.sid  # row G08 removes the connection that claimed
                else:
                    sid = self.ctx.staff.sid
                self.removed[role, sid] = result.row_id
            for (role, sid), row in self.removed.items():
                copy_ = copy.deepcopy(self)
                name = (
                    cc.EVENT_STAFF_DISCONNECTED
                    if role == cc.ROLE_STAFF
                    else cc.EVENT_GUEST_DISCONNECTED
                )
                late = CallStateMachine.step(
                    copy_, Event(name, copy_.ctx.now, sid=sid, reason=reason)
                )
                assert isinstance(late, Transition), (row, result.row_id)
                assert late.effects == () and not late.epoch_changed, (row, late.row_id)
                assert (copy_.ctx.state, copy_.ctx.timers) == (self.ctx.state, self.ctx.timers), (
                    row,
                    late.row_id,
                )
                checked.add(row)
            return result

        def __deepcopy__(self, memo: dict[int, Any]) -> Probing:
            clone = Probing.__new__(Probing)
            clone.__dict__.update(
                {k: copy.deepcopy(v, memo) for k, v in self.__dict__.items() if k == "_ctx"}
            )
            for key in ("_settings", "_table", "_rows"):
                clone.__dict__[key] = self.__dict__[key]
            clone.removed = {}
            return clone

    monkeypatch.setattr(vectors, "CallStateMachine", Probing)
    table = vectors._table()
    failures: list[str] = []
    for vector in table["vectors"]:
        vectors._replay(vector, table, failures)
    assert failures == []
    rows = {row["id"] for row in table["transitions"] if _removes(row["effects"])}
    assert rows - checked == set()


# --- A6: who hung up, through the real supervisor, runtime and call log --------------------------


class _Wired(_Ports):
    def __init__(self) -> None:
        super().__init__()
        self.handlers: dict[str, Any] = {}

    async def effect(self, name: str) -> None:
        handler = self.handlers.get(name.partition(":")[0])
        if handler is None:
            await super().effect(name)
        else:
            await handler(name)


async def _guest_hangs_up(sup: CallSupervisor, ports: _Wired) -> None:
    await _leaves(sup, ports, GUEST, "g1", "CLIENT_INITIATED")


async def _guest_is_lost(sup: CallSupervisor, ports: _Wired) -> None:
    await _leaves(sup, ports, GUEST, "g1", "SIGNAL_CLOSE")
    ports.now += 25 * SECOND
    await sup.submit(None)


async def _max_duration(sup: CallSupervisor, ports: _Wired) -> None:
    ports.now += 1_000 * SECOND
    await sup.submit(None)


async def _staff_hangs_up(sup: CallSupervisor, ports: _Wired) -> None:
    await sup.capability("cap.hang_up", sup.machine.ctx.epoch)


async def _job_shutdown(sup: CallSupervisor, ports: _Wired) -> None:
    return None


LEFT = "caller disconnect"


@pytest.mark.parametrize(
    ("end", "evidence", "transferred", "outcome", "ended_by", "status"),
    [
        (_guest_hangs_up, None, False, "abandoned", LEFT, "Completed"),
        (_guest_is_lost, None, False, "abandoned", LEFT, "Failed"),
        (_guest_hangs_up, "resolved", False, "resolved_by_ai", LEFT, "Completed"),
        (_guest_hangs_up, "handed_off", False, "escalated", LEFT, "Completed"),
        (_guest_hangs_up, "handed_off", True, "escalated", LEFT, "Completed"),
        (
            _staff_hangs_up,
            "handed_off",
            True,
            "escalated",
            "completed human handoff",
            "Completed",
        ),
        (_max_duration, None, False, "unknown", "call close", "Completed"),
        (_job_shutdown, None, False, "unknown", "call close", "Failed"),
    ],
)
async def test_the_record_says_the_caller_left_only_when_the_call_ended_that_way(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    end: Any,
    evidence: str | None,
    transferred: bool,
    outcome: str,
    ended_by: str,
    status: str,
) -> None:
    ports = _Wired()
    sup = _supervisor(ports)
    async with open_call(site, credential, trusted_credential) as call:
        writer = CallLogWriter(
            call.trusted,
            call.runtime,
            call_key="room-synthetic-0001",
            clock=lambda: site.now,
            end_reason=lambda: sup.machine.ctx.end_reason,
        )
        effects = build_effects(
            hold=SimpleNamespace(hold=lambda: None, release=lambda: None),
            speaker=mock.AsyncMock(),
            current=CurrentSession(lambda: None),
            supervisor=sup,
            usage_ledger=None,
            binder=None,
            binding=SimpleNamespace(reservation_id="res", call_key=CALL_KEY),  # type: ignore[arg-type]
            lifecycle=mock.AsyncMock(),
            runtime=call.runtime,
            end_flush_ms=500,
            audit=ports.audit,
            silence=SilenceKeepalive(),
            transcript=None,
            call_log=writer,
            trusted=call.trusted,
            escalations=EscalationMap(),
        )
        wanted = ("frappe.call_log_start", "frappe.call_log_end", "frappe.end_session")
        ports.handlers = {name: effects[name] for name in wanted}
        await _connected(sup, ports)
        await writer._await_start()
        if transferred:
            await _at(sup, ports, 10, cc.EVENT_AI_ESCALATE, live=True, recipients=2)
            await _at(sup, ports, 13, cc.EVENT_AI_LINE_DONE)
            ports.now = 20 * SECOND
            await _staff_joins(sup)
            await settle()
            await _at(sup, ports, 22, cc.EVENT_ADMISSION_COMPLETED)
        if evidence is not None:
            setattr(call.runtime.evidence, evidence, True)
        call.runtime.evidence.human_took_over = transferred  # a committed handoff.complete
        await end(sup, ports)
        await settle()
        assert sup.machine.ended or end is _job_shutdown
        shutdown = CallShutdown(
            supervisor=sup,
            usage_ledger=mock.MagicMock(settle=mock.AsyncMock()),
            binder=None,
            binding=mock.Mock(reservation_id="res"),
            lifecycle=mock.AsyncMock(),
            runtime=call.runtime,
            trusted=mock.AsyncMock(),
            frappe=mock.AsyncMock(),
            handoff=lambda: None,
            endpoint=lambda: None,
            silence=SilenceKeepalive(),
            transcript=mock.AsyncMock(),
            call_log=writer,
        )
        await shutdown()
    (log,) = [r.params for r in site.requests if r.path == END_LOG]
    assert (log["outcome"], log["status"]) == (outcome, status)
    assert f"Ended by: {ended_by}." in log["summary"]
    (ended,) = [r.params for r in site.requests if r.path == END]
    assert ended["outcome"] == outcome
