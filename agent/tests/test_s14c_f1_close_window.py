"""S1-4c F1 (review round 2, P4): the two close windows. The output stays on until the silence
window. Past it (AI_SILENCE_AFTER_MS) the input and output are silenced and the state machine goes
on while the close runs in its tracked task. Only a close still open at the limit
(AI_CLOSE_LIMIT_MS, in total) counts as missing. The windows are scaled down in these tests; the
constants themselves are pinned at the end."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from receptionist import call_contract as cc
from receptionist.call_state import CallStateSettings
from receptionist.supervisor import AI_CLOSE_LIMIT_MS, AI_SILENCE_AFTER_MS, CallSupervisor
from tests.test_s14c_f1_endings import LogSession, Model, Ports, reach
from tests.test_supervisor import CALL_KEY, GUEST, settle

SILENCE_MS = 150
LIMIT_MS = 400


class WindowSession:
    """An AI session whose close takes ``close_after`` seconds (never, when None)."""

    def __init__(self, log: list[str], close_after: float | None, *, silence_error: bool = False):
        self._log = log
        self._close_after = close_after
        self._silence_error = silence_error
        self._gate = asyncio.Event()

    def silence(self) -> None:
        self._log.append("silence")
        if self._silence_error:
            raise RuntimeError("no audio switch")

    async def aclose(self) -> None:
        if self._close_after is None:
            await self._gate.wait()
        else:
            await asyncio.sleep(self._close_after)
        self._log.append("session.close")


def _window_supervisor(ports: Ports, charged: list[object]) -> CallSupervisor:
    return CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping({}),
        close_limit_ms=LIMIT_MS,
        silence_after_ms=SILENCE_MS,
        on_close_timeout=charged.append,
    )


async def test_a_close_inside_the_silence_window_is_normal_and_not_muted() -> None:
    ports = Ports()
    charged: list[object] = []
    sup = _window_supervisor(ports, charged)
    session = WindowSession(ports.log, close_after=0.02)
    await sup._close_bounded(session)
    assert ports.log == ["session.close"]  # no silence, and the output is not muted either
    assert charged == []
    assert "ai.close_timeout" not in ports.audits


async def test_a_close_between_the_windows_is_silenced_and_measured_normally() -> None:
    ports = Ports()
    charged: list[object] = []
    sup = _window_supervisor(ports, charged)
    session = WindowSession(ports.log, close_after=0.25)  # after 150 ms, before 400 ms
    loop = asyncio.get_running_loop()
    started = loop.time()
    await sup._close_bounded(session)
    assert loop.time() - started < 0.24  # the state machine goes on at the silence window
    assert ports.log == ["silence"]
    await asyncio.sleep(0.3)
    assert ports.log == ["silence", "session.close"]
    assert charged == []  # measured normally: no missing usage
    assert "ai.close_timeout" not in ports.audits


async def test_a_close_still_open_at_the_limit_counts_as_missing_once() -> None:
    ports = Ports()
    charged: list[object] = []
    sup = _window_supervisor(ports, charged)
    session = WindowSession(ports.log, close_after=None)  # never closes
    await sup._close_bounded(session)
    assert ports.log == ["silence"]
    await asyncio.sleep(LIMIT_MS / 1000 + 0.15)
    assert charged == [session]
    assert ports.audits.count("ai.close_timeout") == 1


async def test_a_shutdown_cancelling_the_wait_records_the_session_as_missing() -> None:
    ports = Ports()
    charged: list[object] = []
    sup = _window_supervisor(ports, charged)
    session = WindowSession(ports.log, close_after=None)
    waiting = asyncio.ensure_future(sup._close_bounded(session))
    await asyncio.sleep(0.02)
    waiting.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await waiting
    assert charged == [session]
    assert "ai.close_timeout" in ports.audits


async def test_the_lock_is_released_at_the_silence_window_not_at_the_limit() -> None:
    ports = Ports()
    charged: list[object] = []
    sup = _window_supervisor(ports, charged)
    session = WindowSession(ports.log, close_after=0.3)
    loop = asyncio.get_running_loop()
    released: list[float] = []

    async def under_the_lock() -> None:
        async with sup._lock:  # the close runs under the supervisor's lock, as in a transition
            await sup._close_bounded(session)
        released.append(loop.time())

    started = loop.time()
    await under_the_lock()
    assert released[0] - started < 0.24  # 150 ms, not the 400 ms limit (or the 300 ms close)


async def test_a_failed_silencing_keeps_the_recovery_refused_until_the_close_ends() -> None:
    ports = Ports()
    charged: list[object] = []
    sup = _window_supervisor(ports, charged)
    session = WindowSession(ports.log, close_after=0.3, silence_error=True)
    await sup._close_bounded(session)
    assert sup._unsilenced == 1
    await asyncio.sleep(0.35)
    assert sup._unsilenced == 0


def test_the_silence_window_is_inside_the_limit_and_the_limit_is_eight_seconds() -> None:
    assert AI_CLOSE_LIMIT_MS == 8_000
    assert AI_SILENCE_AFTER_MS == 3_000  # covers the 2 s transcript wait of the SDK close
    assert AI_SILENCE_AFTER_MS < AI_CLOSE_LIMIT_MS


async def test_a_late_recovery_session_is_silenced_at_the_start_of_its_close() -> None:
    # Review round 3, polish 1: the late session has no goodbye to finish; its input and output go
    # off at once (not after the silence window), and its close still runs in the tracked task.
    ports = Ports()
    charged: list[object] = []
    sup = _window_supervisor(ports, charged)
    start_done = asyncio.Event()
    session = WindowSession(ports.log, close_after=None)

    async def slow_start() -> Any:
        await start_done.wait()
        ports.log.append("start")
        return session

    ports.start_ai_session = slow_start  # type: ignore[method-assign]
    await reach(sup, ports, "ai_recovery", Model(LogSession(ports.log)))
    await settle()
    await sup.submit(sup.event(cc.EVENT_SPEND_STOP))  # the call ends while the start is pending
    assert sup.machine.ended
    start_done.set()  # the start finishes after the end: it is discarded
    await asyncio.sleep(0.02)  # well inside the silence window of 150 ms
    after_start = ports.log[ports.log.index("start") + 1 :]
    assert after_start == ["silence"]  # silenced at the start of its close, before anything else
    assert "session.close" not in ports.log[ports.log.index("start") :]  # still running
    assert "recovery.late_session_closed" in ports.audits
