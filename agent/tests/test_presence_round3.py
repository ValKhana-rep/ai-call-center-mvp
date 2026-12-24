"""Round 3 of part 2b-1: a late commit drops no due timer, a microphone that is published and not
yet subscribed, a staff button while the guest's leave waits, and three uncaught mutations."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from receptionist import call_contract as cc
from receptionist import hold_capability as hc
from receptionist.presence import RoomPresence, there_for_action
from tests.contract_fake import FakeSite
from tests.grant_support import STAFF, Call, server, until
from tests.handoff_support import STAFF_USER, handoff_call, live_mic
from tests.livekit_socket import SocketServer
from tests.real_room import DOWN, UP, RealRoom
from tests.test_call_action_production import _supervisor_transferred_for
from tests.test_call_action_route import WALL, _mint, _raw_key
from tests.test_grant_completion import _wired
from tests.test_grant_late_commit import _SlowReply
from tests.test_handoff import done, ready
from tests.test_lost_connections import _at, _in_state, _Wired
from tests.test_presence_floor import _press, _transferred
from tests.test_supervisor import GUEST, _connected, _supervisor, settle

__all__ = ["server"]


# --- B3: a timer that falls due while the late commit waits for the lock ---------------------


async def _commit_across(sup: Any, ports: Any, timer: str) -> bool:
    """The commit arrives 0.5 s before ``timer`` is due and gets the lock 0.5 s after it."""
    deadline = sup.machine.ctx.timers[timer]
    ports.floor.staff_silent_value = False
    await sup._lock.acquire()
    ports.now = deadline - 500
    queued = asyncio.ensure_future(sup.late_commit(sup.machine.ctx.escalations))
    await asyncio.sleep(0.01)
    ports.now = deadline + 500
    sup._lock.release()
    taken: bool = await queued
    await asyncio.sleep(0.05)
    await settle()
    return taken


@pytest.mark.parametrize("admitting", [False, True], ids=["in_the_hold", "admitting"])
@pytest.mark.parametrize(
    ("timer", "reason"), [("max_call", "max_duration"), ("guest_grace", "guest_lost")]
)
async def test_a_due_timer_is_not_dropped_by_a_queued_late_commit(
    timer: str, reason: str, admitting: bool
) -> None:
    ports = _Wired()
    sup = _supervisor(ports, **({"max_call_ms": 60_000} if timer == "max_call" else {}))
    await _connected(sup, ports)
    await _at(sup, ports, 10, cc.EVENT_AI_ESCALATE, live=True, recipients=2)
    await _at(sup, ports, 13, cc.EVENT_AI_LINE_DONE)
    if timer == "guest_grace":
        await _at(sup, ports, 14, cc.EVENT_GUEST_DISCONNECTED, sid="g1", reason="transient")
    if admitting:  # the commit then goes through T43 first
        await _at(sup, ports, 15, cc.EVENT_STAFF_CLAIMED, sid="s1", identity="staff-1")
    assert await _commit_across(sup, ports, timer)
    assert (sup.machine.state, sup.machine.ctx.end_reason) == ("ended", reason)
    assert ports.audits.count("call.ended") == 1 and "timer.dropped" not in ports.audits
    await sup.aclose()


async def test_the_hold_limit_due_in_the_gap_does_not_fire_after_the_commit() -> None:
    ports = _Wired()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    await _at(sup, ports, 10, cc.EVENT_AI_ESCALATE, live=True, recipients=2)
    await _at(sup, ports, 13, cc.EVENT_AI_LINE_DONE)
    assert await _commit_across(sup, ports, cc.TIMER_INITIAL_HOLD_MAX)
    assert sup.machine.ctx.recovery_reason == "staff_left"
    assert cc.TIMER_INITIAL_HOLD_MAX not in sup.machine.ctx.timers
    assert "escalation.unanswered" not in ports.audits and "timer.dropped" not in ports.audits
    await sup.aclose()


async def test_a_staff_grace_due_in_the_gap_fires_once() -> None:
    sup, ports = await _in_state("transferred")
    await sup.staff_left("staff-1", "s1", "SIGNAL_CLOSE")
    assert not await _commit_across(sup, ports, cc.TIMER_STAFF_GRACE)
    assert sup.machine.state == "ai_recovery"
    assert ports.audits.count("staff.left") == 1 and "timer.dropped" not in ports.audits
    await sup.aclose()


# --- P1: published and not yet subscribed -----------------------------------------------------


async def test_a_staff_microphone_back_but_not_subscribed_is_not_silent(
    server: SocketServer,
) -> None:
    call, real = await _transferred(server)
    server.plan["UpdateParticipant"] = ["fail"]
    server.plan["RemoveParticipant"] = ["fail"]
    there = real.lose_everybody(direct=False)
    press = _press(call, cc.EVENT_CAP_RETURN_TO_AI)
    await asyncio.sleep(0.4)
    for identity, sid in there.items():
        real.join(identity, sid, mic=False)
        real.publish(identity)
    real.state(UP)
    await asyncio.sleep(0.2)
    assert "ai.session_start" not in call.log
    for identity in there:
        real.subscribe(identity)
    await press
    await until(lambda: call.sup.machine.ended, 5)
    assert "ai.session_start" not in call.log  # never the AI beside live staff
    await call.close()


async def test_a_republished_microphone_in_a_healthy_room_waits_for_nothing() -> None:
    """Only the return from a reconnect waits for the subscription; here it stays as on main."""
    real = RealRoom()
    real.join(STAFF, "s1")
    presence = RoomPresence(real.room)
    presence.on("track_unsubscribed", lambda *_: None)
    real.unpublish(STAFF)
    real.publish(STAFF)
    (publication,) = presence.heard(STAFF).track_publications.values()
    assert not publication.subscribed


# --- D2: a staff button while the guest's unexplained leave waits -----------------------------


@asynccontextmanager
async def _panel(
    site: FakeSite, credential: Any, trusted: Any
) -> AsyncIterator[tuple[Any, RealRoom, RoomPresence, Any]]:
    """A transferred call, its real handoff runtime reading the presence, and the route's step."""
    async with handoff_call(site, credential, trusted) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER, live_mic())
        await done(h)
        sup, _ports, clock = await _supervisor_transferred_for(STAFF_USER)
        real = RealRoom()
        real.join(GUEST, "g1")
        real.join(STAFF_USER, "s1")
        presence = RoomPresence(real.room, counts=sup.takes_part)
        h.handoff.detach()
        h.handoff.attach(presence)
        tasks: list[asyncio.Task[Any]] = []
        presence.on(
            "participant_disconnected",
            lambda p: tasks.append(asyncio.ensure_future(sup.guest_left(p.sid, "UNKNOWN_REASON"))),
        )
        raw = _raw_key()

        async def press(action: str) -> tuple[int, str | None]:
            admission = h.handoff.capability_admission()
            assert admission is not None
            call_token = _mint(
                raw,
                WALL,
                sub=STAFF_USER,
                session=admission.session_id,
                ticket=admission.ticket,
                claim_gen=admission.generation,
                epoch=sup.machine.ctx.epoch,
                action=action,
            )
            answer = await sup.capability_token(
                call_token,
                key=hc.key_from_bytes(raw),
                now=clock[0],
                live_of=h.handoff.capability_admission,
            )
            await settle()
            return answer

        yield sup, real, presence, press
        await sup.aclose()


@pytest.mark.parametrize(
    ("action", "after"),
    [
        ("hold", "staff_hold"),
        ("resume", "transferred"),
        ("return_to_ai", "returned_to_ai"),
        ("hang_up", "ended"),
    ],
)
async def test_a_button_works_while_the_guests_unexplained_leave_waits(
    site: FakeSite, credential: Any, trusted_credential: Any, action: str, after: str
) -> None:
    async with _panel(site, credential, trusted_credential) as (sup, real, presence, press):
        if action == "resume":
            assert (await press("hold"))[0] == 200
        real.leave(GUEST)
        assert (await press(action))[0] == 200
        ends = {after, cc.STATE_AI_ACTIVE} if after == "returned_to_ai" else {after}
        assert sup.machine.state in ends
        if action == "hang_up":
            assert sup.machine.ctx.end_reason == "staff_hangup"
        # The press ended no wait: the guest is still listed, and nothing is proven of them.
        assert GUEST in presence.remote_participants and presence.connection_state == DOWN


@pytest.mark.parametrize("how", ["the_staff_leave_unexplained", "the_worker_is_away"])
async def test_a_button_is_still_refused(
    site: FakeSite, credential: Any, trusted_credential: Any, how: str
) -> None:
    async with _panel(site, credential, trusted_credential) as (sup, real, _presence, press):
        if how == "the_worker_is_away":
            real.state(DOWN)
        else:
            real.leave(STAFF_USER)
        assert await press("hold") == (403, "capability_mismatch")
        assert sup.machine.state == cc.STATE_TRANSFERRED


# --- P6: mutations that survived --------------------------------------------------------------


async def test_the_silence_check_reads_the_last_seen_microphone_while_the_worker_is_away() -> None:
    real = RealRoom()
    real.join(STAFF, "s1")
    presence = RoomPresence(real.room)
    presence.on("track_unsubscribed", lambda *_: None)
    real.unpublish(STAFF)
    real.state(DOWN)
    assert presence.heard(STAFF).track_publications


async def test_the_staff_of_the_call_count_without_an_admission() -> None:
    sup, _ports, _clock = await _supervisor_transferred_for(STAFF)
    sup._admitted = None  # as after a grant that failed
    assert sup.takes_part(STAFF) and not sup.takes_part("stranger")
    await sup.aclose()


async def test_a_late_commit_carries_the_escalation_it_was_sent_in(
    server: SocketServer,
    site: FakeSite,
    credential: Any,
    trusted_credential: Any,
) -> None:
    call = Call(server)
    async with _wired(call, site, credential, trusted_credential) as h:
        now = [1]
        told: list[int] = []

        async def late(escalation: int) -> bool:
            told.append(escalation)
            return False

        h.handoff._escalation = lambda: now[0]
        h.handoff._on_late_commit = late
        slow = _SlowReply(h.handoff._trusted)
        h.handoff._trusted = slow  # type: ignore[assignment]
        h.room.join(STAFF_USER, live_mic())
        await call.sup.staff_joined(STAFF_USER, "s1")
        await asyncio.wait_for(slow.sent.wait(), 5)
        h.room.participants[STAFF_USER].track_publications["TR_0"].muted = True
        h.room.touch("track_muted")
        now[0] = 2  # the call has escalated again meanwhile
        slow.answer.set()
        await until(lambda: told)
        assert told == [1]
    await call.close()


# --- P-373: the six mutations that were still uncaught ----------------------------------------


async def test_a_reconnect_return_and_every_track_notice() -> None:
    """One walk over the presence: the three notices that were not watched, a waiting microphone
    for a button, and the return from a full reconnect before and after the subscription."""
    real = RealRoom()
    real.join(STAFF, "s1")
    presence = RoomPresence(real.room)
    told: list[str] = []
    for name in ("track_published", "track_subscribed", "track_muted", "track_unmuted"):
        presence.on(name, lambda *_, name=name: told.append(name))
    real.publish(STAFF)
    real.subscribe(STAFF)
    real.mute(STAFF)
    real.mute(STAFF, False)
    assert told == ["track_published", "track_subscribed", "track_muted", "track_unmuted"]

    real.unpublish(STAFF)  # a waiting microphone refuses no button
    assert presence.stands_in(STAFF) and there_for_action(presence, STAFF, True)
    real.publish(STAFF)
    real.subscribe(STAFF)

    there = real.lose_everybody(direct=False)
    for identity, sid in there.items():
        real.join(identity, sid, mic=False)
        real.publish(identity)
    real.state(UP)
    (heard,) = presence.heard(STAFF).track_publications.values()
    assert heard.subscribed  # not back yet: what was last seen stands
    real.subscribe(STAFF)
    assert not presence.stands_in(STAFF) and STAFF not in presence._returning
