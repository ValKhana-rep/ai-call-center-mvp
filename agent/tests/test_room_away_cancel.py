"""The connection comes back while the call that the 60 s limit ended is still running its end
effects: the end must go on to its finalization."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from livekit import rtc

from receptionist import supervisor
from tests.test_s14c_f1_first_start import Entry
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
