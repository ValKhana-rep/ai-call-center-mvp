"""The worker loses its room (A4): the real entrypoint hears ``disconnected`` and ends the call."""

from __future__ import annotations

import asyncio

import pytest
from livekit import rtc

from receptionist import call_contract as cc
from tests.test_s14c_f1_first_start import Entry
from tests.test_s14c_f1_round4 import _until

REASON = rtc.DisconnectReason.Value("SIGNAL_CLOSE")


async def _lose_the_room(call: Entry) -> None:
    call.room.emit("disconnected", REASON)


async def test_a_lost_room_ends_the_call_and_deletes_the_room_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call = Entry(monkeypatch, "started", present=True)
    task = call.start()
    await _until(lambda: hasattr(call, "sup") and call.sup.ai_session is not None, timeout=5)
    # The entrypoint's own listener, on the SDK's real emitter.
    room = rtc.Room()
    room.on("disconnected", call.room.listeners["disconnected"][0])
    room.emit("disconnected", REASON)
    await call.finished(task)
    await call.shut_down()
    assert call.ends == ["C17"] and call.reason == "provider_error"
    assert call.effects.count("frappe.call_log_end") == 1 and call.runtime.ends == 1
    assert call.api.room.delete_room.await_count == 1  # the later deletions send nothing


async def test_a_room_lost_before_the_caller_joins_ends_at_t07(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call = Entry(monkeypatch, "started", present=False)
    task = call.start()
    await _until(lambda: hasattr(call, "sup") and call.sup.ai_session is not None, timeout=5)
    await _lose_the_room(call)
    await call.finished(task)
    await call.shut_down()
    assert call.ends == ["T07"] and call.reason == "provider_error"
    assert "frappe.call_log_end" not in call.effects
    assert call.api.room.delete_room.await_count == 1


async def test_a_failed_deletion_stops_no_write_and_the_shutdown_tries_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call = Entry(monkeypatch, "started", present=True)
    call.api.room.delete_room.side_effect = [TimeoutError(), TimeoutError(), None, None, None]
    task = call.start()
    await _until(lambda: hasattr(call, "sup") and call.sup.ai_session is not None, timeout=5)
    await _lose_the_room(call)
    await call.finished(task)
    await call.shut_down()
    assert call.effects.count("frappe.call_log_end") == 1 and call.runtime.ends == 1
    assert call.api.room.delete_room.await_count >= 3


async def test_the_disconnect_of_our_own_deletion_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call = Entry(monkeypatch, "started", present=True)
    task = call.start()
    await _until(lambda: hasattr(call, "sup") and call.sup.ai_session is not None, timeout=5)
    call.room.leave()
    await _until(lambda: call.sup.machine.ended)
    await _lose_the_room(call)
    await call.finished(task)
    await call.shut_down()
    assert call.ends == ["C10"] and call.reason == "guest_hangup"


async def test_a_shutdown_with_no_end_deletes_the_room(monkeypatch: pytest.MonkeyPatch) -> None:
    call = Entry(monkeypatch, "started", present=True)
    task = call.start()
    await _until(lambda: hasattr(call, "sup") and call.sup.ai_session is not None, timeout=5)
    assert call.sup.machine.state == cc.STATE_AI_ACTIVE
    await call.shut_down()
    assert call.api.room.delete_room.await_count == 1
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_the_entrypoint_starts_the_hard_end_when_the_connection_goes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call = Entry(monkeypatch, "started", present=True)
    task = call.start()
    await _until(lambda: hasattr(call, "sup") and call.sup.ai_session is not None, timeout=5)
    call.room.emit("connection_state_changed", rtc.ConnectionState.CONN_RECONNECTING)
    assert len(call.sup._away) == 1
    call.room.emit("connection_state_changed", rtc.ConnectionState.CONN_CONNECTED)
    assert not call.sup._away
    await call.shut_down()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("own", ["CLIENT_INITIATED", "AGENT_ERROR"])
async def test_the_sdks_own_disconnect_is_no_lost_room(
    monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    call = Entry(monkeypatch, "started", present=True)
    task = call.start()
    await _until(lambda: hasattr(call, "sup") and call.sup.ai_session is not None, timeout=5)
    call.room.emit("disconnected", rtc.DisconnectReason.Value(own))
    await asyncio.sleep(0.05)
    assert not call.sup.machine.ended and call.sup.end_reason is None
    await call.shut_down()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_a_stalled_deletion_of_a_lost_room_costs_the_writes_no_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B2: C17 deletes before its final writes; a lost room's deletion is not waited for."""
    call = Entry(monkeypatch, "started", present=True)
    stalled = True

    async def delete(*_args: object, **_kwargs: object) -> None:
        if stalled:
            await asyncio.Event().wait()

    call.api.room.delete_room.side_effect = delete
    task = call.start()
    await _until(lambda: hasattr(call, "sup") and call.sup.ai_session is not None, timeout=5)
    await _lose_the_room(call)
    await _until(lambda: "frappe.call_log_end" in call.effects, timeout=2)
    stalled = False
    await call.finished(task)
    await call.shut_down()
    assert call.ends == ["C17"] and call.runtime.ends == 1
    assert call.api.room.delete_room.await_count >= 2  # the shutdown confirms the deletion
