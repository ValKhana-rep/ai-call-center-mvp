"""The staff silence check when LiveKit does not answer (floor-control.md section 3): the real
supervisor over the real adapter and ``LiveKitAPI`` on a local socket, with the real limits."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest
from livekit import rtc

from receptionist import call_contract as cc
from receptionist.call_state import CallStateMachine
from receptionist.floor import permission_for
from tests.grant_support import STAFF, Call, server, until
from tests.livekit_socket import SocketServer

__all__ = ["server"]


async def _on_the_call(server: SocketServer) -> Call:
    """The staff have the call and their microphone is on."""
    call = Call(server)
    await call.transferred()
    call.room.publish_audio(STAFF)
    call.sup.arm_timers()
    return call


def _microphone(call: Call) -> object:
    return call.room.remote_participants[STAFF].track_publications[f"TR_{STAFF}"]


def _mute(call: Call, muted: bool = True) -> None:
    _microphone(call).muted = muted  # type: ignore[attr-defined]


def _press(call: Call, button: str) -> asyncio.Task[object]:
    return asyncio.ensure_future(call.sup.capability(button, call.sup.machine.ctx.epoch))


async def _ended(call: Call) -> None:
    await until(lambda: call.sup.machine.ended, 12)
    assert call.sup.machine.ctx.end_reason == "floor_unverifiable"


# --- muted is not silent while the microphone may be on -----------------------------------------


@pytest.mark.parametrize(
    ("change", "silent"),
    [
        (lambda call: None, False),
        (_mute, False),
        (lambda call: call.room.remote_participants[STAFF].track_publications.clear(), True),
        (lambda call: call.room.remote_participants.clear(), True),
    ],
    ids=["live", "muted", "no_microphone", "gone"],
)
async def test_while_the_grant_stands_only_no_microphone_or_gone_is_silent(
    server: SocketServer, change: Callable[[Call], None], silent: bool
) -> None:
    call = await _on_the_call(server)
    assert call.sup.may_publish(STAFF)
    change(call)
    assert call.sup._floor.silent(cc.ROLE_STAFF) is silent
    await call.close()


async def test_a_muted_microphone_is_silent_once_the_revoke_is_answered(
    server: SocketServer,
) -> None:
    call = await _on_the_call(server)
    _mute(call)
    await _press(call, cc.EVENT_CAP_HOLD)
    assert not call.sup.may_publish(STAFF)
    await until(lambda: call.sup.machine.ctx.verify == "none")
    assert call.state == "staff_hold"
    await call.close()


@pytest.mark.parametrize(
    ("button", "muted"),
    [
        (cc.EVENT_CAP_HOLD, True),
        (cc.EVENT_CAP_RETURN_TO_AI, True),
        (cc.EVENT_CAP_HOLD, False),
        (cc.EVENT_CAP_RETURN_TO_AI, False),
    ],
    ids=["hold_muted", "return_muted", "hold_live", "return_live"],
)
async def test_an_unanswered_revoke_and_removal_end_the_call_with_no_second_voice(
    server: SocketServer, button: str, muted: bool
) -> None:
    """The server applied nothing, so the person can unmute at any moment."""
    call = await _on_the_call(server)
    if muted:
        _mute(call)
    server.plan["UpdateParticipant"] = ["stall"]
    server.plan["RemoveParticipant"] = ["stall"]
    press = _press(call, button)
    await _ended(call)
    _mute(call, False)  # the voice is back: nobody else was given the call
    assert "ai.session_start" not in call.log and "ai.release_hold" not in call.log
    await press
    await call.close()


# --- the window counts from the start of the check ----------------------------------------------


async def test_an_unanswered_revoke_at_the_join_still_gives_staff_the_floor(
    server: SocketServer,
) -> None:
    call = Call(server)
    await call.escalated()
    await call.sup.staff_token_request(STAFF)
    server.plan["UpdateParticipant"] = ["stall", "ok"]
    call.sup.arm_timers()
    await call.sup.staff_joined(STAFF, "s1")
    await until(lambda: call.sup.machine.ctx.floor == cc.FLOOR_STAFF or call.sup.machine.ended)
    assert call.sup.machine.ctx.floor == cc.FLOOR_STAFF
    await call.close()


def _when_asked(server: SocketServer, method: str, then: Callable[[], None]) -> None:
    """Run ``then`` once the server has the request: it applied it, and the answer is lost."""
    server.plan[method] = ["stall", "ok"]

    async def watch() -> None:
        await until(lambda: method in server.methods()[seen:])
        then()

    seen = len(server.requests)
    _watching.add(asyncio.ensure_future(watch()))


_watching: set[asyncio.Task[None]] = set()


def _unpublished(call: Call) -> None:
    call.room.remote_participants[STAFF].track_publications.clear()


async def _held_after_the_check(call: Call, button: str) -> None:
    await _press(call, button)
    await until(lambda: call.sup.machine.ctx.verify == "none" or call.sup.machine.ended, 12)
    assert not call.sup.machine.ended, call.sup.machine.ctx.end_reason
    assert call.state == "staff_hold"


async def test_hold_goes_on_when_the_answer_of_an_applied_revoke_is_lost(
    server: SocketServer,
) -> None:
    call = await _on_the_call(server)
    _when_asked(server, "UpdateParticipant", lambda: _unpublished(call))
    await _held_after_the_check(call, cc.EVENT_CAP_HOLD)
    await call.close()


async def test_hold_goes_on_when_the_mute_is_unanswered(server: SocketServer) -> None:
    """The revoke is answered; the worker's list drops the track while the mute waits."""
    call = await _on_the_call(server)
    _when_asked(server, "MutePublishedTrack", lambda: _unpublished(call))
    await _held_after_the_check(call, cc.EVENT_CAP_HOLD)
    await call.close()


async def test_return_to_ai_goes_on_when_the_answer_of_an_applied_removal_is_lost(
    server: SocketServer,
) -> None:
    call = await _on_the_call(server)
    _when_asked(server, "RemoveParticipant", call.room.remote_participants.clear)
    await _press(call, cc.EVENT_CAP_RETURN_TO_AI)
    await until(lambda: call.state == cc.STATE_AI_ACTIVE or call.sup.machine.ended, 12)
    assert call.state == cc.STATE_AI_ACTIVE, call.sup.machine.ctx.end_reason
    await call.close()


async def test_the_mute_has_one_short_limit_for_all_tracks(server: SocketServer) -> None:
    call = await _on_the_call(server)
    tracks = call.room.remote_participants[STAFF].track_publications
    tracks["TR_second"] = tracks[f"TR_{STAFF}"]
    server.plan["MutePublishedTrack"] = ["stall"]
    loop = asyncio.get_running_loop()
    since = loop.time()
    await call.ports.floor.mute(STAFF)
    assert loop.time() - since < 0.9
    await call.close()


# --- what stays as it was: the moved timer is cancelled with its check --------------------------


async def test_resume_cancels_the_moved_timer_and_the_late_result(server: SocketServer) -> None:
    call = await _on_the_call(server)  # the track stays listed: the check is still running
    await _press(call, cc.EVENT_CAP_HOLD)
    assert cc.TIMER_FLOOR_VERIFY in call.sup.machine.ctx.timers
    await _press(call, cc.EVENT_CAP_RESUME)
    assert cc.TIMER_FLOOR_VERIFY not in call.sup.machine.ctx.timers
    _unpublished(call)  # the cancelled check now succeeds: its result is stale
    await asyncio.sleep(2.3)
    assert call.state == cc.STATE_TRANSFERRED and not call.sup.machine.ended
    await call.close()


# --- the bounds when nothing is answered --------------------------------------------------------


@pytest.mark.parametrize(
    ("button", "revoke", "at_most"),
    [
        (cc.EVENT_CAP_HOLD, "stall", 5.0),
        (cc.EVENT_CAP_HOLD, 1.9, 5.0),  # answered just in time: then the mute and the check
        (cc.EVENT_CAP_RETURN_TO_AI, "stall", 7.0),
        (cc.EVENT_CAP_RETURN_TO_AI, 1.9, 7.0),
    ],
    ids=["hold", "hold_slow_revoke", "return", "return_slow_revoke"],
)
async def test_the_call_ends_within_the_bound_when_nothing_is_answered(
    server: SocketServer, button: str, revoke: str | float, at_most: float
) -> None:
    """The caller may hear the staff member for this long (README (xv))."""
    call = await _on_the_call(server)
    for method in (
        "MutePublishedTrack",
        "RemoveParticipant",
        "UpdateRoomMetadata",
        "DeleteRoom",
    ):
        server.plan[method] = ["stall"]
    server.plan["UpdateParticipant"] = [revoke]
    loop = asyncio.get_running_loop()
    since = loop.time()
    press = _press(call, button)
    await _ended(call)
    took = loop.time() - since
    print(f"bound {button} revoke={revoke}: {took:.2f}s")
    assert took <= at_most
    await press
    await call.close()


def test_a_timer_that_is_not_armed_is_not_started_by_a_restart() -> None:
    machine = CallStateMachine()
    machine.restart_timer(cc.TIMER_FLOOR_VERIFY, 1_000)
    assert cc.TIMER_FLOOR_VERIFY not in machine.ctx.timers


# --- the worker's connection is down: its list is a cache ---------------------------------------


@pytest.mark.parametrize("muted", [False, True], ids=["live", "muted"])
async def test_a_late_removal_answered_while_the_worker_is_away_lets_the_ai_back(
    server: SocketServer, muted: bool
) -> None:
    """Revoke and first removal fail; the adapter's next try is answered inside the check."""
    call = await _on_the_call(server)
    _mute(call, muted)
    call.room.connection_state = rtc.ConnectionState.CONN_RECONNECTING  # type: ignore[attr-defined]
    server.down(0.3)
    await _press(call, cc.EVENT_CAP_RETURN_TO_AI)
    await until(lambda: call.state == cc.STATE_AI_ACTIVE or call.sup.machine.ended, 12)
    assert call.state == cc.STATE_AI_ACTIVE, call.sup.machine.ctx.end_reason
    await call.close()


async def test_a_cached_list_with_nothing_answered_does_not_show_them_gone(
    server: SocketServer,
) -> None:
    call = await _on_the_call(server)
    call.room.connection_state = rtc.ConnectionState.CONN_RECONNECTING  # type: ignore[attr-defined]
    assert call.sup.may_publish(STAFF)
    assert not call.ports.floor.microphone_gone(STAFF)
    await call.close()


@pytest.mark.parametrize("method", ["RemoveParticipant", "UpdateParticipant"])
async def test_requests_sent_and_not_answered_while_the_worker_is_away_end_the_call(
    server: SocketServer, method: str
) -> None:
    call = await _on_the_call(server)
    call.room.connection_state = rtc.ConnectionState.CONN_RECONNECTING  # type: ignore[attr-defined]
    server.plan["UpdateParticipant"] = ["stall"]
    server.plan["RemoveParticipant"] = ["stall"]
    press = _press(call, cc.EVENT_CAP_RETURN_TO_AI)
    await until(lambda: method in server.methods()[-2:])  # it is on its way
    await _ended(call)
    assert "ai.session_start" not in call.log
    await press
    await call.close()


@pytest.mark.parametrize("then", ["nothing", "grant", "new_connection"])
async def test_only_a_confirmed_deny_of_this_connection_after_the_last_grant_counts(
    server: SocketServer, then: str
) -> None:
    call = await _on_the_call(server)
    call.room.connection_state = rtc.ConnectionState.CONN_RECONNECTING  # type: ignore[attr-defined]
    await call.ports.floor.set_permission(STAFF, permission_for("staff", publishing=False))
    if then == "grant":
        await call.ports.floor.set_permission(STAFF, permission_for("staff", publishing=True))
    elif then == "new_connection":
        call.ports.floor.forget(STAFF)  # what the join of a new connection does
    assert call.ports.floor.microphone_gone(STAFF) is (then == "nothing")
    await call.close()


async def test_a_removal_answered_after_a_new_connection_joined_does_not_count(
    server: SocketServer,
) -> None:
    call = await _on_the_call(server)
    call.room.connection_state = rtc.ConnectionState.CONN_RECONNECTING  # type: ignore[attr-defined]
    server.plan["RemoveParticipant"] = [0.3]
    removal = asyncio.ensure_future(call.ports.remove_participant(STAFF, 0))
    await until(lambda: "RemoveParticipant" in server.methods())
    call.ports.floor.forget(STAFF)
    await removal
    assert not call.ports.floor.microphone_gone(STAFF)
    await call.close()
