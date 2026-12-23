"""The keep-alive stops when the held session's close begins (S1-4c F2, P-329). Its own file, so
that it does not touch tests/test_keepalive.py."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from livekit import rtc

from receptionist.keepalive import SilenceKeepalive
from tests.test_keepalive import VirtualClock, until


async def test_the_keepalive_stops_when_the_held_sessions_close_begins_even_if_it_hangs() -> None:
    """P-329: the supervisor takes the adopted session away before it closes it, so the keep-alive
    stops then. A close that hangs never fires the close event that used to stop it."""
    from receptionist.call_wiring import CurrentSession, silence_while_held

    clock = VirtualClock()
    pushes: list[float] = []

    def push_audio(frame: rtc.AudioFrame) -> None:
        pushes.append(clock.now)

    holder: dict[str, Any] = {
        "session": SimpleNamespace(
            current_agent=SimpleNamespace(
                realtime_llm_session=SimpleNamespace(push_audio=push_audio)
            )
        )
    }
    current = CurrentSession(lambda: holder["session"])
    keepalive = SilenceKeepalive(sleep=clock.sleep)
    keepalive.start(silence_while_held(current, push_audio, keepalive))
    await until(lambda: len(pushes) >= 2)
    holder["session"] = None  # the close begins: no session is adopted any more
    await until(lambda: not keepalive.running)
    sent = len(pushes)
    await asyncio.sleep(0)
    assert len(pushes) == sent  # no silent frame goes to the closing session
    await keepalive.aclose()
