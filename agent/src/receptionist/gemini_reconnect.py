"""P-441: a failed Gemini Live reconnect (go-away, dropped socket) is tried again."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any

from google.genai import errors as genai_errors
from livekit.plugins.google.realtime import realtime_api
from websockets import exceptions as ws_errors

logger = logging.getLogger(__name__)

# The whole reconnect, from its first try. Under the spend guard's 10 s usage wait, which can
# start when the cut answer ends: that must not come first.
RECONNECT_DEADLINE_S = 9.0
TRY_LIMIT_S = 4.0  # one try: the socket and Gemini's first answer
PAUSES_S = (0.2, 0.8)  # between tries, so at most three

_RETRY_CODES = (1006, 1011, 1012, 1013)  # websocket close codes
_NEVER = ("quota", "billing", "api key", "api_key")  # in any error's text: ends at once
_closing: set[asyncio.Task[Any]] = set()


def _retryable(exc: Exception) -> bool:
    body = exc.response.body if isinstance(exc, ws_errors.InvalidStatus) else None
    text = f"{exc} {(body or b'').decode(errors='replace')}".lower()  # str() has no body
    if any(word in text for word in _NEVER):
        return False
    if isinstance(exc, ws_errors.InvalidStatus):
        return exc.response.status_code >= 500
    if isinstance(exc, genai_errors.APIError):
        return exc.code in _RETRY_CODES
    if isinstance(exc, ws_errors.ConnectionClosed):
        return (exc.rcvd.code if exc.rcvd else 1006) in _RETRY_CODES
    cut = isinstance(exc, ws_errors.InvalidMessage) and isinstance(exc.__cause__, EOFError)
    return cut or isinstance(exc, (OSError, TimeoutError))  # cut: closed in the handshake


def _drop(entering: asyncio.Task[Any], connection: Any) -> None:
    """Give a try up: cancel it, and close it if it connects all the same. Not awaited, so
    neither a hang-up nor the deadline waits for a closing handshake."""

    def close_late(task: asyncio.Task[Any]) -> None:
        if not task.cancelled() and task.exception() is None:
            closing = asyncio.ensure_future(connection.__aexit__(None, None, None))
            _closing.add(closing)
            closing.add_done_callback(_closing.discard)
            # Retrieved, so asyncio never logs the provider's text of a failed close.
            closing.add_done_callback(lambda done: done.cancelled() or done.exception())

    entering.cancel()
    entering.add_done_callback(close_late)


async def _reconnect(connect: Any, stopped: asyncio.Event, **kwargs: Any) -> tuple[Any, Any]:
    loop = asyncio.get_running_loop()
    end = loop.time() + RECONNECT_DEADLINE_S
    number = 0
    while True:
        if stopped.is_set():  # no try, and no error: parked until the plugin's close cancels it
            await loop.create_future()
        number += 1
        connection = connect(**kwargs)
        entering = asyncio.ensure_future(connection.__aenter__())
        limit = max(min(TRY_LIMIT_S, end - loop.time()), 0)
        stopping = asyncio.ensure_future(stopped.wait())
        either = {entering, stopping}
        try:
            await asyncio.wait(either, timeout=limit, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            _drop(entering, connection)
            raise
        finally:
            stopping.cancel()
        if stopped.is_set():
            _drop(entering, connection)
            continue
        try:
            if not entering.done():
                _drop(entering, connection)
                raise TimeoutError("Gemini Live reconnect try timed out")
            session = entering.result()
        except Exception as exc:
            logger.warning("call audit gemini.reconnect_failed:%d:%s", number, type(exc).__name__)
            if number > len(PAUSES_S) or not _retryable(exc):
                raise
            if loop.time() + PAUSES_S[number - 1] >= end:
                raise
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stopped.wait(), PAUSES_S[number - 1])
        else:
            logger.info("call audit gemini.reconnected:%d", number)
            return connection, session


# Remove this when the plugin retries a failed reconnect by itself (1.8.12 realtime_api.py:1271
# ends the session whatever max_retry says).
class ReconnectingSession(realtime_api.RealtimeSession):
    """The plugin's session; only its connect call is replaced, and only for reconnects."""

    def __init__(self, model: ReconnectingRealtimeModel) -> None:
        super().__init__(model)  # its main task has not run yet
        live = self._client.aio.live
        connect = live.connect
        connected = False

        @contextlib.asynccontextmanager
        async def retrying(**kwargs: Any) -> AsyncIterator[Any]:
            nonlocal connected
            if connected:
                connection, session = await _reconnect(connect, model.stopped, **kwargs)
            else:  # the call's first connect is the plugin's alone
                connection = connect(**kwargs)
                session = await connection.__aenter__()
                connected = True
            async with contextlib.AsyncExitStack() as stack:
                stack.push_async_exit(connection)
                yield session

        live.connect = retrying  # type: ignore[method-assign]


class ReconnectingRealtimeModel(realtime_api.RealtimeModel):
    """One per AI session, so a stop never reaches a newer one."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.stopped = asyncio.Event()

    def stop_retrying(self) -> None:
        """Final: our AI session is being closed or given up. An open connection is untouched."""
        self.stopped.set()

    def session(self, *, turn_detection_disabled: bool = False) -> ReconnectingSession:
        session = ReconnectingSession(self)
        self._sessions.add(session)
        return session
