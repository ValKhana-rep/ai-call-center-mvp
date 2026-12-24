"""Worker client for the call lifecycle events (S1-10; docs/receptionist/contracts/events.md §3).

The worker records each Frappe-recorded event through ``calls.record_call_event`` on the call's
trusted runtime session. This module owns the queue and the retry rules only. The transport is
injected (``send``), so the client never names a credential, a header or a URL.

* One ``seq`` per event, per call, in emission order. A retry reuses the same ``seq`` and the
  same ``at``: the server records the first write and answers ``recorded: false`` to any replay
  (events.md §3, P7).
* :meth:`CallEventRecorder.flush` runs before ``end_session``: every queued event, ``call.ended``
  included, is sent (or given up on) first.
* One retry window per call (events.md §3): :data:`RETRY_WINDOW` (10 minutes) from the moment
  ``call.ended`` is recorded, or from the first flush when ``call.ended`` is never recorded. The
  window is shared by every event of the call. Past it, the events not yet recorded are given up
  unsent.
* A definitive refusal is not retried.
* A session-expiry refusal (``session_expired``) is terminal: that event is not retried, and no
  later event of the call is sent.
* A give-up is logged by event name only: never the payload, a timestamp value, or any identity.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from receptionist.booking import Clock, utc_now
from receptionist.contract import UNCERTAIN_STATUSES, CallOutcome

logger = logging.getLogger(__name__)

RECORD_METHOD: Final = "calls.record_call_event"
CALL_ENDED_EVENT: Final = "call.ended"
RETRY_WINDOW: Final = timedelta(minutes=10)
RETRY_DELAY_SECONDS: Final = 2.0
# A write refused because the AI Session ended or expired: terminal, never retried (events.md §3).
TERMINAL_CODES: Final = frozenset(
    {"session_expired", "ai_session_idle", "ai_session_expired", "ai_session_ended"}
)

Send = Callable[[Mapping[str, Any]], Awaitable[CallOutcome]]
Sleep = Callable[[float], Awaitable[None]]


@dataclass
class _Queued:
    event: str
    params: dict[str, Any]


class CallEventRecorder:
    """One call's lifecycle queue: seq numbers, ordered flush, one retry window, refusals."""

    def __init__(
        self,
        send: Send,
        *,
        clock: Clock = utc_now,
        sleep: Sleep = asyncio.sleep,
        retry_delay: float = RETRY_DELAY_SECONDS,
    ) -> None:
        self._send = send
        self._clock = clock
        self._sleep = sleep
        self._retry_delay = retry_delay
        self._seq = 0
        self._queue: deque[_Queued] = deque()
        self._session_gone = False
        self._deadline: datetime | None = None  # the one retry window of this call
        self.lost: list[str] = []  # event names only, in the order they were given up on

    @property
    def pending(self) -> int:
        return len(self._queue)

    def record(self, event: str, data: Mapping[str, Any], *, at: datetime | None = None) -> int:
        """Queue one event with the next ``seq`` and return that ``seq``. Nothing is sent here."""
        self._seq += 1
        moment = at if at is not None else self._clock()
        params: dict[str, Any] = {
            "event": event,
            "seq": self._seq,
            "at": moment.isoformat(),
            "data": dict(data),
        }
        if event == CALL_ENDED_EVENT and self._deadline is None:
            self._deadline = moment + RETRY_WINDOW
        self._queue.append(_Queued(event=event, params=params))
        return self._seq

    async def flush(self, *, once: bool = False) -> list[str]:
        """Send every queued event in ``seq`` order. Returns the names given up on by this flush.
        ``once`` (the shutdown): one send per event, and the first one that is not confirmed stays
        queued with all behind it."""
        given_up: list[str] = []
        if self._deadline is None:
            self._deadline = self._clock() + RETRY_WINDOW
        while self._queue:
            item = self._queue[0]  # removed only when its fate is known
            sent = False if self._session_gone else await self._deliver(item, once)
            if sent is None:
                break
            self._queue.popleft()
            if not sent:
                self.lost.append(item.event)
                given_up.append(item.event)
                logger.warning(
                    "call lifecycle event not recorded", extra={"event_name": item.event}
                )
        return given_up

    def _past_deadline(self) -> bool:
        return self._deadline is not None and self._clock() >= self._deadline

    async def _deliver(self, item: _Queued, once: bool) -> bool | None:
        """Send one event until recorded (True), refused for good, or the window closes (False).
        None: with ``once``, the one send was not confirmed."""
        while True:
            if self._past_deadline():
                return False  # the call's shared window is closed: the rest is given up unsent
            outcome: CallOutcome | None
            try:
                outcome = await self._send(item.params)
            except Exception:  # a transport fault: the write may or may not have landed
                outcome = None
            if outcome is not None and outcome.succeeded:
                return True
            if outcome is not None and outcome.code in TERMINAL_CODES:
                self._session_gone = True
                return False
            if outcome is not None and not (
                outcome.status in UNCERTAIN_STATUSES or outcome.retryable
            ):
                return False  # a definitive refusal: retrying the same write cannot help
            if once:
                return None
            await self._sleep(self._retry_delay)
