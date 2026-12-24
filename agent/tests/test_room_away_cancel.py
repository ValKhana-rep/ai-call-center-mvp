"""The connection comes back while the call that the 60 s limit ended is still running its end
effects: the end must go on to its finalization."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from livekit import rtc

from receptionist import supervisor
from tests.test_s14c_f1_first_start import Entry, _Frappe
from tests.test_s14c_f1_round4 import _until


@pytest.mark.parametrize("stalled", ["delete_room", "ai_close"])
async def test_a_reconnect_does_not_cut_off_the_end_the_hard_limit_began(
    monkeypatch: pytest.MonkeyPatch, stalled: str
) -> None:
    monkeypatch.setattr(supervisor, "ROOM_AWAY_LIMIT_MS", 50)
    call = Entry(monkeypatch, "started", present=True)
    entered, release = asyncio.Event(), asyncio.Event()

    async def stall(*_args: Any, **_kwargs: Any) -> None:
        entered.set()
        await release.wait()

    if stalled == "delete_room":
        call.api.room.delete_room.side_effect = stall
    task = call.start()
    await _until(lambda: hasattr(call, "sup") and call.sup.ai_session is not None, timeout=5)
    if stalled == "ai_close":
        monkeypatch.setattr(call.sup._ports, "unpublish_ai_audio", stall)

    # The entrypoint's own listener, as the SDK calls it.
    call.room.emit("connection_state_changed", rtc.ConnectionState.CONN_RECONNECTING)
    await asyncio.wait_for(entered.wait(), 5)
    assert call.sup.machine.ended and call.ends == ["C17"]
    call.room.emit("connection_state_changed", rtc.ConnectionState.CONN_CONNECTED)
    await asyncio.sleep(0.05)
    release.set()
    try:
        await _until(call.sup.done.is_set, timeout=5)
    finally:
        if not call.sup.done.is_set():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    await call.finished(task)
    assert call.effects.count("frappe.call_log_end") == 1 and call.runtime.ends == 1
    await call.shut_down()


async def _started(monkeypatch: pytest.MonkeyPatch) -> tuple[Entry, asyncio.Task[None]]:
    call = Entry(monkeypatch, "started", present=True)
    task = call.start()
    await _until(lambda: hasattr(call, "sup") and call.sup.ai_session is not None, timeout=5)
    return call, task


def _connection(call: Entry, *, up: bool) -> None:
    state = "CONN_CONNECTED" if up else "CONN_RECONNECTING"
    call.room.emit("connection_state_changed", getattr(rtc.ConnectionState, state))


async def _ended_as_lost_once(call: Entry, task: asyncio.Task[None]) -> None:
    await _until(call.sup.done.is_set, timeout=5)
    await call.finished(task)
    await call.shut_down()
    assert call.ends == ["C17"] and call.sup.end_reason == "provider_error"
    assert call.effects.count("frappe.call_log_end") == 1 and call.runtime.ends == 1
    assert len(call.binder.settled) == 1 and not call.sup._away


@pytest.mark.parametrize("busy_with", ["the_lock", "a_due_timer"])
@pytest.mark.parametrize("then", ["a_reconnect", "a_second_loss"])
async def test_once_the_limit_has_expired_the_call_ends(
    monkeypatch: pytest.MonkeyPatch, busy_with: str, then: str
) -> None:
    """The limit has expired and the end has not been applied yet (P-375): nothing takes it back."""
    monkeypatch.setattr(supervisor, "ROOM_AWAY_LIMIT_MS", 50)
    call, task = await _started(monkeypatch)
    release = asyncio.Event()
    if busy_with == "the_lock":
        await call.sup._lock.acquire()  # another step is running
    else:
        advance = call.sup._advance_timers

        async def slow_timer(now: int) -> None:  # what fell due runs ahead of room.lost
            await release.wait()
            await advance(now)

        monkeypatch.setattr(call.sup, "_advance_timers", slow_timer)

    _connection(call, up=False)
    await _until(lambda: call.sup.end_reason == "provider_error")  # expired
    _connection(call, up=True)
    if then == "a_second_loss":
        _connection(call, up=False)
    await asyncio.sleep(0.01)
    release.set()
    if busy_with == "the_lock":
        call.sup._lock.release()
    await _ended_as_lost_once(call, task)


@pytest.mark.parametrize("stalled", ["delete_room", "ai_close"])
async def test_a_second_loss_during_the_end_effects_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, stalled: str
) -> None:
    monkeypatch.setattr(supervisor, "ROOM_AWAY_LIMIT_MS", 50)
    call, task = await _started(monkeypatch)
    entered, release = asyncio.Event(), asyncio.Event()

    async def stall(*_args: Any, **_kwargs: Any) -> None:
        entered.set()
        await release.wait()

    if stalled == "delete_room":
        call.api.room.delete_room.side_effect = stall
    else:
        monkeypatch.setattr(call.sup._ports, "unpublish_ai_audio", stall)
    _connection(call, up=False)
    await asyncio.wait_for(entered.wait(), 5)
    _connection(call, up=False)
    await asyncio.sleep(0.1)  # longer than the limit
    release.set()
    await _ended_as_lost_once(call, task)


async def test_a_reconnect_just_before_the_limit_lets_the_call_go_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(supervisor, "ROOM_AWAY_LIMIT_MS", 200)
    call, task = await _started(monkeypatch)
    _connection(call, up=False)
    await asyncio.sleep(0.1)
    _connection(call, up=True)
    await asyncio.sleep(0.2)
    assert not call.sup.machine.ended and call.sup.end_reason is None
    await call.shut_down()  # the planned shutdown is no lost room
    assert call.sup.end_reason is None and call.ends == []
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("stalled", ["delete_room", "ai_close"])
async def test_a_shutdown_during_the_end_effects_still_settles_records_and_deletes(
    monkeypatch: pytest.MonkeyPatch, stalled: str
) -> None:
    """The shutdown does cancel the task: ``CallShutdown`` then does what was left, once."""
    monkeypatch.setattr(supervisor, "ROOM_AWAY_LIMIT_MS", 50)
    methods: list[str] = []

    async def frappe(_self: Any, method: str, *_args: Any, **_kwargs: Any) -> Any:
        methods.append(method)
        return SimpleNamespace(succeeded=True, data={}, code=None, status="committed")

    monkeypatch.setattr(_Frappe, "call", frappe)
    call, task = await _started(monkeypatch)
    entered = asyncio.Event()
    deleted: list[bool] = []

    async def delete(*_args: Any, **_kwargs: Any) -> None:
        if stalled == "delete_room" and not entered.is_set():
            entered.set()
            await asyncio.Event().wait()
        deleted.append(True)

    async def unpublish() -> None:
        if not entered.is_set():
            entered.set()
            await asyncio.Event().wait()

    call.api.room.delete_room.side_effect = delete
    if stalled == "ai_close":
        monkeypatch.setattr(call.sup._ports, "unpublish_ai_audio", unpublish)
    _connection(call, up=False)
    await asyncio.wait_for(entered.wait(), 5)
    await asyncio.wait_for(call.shut_down(), 10)
    await call.finished(task)
    assert call.ends == ["C17"] and call.sup.end_reason == "provider_error"
    assert deleted == [True]
    assert sum(m.endswith("end_call_log") for m in methods) == 1, methods
    assert call.runtime.ends == 1 and len(call.binder.settled) == 1
