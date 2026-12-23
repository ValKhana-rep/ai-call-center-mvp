"""S1-4b (e): the silence keepalive for the Gemini Live socket (120 s inactivity limit).

Hermetic: the sleep is injected, so the test drives the clock. Each sleep advances a virtual
clock by its duration and yields once; the frames carry the virtual time they were pushed."""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from livekit import rtc

from receptionist.keepalive import (
    INPUT_SAMPLE_RATE,
    KEEPALIVE_INTERVAL_S,
    SilenceKeepalive,
    silence_frame,
)

INACTIVITY_LIMIT_S = 120.0


class VirtualClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.pushes: list[tuple[float, str]] = []

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)

    def push_to(self, name: str) -> Callable[[rtc.AudioFrame], None]:
        def push(frame: rtc.AudioFrame) -> None:
            assert frame.sample_rate == INPUT_SAMPLE_RATE and frame.num_channels == 1
            self.pushes.append((self.now, name))

        return push

    def times(self, name: str | None = None) -> list[float]:
        return [t for t, n in self.pushes if name is None or n == name]


async def until(condition: Callable[[], bool], limit: int = 20_000) -> None:
    for _ in range(limit):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("the condition was never reached")


def test_a_silence_frame_is_ten_milliseconds_of_16_khz_mono_silence() -> None:
    frame = silence_frame()
    assert frame.sample_rate == 16000 and INPUT_SAMPLE_RATE == 16000
    assert frame.num_channels == 1
    assert frame.samples_per_channel == 160  # 10 ms at 16 kHz
    assert not any(frame.data)  # every sample is zero


def test_the_interval_leaves_a_wide_margin_under_the_inactivity_limit() -> None:
    assert KEEPALIVE_INTERVAL_S < INACTIVITY_LIMIT_S / 2


async def test_frames_arrive_at_the_interval_while_running() -> None:
    clock = VirtualClock()
    keepalive = SilenceKeepalive(sleep=clock.sleep)
    keepalive.start(clock.push_to("live"))
    assert keepalive.running
    await until(lambda: len(clock.times("live")) >= 6)
    times = clock.times("live")
    gaps = [later - earlier for earlier, later in itertools.pairwise(times)]
    assert times[0] == KEEPALIVE_INTERVAL_S
    assert gaps and all(gap == KEEPALIVE_INTERVAL_S for gap in gaps)
    assert max(gaps) < INACTIVITY_LIMIT_S
    await keepalive.aclose()


async def test_nothing_is_pushed_after_release() -> None:
    clock = VirtualClock()
    keepalive = SilenceKeepalive(sleep=clock.sleep)
    keepalive.start(clock.push_to("live"))
    await until(lambda: len(clock.times("live")) >= 2)
    keepalive.stop()
    assert not keepalive.running
    settled = len(clock.pushes)
    for _ in range(200):
        await asyncio.sleep(0)
    assert len(clock.pushes) == settled
    await keepalive.aclose()


async def test_the_gap_stays_under_the_limit_across_a_long_hold() -> None:
    clock = VirtualClock()
    keepalive = SilenceKeepalive(sleep=clock.sleep)
    keepalive.start(clock.push_to("live"))
    hold_seconds = 2 * 60 * 60  # two hours on hold: the frames keep the socket open
    await until(lambda: clock.now >= hold_seconds)
    keepalive.stop()
    times = [0.0, *clock.times("live")]
    gaps = [later - earlier for earlier, later in itertools.pairwise(times)]
    assert max(gaps) < INACTIVITY_LIMIT_S
    await keepalive.aclose()


async def test_a_new_start_replaces_the_timer_and_its_push_target() -> None:
    clock = VirtualClock()
    keepalive = SilenceKeepalive(sleep=clock.sleep)
    keepalive.start(clock.push_to("first"))
    await until(lambda: len(clock.times("first")) >= 1)
    keepalive.start(clock.push_to("second"))
    await until(lambda: len(clock.times("second")) >= 2)
    first_count = len(clock.times("first"))
    for _ in range(200):
        await asyncio.sleep(0)
    assert len(clock.times("first")) == first_count  # the old target gets nothing more
    await keepalive.aclose()


async def test_aclose_stops_a_running_timer_and_is_safe_to_repeat() -> None:
    clock = VirtualClock()
    keepalive = SilenceKeepalive(sleep=clock.sleep)
    await keepalive.aclose()  # never started: nothing to do
    keepalive.start(clock.push_to("live"))
    await keepalive.aclose()
    await keepalive.aclose()
    assert not keepalive.running


async def test_stop_without_a_start_is_a_no_op() -> None:
    keepalive = SilenceKeepalive(sleep=VirtualClock().sleep)
    keepalive.stop()
    assert not keepalive.running


@pytest.mark.parametrize("interval", [0.5, 20.0])
async def test_the_interval_is_configurable_for_tests(interval: float) -> None:
    clock = VirtualClock()
    keepalive = SilenceKeepalive(interval_s=interval, sleep=clock.sleep)
    keepalive.start(clock.push_to("live"))
    await until(lambda: len(clock.times("live")) >= 2)
    assert clock.times("live")[0] == interval
    await keepalive.aclose()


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
