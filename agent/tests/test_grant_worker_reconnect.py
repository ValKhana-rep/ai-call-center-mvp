"""Round 3. While the worker's own room connection is not up nobody's silence is known: the hold
stays on and the reconnect decides (B1). And the smaller points of review 2. The real supervisor,
its release gate and ``HandoffRuntime`` over the real ``LiveKitAPI`` on a local socket."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from livekit import rtc

from receptionist import call_contract as cc
from receptionist.call_wiring import route_joined, route_left
from receptionist.config import ApiCredential
from receptionist.handoff import COMPLETE_METHOD, STATUS_INSTRUCTIONS, ConversationHold
from tests.contract_fake import FakeSite
from tests.grant_support import GUEST, STAFF, Call, quick_rounds, server, short_limits, until
from tests.handoff_support import (
    OTHER_STAFF,
    STAFF_USER,
    Harness,
    handoff_call,
    live_mic,
    release_grant,
    request_grant,
)
from tests.livekit_socket import SocketServer
from tests.test_grant_withdraw import _held_call, _Session

__all__ = ["quick_rounds", "server", "short_limits"]
UP = rtc.ConnectionState.CONN_CONNECTED
DOWN = rtc.ConnectionState.CONN_RECONNECTING


def _worker(call: Call | None, h: Harness, state: int) -> None:
    h.room.connection_state = state  # type: ignore[attr-defined]
    if call is not None:
        call.room.connection_state = state  # type: ignore[attr-defined]
    h.room.touch("connection_state_changed")


class _Sends:
    """The trusted client; a send can be made to wait for ``answer``."""

    def __init__(self, real: Any, *, wait: bool = False) -> None:
        self._real = real
        self.count = 0
        self.answer = asyncio.Event()
        if not wait:
            self.answer.set()

    async def call(self, method: str, body: Any, **kwargs: Any) -> Any:
        outcome = await self._real.call(method, body, **kwargs)
        if method == COMPLETE_METHOD:
            self.count += 1
            await self.answer.wait()
        return outcome


def _spy(h: Harness, **kwargs: Any) -> _Sends:
    spy = _Sends(h.handoff._trusted, **kwargs)
    h.handoff._trusted = spy  # type: ignore[assignment]
    return spy


async def _join(call: Call, h: Harness, sid: str = "s1") -> None:
    h.room.join(STAFF_USER, live_mic())
    await call.sup.staff_joined(STAFF_USER, sid)


@pytest.mark.parametrize("when", ["in_the_hold", "between_retries", "after_the_last_send"])
async def test_a_reconnecting_worker_keeps_the_ai_held_until_it_is_back(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    when: str,
) -> None:
    async with _held_call(server, site, credential, trusted_credential) as (call, h, hold, _):
        h.handoff._hold = 0.3
        h.handoff._retry = 0.2
        spy = _spy(h, wait=when == "after_the_last_send")
        if when != "in_the_hold":
            sends = 1 if when == "between_retries" else 4
            site.fail_after = [httpx2.ReadTimeout("synthetic") for _ in range(sends)]
        if when == "after_the_last_send":
            site.fail_after = [httpx2.ReadTimeout("synthetic") for _ in range(4)]
            spy.answer.set()
        await _join(call, h)
        if when == "in_the_hold":
            await until(lambda: hold.held)
        else:
            await until(lambda: spy.count == (1 if when == "between_retries" else 4))
        _worker(call, h, DOWN)
        sent = spy.count
        await h.settle(1.0)
        assert hold.held and h.notes == []
        assert spy.count == sent  # nothing is sent while the connection is down
        _worker(call, h, UP)
        await until(lambda: h.handoff.transferred, 5)
        assert h.notes == []


async def test_a_commit_that_arrives_while_reconnecting_waits_for_the_connection(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    async with _held_call(server, site, credential, trusted_credential) as (call, h, hold, _):
        spy = _spy(h, wait=True)
        await _join(call, h)
        await until(lambda: spy.count == 1)
        _worker(call, h, DOWN)
        spy.answer.set()
        await h.settle(0.5)
        assert hold.held and not h.handoff.transferred
        assert not h.call.runtime.evidence.handoff_diverged
        _worker(call, h, UP)
        await until(lambda: h.handoff.transferred, 5)


@pytest.mark.usefixtures("quick_rounds")
async def test_an_expiry_while_reconnecting_removes_before_it_releases(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    async with _held_call(server, site, credential, trusted_credential) as (call, h, hold, _):
        h.handoff._hold = 30
        await _join(call, h)
        await until(lambda: hold.held)
        server.plan["RemoveParticipant"] = [0.2, "ok"]
        _worker(call, h, DOWN)
        site.now += timedelta(minutes=6)
        await until(lambda: "RemoveParticipant" in server.methods())
        await until(lambda: not h.handoff._dropping)
        await asyncio.sleep(0.2)  # the removal is answered, and some rounds
        assert hold.held
        await call.past_the_hold_limit()
        await until(lambda: not hold.held, 5)


async def test_a_reconnecting_worker_drops_no_removal(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    """Absent from a list that is only a cache is not gone."""
    async with handoff_call(site, credential, trusted_credential) as h:
        tries: list[str] = []

        async def remove(identity: str) -> None:
            tries.append(identity)
            raise TimeoutError

        h.handoff._remove = remove
        _worker(None, h, DOWN)
        await h.handoff._remove_human(STAFF_USER)
        assert len(tries) == 3


async def test_a_replaced_person_is_removed_while_reconnecting(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket = await h.escalate()
        first = await request_grant(site, ticket)
        assert await h.handoff.present(first) is not None
        release_grant(site, first)
        _worker(None, h, DOWN)
        assert await h.handoff.present(await request_grant(site, ticket, OTHER_STAFF))
        assert h.removed == [STAFF_USER]


async def test_a_note_of_an_earlier_admission_is_not_told_later(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    """P2: after a late commit the table releases the AI, not the runtime."""
    async with handoff_call(site, credential, trusted_credential) as h:
        h.handoff.withdraw_ungranted()
        h.handoff._tell("diverged")  # held: the note waits
        ticket = await h.escalate()
        assert await h.handoff.present(await request_grant(site, ticket)) is not None
        h.handoff._may_complete = lambda: False
        h.room.join(STAFF_USER, live_mic())
        h.room.participants[STAFF_USER].track_publications["TR_0"].muted = True
        h.room.touch("track_muted")
        assert h.holds[-1] is False and h.notes == []


async def test_a_reopened_call_does_not_release_inside_the_next_hold(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, close_on_transfer=False) as h:
        ticket = await h.escalate()
        assert await h.handoff.present(await request_grant(site, ticket)) is not None
        h.room.join(STAFF_USER, live_mic())
        await asyncio.wait_for(h.done.wait(), 3)
        h.room.leave(STAFF_USER)
        h.handoff._note = STATUS_INSTRUCTIONS["unconfirmed"]
        h.handoff.reopen()
        assert not h.handoff._held and h.handoff._note is None
        h.holds.clear()
        ticket = await h.escalate()
        assert await h.handoff.present(await request_grant(site, ticket, OTHER_STAFF))
        assert h.holds == []


# --- the release gate ----------------------------------------------------------------------


async def _gated(server: SocketServer) -> tuple[Call, list[str]]:
    """A call with the AI live and one person nobody can show to be silent."""
    server.plan["RemoveParticipant"] = ["fail"]
    call = Call(server)
    await call.connecting()
    call.sup._unshown = {"staff-9"}
    return call, []


def _removals(server: SocketServer, identity: str = "staff-9") -> int:
    return sum(
        method == "RemoveParticipant" and identity.encode() in body
        for method, body in server.requests
    )


def _ask(call: Call, made: list[str], name: str, wanted: Any = lambda: True) -> None:
    call.sup.gate_release(lambda: made.append(name), wanted)


async def test_only_the_newest_owed_release_is_made_and_rounds_are_paused(
    server: SocketServer,
) -> None:
    call, made = await _gated(server)
    _ask(call, made, "old")
    _ask(call, made, "new")
    await asyncio.sleep(2.2)
    assert 2 <= _removals(server) <= 8  # a round a second, each with the adapter's late tries
    server.plan["RemoveParticipant"] = ["ok"]
    await until(lambda: made, 3)
    await asyncio.sleep(1.2)
    assert made == ["new"]
    await call.close()


@pytest.mark.parametrize("how", ["not_wanted", "ai_hold", "call_ends"])
async def test_a_void_release_ends_the_rounds(server: SocketServer, how: str) -> None:
    call, made = await _gated(server)
    wanted = [True]
    _ask(call, made, "one", lambda: wanted[0])
    await until(lambda: _removals(server) >= 1)
    if how == "not_wanted":
        wanted[0] = False
    elif how == "ai_hold":
        await call.sup._run_effect("ai.hold")
    else:
        await call.sup.guest_left("g1", "CLIENT_INITIATED")
    releaser = call.sup._releaser
    assert releaser is not None
    await until(releaser.done, 2)
    assert made == []
    await call.close()


async def test_a_person_admitted_again_is_not_removed_by_an_owed_release(
    server: SocketServer,
) -> None:
    call, made = await _gated(server)
    call.sup._unshown = {STAFF}
    _ask(call, made, "one")
    await until(lambda: _removals(server, STAFF) >= 1)
    await call.sup.staff_token_request(STAFF)
    await asyncio.sleep(1.0)  # the adapter's late tries of the earlier round are superseded
    before = _removals(server, STAFF)
    await asyncio.sleep(1.5)
    assert _removals(server, STAFF) == before and made == []
    await call.close()


async def test_who_may_publish_is_noted_at_the_grant_and_cleared_by_answers(
    server: SocketServer,
) -> None:
    call = Call(server)
    await call.transferred()
    assert call.sup.may_publish(STAFF)
    await call.sup.capability("cap.hold", call.sup.machine.ctx.epoch)
    assert not call.sup.may_publish(STAFF)  # the revoke was answered
    await call.sup.capability("cap.resume", call.sup.machine.ctx.epoch)
    assert call.sup.may_publish(STAFF)
    await call.sup.staff_left(STAFF, "an-old-sid", "DUPLICATE_IDENTITY")
    call.sup._latest_sid[STAFF] = "s2"
    call.sup._unshown = {STAFF}
    await call.sup.staff_left(STAFF, "s1", "DUPLICATE_IDENTITY")  # not the newest connection
    assert call.sup.may_publish(STAFF) and STAFF in call.sup._unshown
    await call.sup.staff_left(STAFF, "s2", "CLIENT_INITIATED")
    assert not call.sup.may_publish(STAFF) and STAFF not in call.sup._unshown
    await call.close()


@pytest.mark.usefixtures("short_limits")
async def test_a_refused_joiner_who_cannot_be_removed_is_unshown_again(
    server: SocketServer,
) -> None:
    """P1: a late grant can have reached the new connection. In the hold the AI stays off."""
    call = Call(server, initial_hold_max_ms=3_000)
    await call.escalated()
    await call.sup.staff_token_request(STAFF)
    server.plan["UpdateParticipant"] = ["ok", "stall"]
    server.plan["RemoveParticipant"] = ["stall"]
    await call.sup.staff_joined(STAFF, "s1")
    await until(lambda: call.state == "initial_hold", 10)
    server.plan["RemoveParticipant"] = ["fail"]
    reason = rtc.DisconnectReason.CLIENT_INITIATED
    gone = SimpleNamespace(identity=STAFF, sid="s1", disconnect_reason=reason)
    await route_left(call.sup, call.ports, GUEST, gone)
    call.log.clear()
    with pytest.raises(Exception, match=r"."):
        await route_joined(call.sup, call.ports, GUEST, SimpleNamespace(identity=STAFF, sid="s9"))
    assert STAFF in call.sup._unshown
    call.sup.arm_timers()
    await until(lambda: call.sup.machine.ended, 15)
    assert "ai.release_hold" not in call.log
    await call.close()


@pytest.mark.parametrize("fails", ["for_three_seconds", "for_ever"])
async def test_a_refused_joiner_never_silences_an_ai_that_is_speaking(
    server: SocketServer, fails: str
) -> None:
    call = Call(server)
    hold = ConversationHold(_Session())

    async def ai_hold(_name: str) -> None:
        hold.hold()

    call.ports._effects["ai.hold"] = ai_hold
    await call.transferred()
    await call.sup.staff_left(STAFF, "s1", "CLIENT_INITIATED")
    await until(lambda: call.state == cc.STATE_AI_ACTIVE, 10)
    hold.release()  # the harness records the release effect only
    server.down(3.0 if fails == "for_three_seconds" else 600, only="RemoveParticipant")
    with pytest.raises(Exception, match=r"."):
        await route_joined(call.sup, call.ports, GUEST, SimpleNamespace(identity=STAFF, sid="s9"))
    for _ in range(40):
        assert not hold.held
        await asyncio.sleep(0.1)
    assert call.state == cc.STATE_AI_ACTIVE
    await call.close()


async def test_a_stranger_who_cannot_be_removed_holds_nothing(server: SocketServer) -> None:
    server.plan["RemoveParticipant"] = ["fail"]
    call = Call(server)
    await call.escalated()
    with pytest.raises(Exception, match=r"."):
        await call.sup.staff_joined("stranger-1", "x1")
    assert not call.sup._unshown
    await call.close()


async def test_while_the_worker_reconnects_only_a_listed_live_person_needs_an_answer(
    server: SocketServer,
) -> None:
    """Absent or muted in the list is silent, as with the connection up."""
    call = Call(server)
    call.room.publish_audio(STAFF)
    call.room.connection_state = DOWN  # type: ignore[attr-defined]
    assert call.ports.floor.staff_silent(OTHER_STAFF)
    assert not call.ports.floor.staff_silent(STAFF)  # listed and live, nothing answered
    call.room.remote_participants[STAFF].track_publications[f"TR_{STAFF}"].muted = True
    assert call.ports.floor.staff_silent(STAFF)
    await call.close()


# --- the end of a hold whose connection never returns: existing limits only ---------------------


@pytest.mark.parametrize("api", ["answers", "unreachable"])
@pytest.mark.parametrize("waiting_for", ["the_next_round", "a_commit"])
@pytest.mark.usefixtures("short_limits")
async def test_during_the_admission_the_hold_limit_ends_the_wait(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    waiting_for: str,
    api: str,
) -> None:
    """``initial_hold_max`` (row T47): an answered revoke moves the call on to the AI; without
    one the silence check fails after ``floor_verify`` and the call ends."""
    async with _held_call(
        server, site, credential, trusted_credential, initial_hold_max_ms=2_000
    ) as (call, h, hold, _):
        h.handoff._hold = 30 if waiting_for == "the_next_round" else 0.05
        call.sup.arm_timers()
        spy = _spy(h, wait=True)
        await _join(call, h)
        if waiting_for == "a_commit":
            await until(lambda: spy.count == 1)
        else:
            await until(lambda: hold.held)
        await until(lambda: call.sup.machine.ctx.floor == cc.FLOOR_STAFF)
        await h.settle(0.2)
        if api == "unreachable":
            call.room.publish_audio(STAFF_USER)
        _worker(call, h, DOWN)
        spy.answer.set()
        if api == "unreachable":
            server.plan["UpdateParticipant"] = ["stall"]
            server.plan["RemoveParticipant"] = ["stall"]
            await until(lambda: call.sup.machine.ended, 10)
            assert call.sup.machine.ctx.end_reason == "floor_unverifiable"
            assert hold.held
        else:
            await until(lambda: call.state == cc.STATE_AI_ACTIVE and not hold.held, 10)
            if waiting_for == "a_commit":
                await until(lambda: h.call.runtime.evidence.handoff_diverged, 3)
        assert not h.handoff.transferred


@pytest.mark.parametrize(
    ("state", "setting"),
    [("transferred", "max_call_ms"), ("staff_hold", "staff_hold_hard_max_ms")],
)
async def test_after_the_admission_an_existing_limit_moves_a_call_whose_worker_stays_away(
    server: SocketServer, state: str, setting: str
) -> None:
    call = Call(server, **{setting: 1_500})
    await call.transferred()
    if state == "staff_hold":
        await call.sup.capability("cap.hold", call.sup.machine.ctx.epoch)
    assert call.state == state
    call.room.connection_state = DOWN  # type: ignore[attr-defined]
    call.sup.arm_timers()
    if state == "transferred":
        await until(lambda: call.sup.machine.ended, 10)
        assert call.sup.machine.ctx.end_reason == "max_duration"
    else:  # the revoke of the hold was answered: the AI may come back
        await until(lambda: call.state == cc.STATE_AI_ACTIVE, 10)
    await call.close()


async def test_a_server_answer_shows_silence_while_the_worker_reconnects(
    server: SocketServer,
) -> None:
    call = Call(server)
    await call.transferred()
    call.room.publish_audio(STAFF)
    call.room.connection_state = DOWN  # type: ignore[attr-defined]
    assert not call.ports.floor.staff_silent(STAFF)  # listed: the cache proves nothing
    await call.ports.remove_participant(STAFF, 0)
    assert call.ports.floor.staff_silent(STAFF)
    await call.close()


async def test_in_the_initial_hold_the_hold_limit_releases_while_the_worker_stays_away(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    """Row T31: the person was never claimed, so never granted a microphone."""
    async with _held_call(
        server, site, credential, trusted_credential, initial_hold_max_ms=2_000
    ) as (call, h, hold, _):
        h.handoff._hold = 30
        h.room.join(STAFF_USER, live_mic())  # the runtime holds; no join notice for the machine
        await until(lambda: hold.held)
        _worker(call, h, DOWN)
        call.sup.arm_timers()
        await until(lambda: call.state == cc.STATE_AI_ACTIVE and not hold.held, 10)


# --- Q1: a short reconnect with failing requests, after the staff member has left ----------------


async def _left_t54(call: Call) -> None:
    await call.sup.staff_left(STAFF, "s1", "CLIENT_INITIATED")


async def _left_t57(call: Call) -> None:
    await call.sup.staff_left(STAFF, "s1", "SIGNAL_CLOSE")
    call.sup.arm_timers()  # the staff grace


async def _left_t52(call: Call) -> None:
    await call.sup.capability("cap.return_to_ai", call.sup.machine.ctx.epoch)


@pytest.mark.parametrize("away", [1.5, 2.3])
@pytest.mark.parametrize("row", ["T54", "T57", "T78", "T52"])
async def test_a_person_who_has_left_does_not_end_the_call_in_a_short_reconnect(
    server: SocketServer, row: str, away: float
) -> None:
    call = Call(server, staff_grace_ms=200)
    await call.transferred()
    if row == "T78":
        await call.sup.capability("cap.hold", call.sup.machine.ctx.epoch)
        await until(lambda: call.sup.machine.ctx.verify == "none")
    server.down(away)
    call.room.connection_state = DOWN  # type: ignore[attr-defined]
    asyncio.get_running_loop().call_later(away, setattr, call.room, "connection_state", UP)
    await {"T54": _left_t54, "T57": _left_t57, "T78": _left_t57, "T52": _left_t52}[row](call)
    await until(lambda: call.state == cc.STATE_AI_ACTIVE or call.sup.machine.ended, 12)
    assert call.state == cc.STATE_AI_ACTIVE, call.sup.machine.ctx.end_reason
    await call.close()


@pytest.mark.parametrize("answered", ["revoke", "removal"])
async def test_a_listed_person_shown_silent_by_the_server_lets_the_ai_back(
    server: SocketServer, answered: str
) -> None:
    call = Call(server)
    await call.transferred()
    call.room.publish_audio(STAFF)  # still listed: the cache is stale
    server.plan["RemoveParticipant" if answered == "revoke" else "UpdateParticipant"] = ["fail"]
    call.room.connection_state = DOWN  # type: ignore[attr-defined]
    await _left_t52(call)
    await until(lambda: call.state == cc.STATE_AI_ACTIVE, 10)
    await call.close()


async def test_a_removal_answered_after_a_newer_join_shows_nothing(server: SocketServer) -> None:
    call = Call(server)
    await call.transferred()
    call.room.publish_audio(STAFF)
    server.plan["RemoveParticipant"] = [0.3]
    removal = asyncio.ensure_future(call.ports.remove_participant(STAFF, 0))
    await until(lambda: "RemoveParticipant" in server.methods())
    call.ports.floor.forget(STAFF)  # the join notice of a newer connection
    await removal
    call.room.connection_state = DOWN  # type: ignore[attr-defined]
    assert not call.ports.floor.staff_silent(STAFF)
    await call.close()


# --- lines that stay: each has a test -----------------------------------------------------------


@pytest.mark.parametrize("why", ["expired", "reconnecting"])
async def test_no_round_starts_for_a_person_who_may_not_be_completed_now(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential, why: str
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        h.handoff._expiry_poll = 30  # the watcher is not what decides here
        ticket = await h.escalate()
        assert await h.handoff.present(await request_grant(site, ticket)) is not None
        if why == "expired":
            site.now += timedelta(minutes=6)
        else:
            h.room.connection_state = DOWN  # type: ignore[attr-defined]
        h.room.join(STAFF_USER, live_mic())
        assert h.holds == [] and h.handoff._hold_task is None


async def test_a_withdrawal_ends_the_wait_for_a_commit(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket = await h.escalate()
        assert await h.handoff.present(await request_grant(site, ticket)) is not None
        spy = _spy(h, wait=True)
        h.room.join(STAFF_USER, live_mic())
        await until(lambda: spy.count == 1)
        _worker(None, h, DOWN)
        spy.answer.set()
        await h.settle()
        h.handoff.withdraw_ungranted()  # admissions stay open
        await until(lambda: h.call.runtime.evidence.handoff_diverged, 2)


async def test_a_blip_in_the_hold_costs_no_cycle_and_keeps_the_pending_note(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket = await h.escalate()
        assert await h.handoff.present(await request_grant(site, ticket)) is not None
        admission = h.handoff._admission
        assert admission is not None
        h.handoff._hold = 0.3
        spy = _spy(h)
        site.fail_after = [httpx2.ReadTimeout("synthetic") for _ in range(4)]
        h.room.join(STAFF_USER, live_mic())
        await until(lambda: spy.count == 4)
        await h.settle(0.1)  # the second hold: a note is pending
        h.handoff._hold = 30  # the hold after the blip stays
        _worker(None, h, DOWN)
        _worker(None, h, UP)
        await h.settle(0.5)
        assert spy.count == 4 and h.handoff._cycles[admission.grant_id] == 1
        h.room.leave(STAFF_USER)
        await until(lambda: h.notes == [STATUS_INSTRUCTIONS["unconfirmed"]])


async def test_holding_again_ends_the_rounds_of_the_owed_release(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    call, _ = await _gated(server)
    async with handoff_call(site, credential, trusted_credential) as h:
        h.handoff._release_gate = call.sup.gate_release
        h.handoff._set_held(True)
        h.handoff._set_held(False)
        await until(lambda: _removals(server) >= 1)
        h.handoff._set_held(True)
        releaser = call.sup._releaser
        assert releaser is not None
        await until(releaser.done, 2)
    await call.close()


async def test_a_refused_joiner_with_no_failed_grant_changes_nothing_later(
    server: SocketServer,
) -> None:
    """They had the call and left; they rejoin and cannot be removed. No grant of theirs is in
    doubt, so the next unanswered hold gives the AI back."""
    call = Call(server, initial_hold_max_ms=1_000)
    await call.transferred()
    await call.sup.staff_left(STAFF, "s1", "CLIENT_INITIATED")
    await until(lambda: call.state == cc.STATE_AI_ACTIVE, 10)
    server.down(600, only="RemoveParticipant")
    with pytest.raises(Exception, match=r"."):
        await route_joined(call.sup, call.ports, GUEST, SimpleNamespace(identity=STAFF, sid="s9"))
    await call.sup.escalate(live=True, recipients=1)
    await call.sup.submit(call.sup.event(cc.EVENT_AI_LINE_DONE))
    call.log.clear()
    call.sup.arm_timers()
    await until(lambda: "ai.release_hold" in call.log or call.sup.machine.ended, 15)
    assert "ai.release_hold" in call.log
    await call.close()


async def test_a_cached_mute_proves_nothing_while_nothing_is_answered(
    server: SocketServer,
) -> None:
    """Listed, cached as muted, nothing answered, back after 2.3 s: the microphone grant still
    stands, so they can unmute at any moment (floor-control.md section 3)."""
    call = Call(server)
    await call.transferred()
    call.room.publish_audio(STAFF)
    call.room.remote_participants[STAFF].track_publications[f"TR_{STAFF}"].muted = True
    server.down(2.3)
    call.room.connection_state = DOWN  # type: ignore[attr-defined]
    asyncio.get_running_loop().call_later(2.3, setattr, call.room, "connection_state", UP)
    await _left_t52(call)
    await until(lambda: call.state == cc.STATE_AI_ACTIVE or call.sup.machine.ended, 12)
    assert call.sup.machine.ctx.end_reason == "floor_unverifiable"
    assert "ai.session_start" not in call.log
    await call.close()
