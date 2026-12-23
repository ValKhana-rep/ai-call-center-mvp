"""The silence keepalive for the Gemini Live socket (S1-4b, item e).

The Live API closes a session with code 1008 after 120 seconds without client input, and sends no
GoAway first. While the caller is on hold the model session is still open, so this module sends a
silent 50 ms frame every ``KEEPALIVE_INTERVAL_S`` seconds to the session's ``push_audio``. The
caller starts it when the initial hold engages and stops it on release or when the session
closes. Nothing is sent while there is no model session (transferred, staff hold): the gap rule
applies only while a model session is open, and the interval leaves a wide margin below 120 s.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Final

from livekit import rtc

KEEPALIVE_INTERVAL_S: Final[float] = 20.0  # the gap between frames; the limit is 120 s
INPUT_SAMPLE_RATE: Final[int] = 16000  # the Gemini Live input format: 16 kHz, mono
# One full chunk of the plugin: livekit-plugins-google 1.8.12 sends 50 ms chunks only and keeps the
# rest (realtime_api.py:527, push_audio at :884), so a shorter frame could leave nothing sent.
SILENCE_FRAME_MS: Final[int] = 50
_SILENCE_SAMPLES: Final[int] = INPUT_SAMPLE_RATE * SILENCE_FRAME_MS // 1000  # 800 samples
_BYTES_PER_SAMPLE: Final[int] = 2  # 16-bit signed PCM


def silence_frame() -> rtc.AudioFrame:
    """One 50 ms frame of digital silence in the model's input format."""
    return rtc.AudioFrame(
        bytes(_SILENCE_SAMPLES * _BYTES_PER_SAMPLE),
        INPUT_SAMPLE_RATE,
        1,
        _SILENCE_SAMPLES,
    )


class SilenceKeepalive:
    """Pushes silence to one model session at a fixed interval until stopped.

    ``start`` always replaces an earlier timer, so a new model session gets its own push target.
    ``sleep`` is injectable so the tests can drive the clock; production uses ``asyncio.sleep``.
    """

    def __init__(
        self,
        *,
        interval_s: float = KEEPALIVE_INTERVAL_S,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._interval_s = interval_s
        self._sleep = sleep
        self._task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self, push: Callable[[rtc.AudioFrame], None]) -> None:
        """Begin pushing silence to ``push`` (the live session's ``push_audio``)."""
        self.stop()
        self._task = asyncio.get_running_loop().create_task(self._run(push))

    def stop(self) -> None:
        """Stop the timer. Safe to call when it is not running."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()

    async def aclose(self) -> None:
        task = self._task
        self.stop()
        if task is not None:
            with suppress(asyncio.CancelledError):
                await task

    async def _run(self, push: Callable[[rtc.AudioFrame], None]) -> None:
        while True:
            await self._sleep(self._interval_s)
            push(silence_frame())
