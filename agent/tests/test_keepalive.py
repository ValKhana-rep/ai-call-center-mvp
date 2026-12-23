"""S1-4b (e): the silence keepalive for the Gemini Live socket (120 s inactivity limit).

Hermetic: the sleep is injected, so the test drives the clock. Each sleep advances a virtual
clock by its duration and yields once; the frames carry the virtual time they were pushed."""

from __future__ import annotations

import asyncio
import inspect
import itertools
from collections.abc import Callable, Iterator
from typing import Any, cast

import pytest
from livekit import rtc
from livekit.agents.utils.audio import AudioByteStream
from livekit.plugins.google.realtime import realtime_api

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


def test_a_silence_frame_is_fifty_milliseconds_of_16_khz_mono_silence() -> None:
    frame = silence_frame()
    assert frame.sample_rate == 16000 and INPUT_SAMPLE_RATE == 16000
    assert frame.num_channels == 1
    assert frame.samples_per_channel == 800  # 50 ms at 16 kHz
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


# The plugin sends audio in full chunks only, so a push counts only when a chunk leaves.

PLUGIN_CHUNK_SAMPLES = realtime_api.INPUT_AUDIO_SAMPLE_RATE // 20  # 50 ms, as the plugin sets it


class PluginAudioInput:
    """The pinned plugin's own ``push_audio`` over the SDK's real ``AudioByteStream``. Only the
    socket is replaced: ``sent`` holds what would be sent to the Live API."""

    def __init__(self) -> None:
        self._input_resampler: rtc.AudioResampler | None = None
        self._bstream = AudioByteStream(
            realtime_api.INPUT_AUDIO_SAMPLE_RATE,
            realtime_api.INPUT_AUDIO_CHANNELS,
            samples_per_channel=PLUGIN_CHUNK_SAMPLES,
        )
        self.sent: list[Any] = []

    def _resample_audio(self, frame: rtc.AudioFrame) -> Iterator[rtc.AudioFrame]:
        return realtime_api.RealtimeSession._resample_audio(cast(Any, self), frame)

    def _send_client_event(self, event: Any) -> None:
        self.sent.append(event)

    def push_audio(self, frame: rtc.AudioFrame) -> None:
        realtime_api.RealtimeSession.push_audio(cast(Any, self), frame)


def caller_audio(milliseconds: int, sample_rate: int = INPUT_SAMPLE_RATE) -> rtc.AudioFrame:
    samples = sample_rate * milliseconds // 1000
    return rtc.AudioFrame(b"\x01\x00" * samples, sample_rate, 1, samples)


def test_the_plugin_still_sends_fifty_millisecond_chunks() -> None:
    source = inspect.getsource(realtime_api.RealtimeSession.__init__)
    assert "samples_per_channel=INPUT_AUDIO_SAMPLE_RATE // 20" in source


@pytest.mark.parametrize("left_over_ms", [0, 1, 10, 20, 30, 40, 49])
async def test_every_push_makes_one_chunk_leave_whatever_the_caller_left_in_the_buffer(
    left_over_ms: int,
) -> None:
    plugin = PluginAudioInput()
    if left_over_ms:
        plugin.push_audio(caller_audio(left_over_ms))
    assert plugin.sent == []  # less than one chunk: the caller's last audio is still buffered
    clock = VirtualClock()
    pushes: list[tuple[float, int]] = []

    def push(frame: rtc.AudioFrame) -> None:
        before = len(plugin.sent)
        plugin.push_audio(frame)
        pushes.append((clock.now, len(plugin.sent) - before))

    keepalive = SilenceKeepalive(sleep=clock.sleep)
    keepalive.start(push)
    await until(lambda: len(pushes) >= 12)
    await keepalive.aclose()
    assert [chunks for _, chunks in pushes] == [1] * len(pushes)
    sent_at = [0.0, *(at for at, chunks in pushes if chunks)]
    gaps = [later - earlier for earlier, later in itertools.pairwise(sent_at)]
    assert max(gaps) == KEEPALIVE_INTERVAL_S


def test_a_push_also_sends_after_caller_audio_at_another_sample_rate() -> None:
    plugin = PluginAudioInput()
    plugin.push_audio(caller_audio(10, sample_rate=24000))  # the plugin's resampler is in use
    for _ in range(3):
        before = len(plugin.sent)
        plugin.push_audio(silence_frame())
        assert len(plugin.sent) == before + 1
