"""S1-4c G2: the window in which the callback details are not kept.

The window opens in code when line 1 or 1b is handed over (the runtime calls
:meth:`CallbackWindow.open` with ``callback_committed`` and ``verified``). It closes at the first
of the nine ends (:class:`End`). Each end closes it once; the first reason wins, and every close
is heard once by each listener (:meth:`CallbackWindow.add_close_listener`). There is ONE window
per call: a second ticket gets none. After a recovery (end 7) and before any send, the same
ticket may open it once more.

The time limits (90 s without a complete name and number, 3 min in total) are timers on an
injected scheduler. The clock is in epoch seconds, the same clock as the turn stamps. Condition
b: at a limit the window waits for the caller turn in progress to end, at most
:data:`BACKSTOP_S` seconds later.

Also pure: the overlap rule (:func:`overlaps`, :func:`turn_intervals`) and the reduction of each
run of overlapping turns to ONE marker (:func:`fold_markers`). A turn whose edges are unknown, or
whose neighbours' stamps are out of order, counts as overlapping, so it is dropped (unclear means
dropped).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum, auto
from typing import Final, Protocol

MARKER: Final = "[callback details not kept]"
LIMIT_NO_DETAILS_S: Final = 90.0
LIMIT_TOTAL_S: Final = 180.0
BACKSTOP_S: Final = 15.0


class End(Enum):
    """The nine ends of the window (PR-G2-LINES.md, "Closes at the first of these")."""

    SAVE_ANSWERED = auto()  # 1: saved, refused or unknown
    DECLINED = auto()  # 2
    GIVEN_UP = auto()  # 3: a 2nd wrong value, or a 3rd read-back
    ESCALATION = auto()  # 4: an escalation or transfer, staff joining, a hold
    URGENT = auto()  # 5: an urgent or safety matter
    VERIFIED = auto()  # 6: the caller became verified
    REPLACED = auto()  # 7: the AI session was replaced (recovery)
    CALL_END = auto()  # 8: the call ended
    TIME_LIMIT = auto()  # 9: 90 s without a complete name and number, or 3 min in total


@dataclass(frozen=True)
class Marker:
    """The one marker that stands for a run of overlapping turns. It carries no turn text."""

    text: str = MARKER


class Cancellable(Protocol):
    def cancel(self) -> None: ...


class Scheduler(Protocol):
    def call_later(self, delay: float, fn: Callable[[], None]) -> Cancellable: ...


def overlaps(
    start: float | None, end: float | None, open_at: float, close_at: float | None = None
) -> bool:
    """True when the turn [start, end] intersects the window [open_at, close_at) (strict edges, so a
    turn that only touches an edge is outside). An unknown edge counts as overlapping."""
    if start is None or end is None:
        return True
    if close_at is not None and not start < close_at:
        return False
    return end > open_at


def turn_intervals(
    stamps: Sequence[float | None], first_start: float | None, last_end: float | None
) -> list[tuple[float | None, float | None]]:
    """The interval of each turn, bounded by its neighbours' stamps on both sides.

    A turn's own stamp is a point inside its speech, not a proved edge: the realtime providers stamp
    a user turn when its reply starts, and an assistant turn when it starts speaking. So each turn's
    real span lies between the stamps of its neighbours: start = previous stamp (``first_start`` for
    the first turn), end = next stamp (``last_end`` for the last). A turn without its own stamp,
    with a missing neighbour stamp, or with neighbours out of order, gets ``(None, None)``: unclear,
    so it overlaps."""
    count = len(stamps)
    intervals: list[tuple[float | None, float | None]] = []
    for index, own in enumerate(stamps):
        if own is None:
            intervals.append((None, None))
            continue
        before = first_start if index == 0 else stamps[index - 1]
        after = last_end if index == count - 1 else stamps[index + 1]
        if (before is not None and before > own) or (after is not None and after < own):
            intervals.append((None, None))  # out of order: unclear
            continue
        start, end = before, after
        intervals.append((start, end))
    return intervals


def fold_markers[T](items: Sequence[T], flags: Sequence[bool]) -> list[T | Marker]:
    """Each item whose flag is False is kept. Each run of consecutive True flags becomes ONE
    marker."""
    if len(items) != len(flags):
        raise ValueError("fold_markers: items and flags differ in length")
    folded: list[T | Marker] = []
    in_run = False
    for item, flag in zip(items, flags, strict=True):
        if flag:
            if not in_run:
                folded.append(Marker())
            in_run = True
        else:
            folded.append(item)
            in_run = False
    return folded


@dataclass
class _Record:
    ticket_id: str
    opens: int = 0
    end: End | None = None
    sent: bool = False


class CallbackWindow:
    """One per call. ``clock`` is the monotonic clock in seconds; ``scheduler`` runs the limits."""

    def __init__(self, *, clock: Callable[[], float], scheduler: Scheduler) -> None:
        self.clock = clock
        self.scheduler = scheduler
        self._record: _Record | None = None  # the one record of this call
        self._listeners: list[Callable[[End], None]] = []
        self._current: str | None = None
        self._open_at: float | None = None
        self._intervals: list[tuple[float, float | None]] = []  # every open, kept (polish 3)
        self._close_at: float | None = None
        self._end: End | None = None
        self._details_done = False
        self._in_turn = False
        self._limit_waiting = False
        self._timers: list[Cancellable] = []
        self._no_details_timer: Cancellable | None = None
        self._backstop: Cancellable | None = None

    @property
    def is_open(self) -> bool:
        return self._current is not None

    @property
    def end(self) -> End | None:
        return self._end

    @property
    def open_at(self) -> float | None:
        return self._open_at

    @property
    def close_at(self) -> float | None:
        return self._close_at

    @property
    def intervals(self) -> list[tuple[float, float | None]]:
        """Every interval of this call's window, the first one too (a reopen keeps the earlier one).
        The close is None while the window is open."""
        return list(self._intervals)

    def overlaps_any(self, start: float | None, end: float | None) -> bool:
        """True when a turn [start, end] overlaps any interval of this call (unknown edges count
        as overlapping, see :func:`overlaps`)."""
        return any(overlaps(start, end, open_at, close_at) for open_at, close_at in self._intervals)

    def open(self, ticket_id: str, *, callback_committed: bool, verified: bool) -> bool:
        """Open the window for a committed callback of an unverified session. Once per ticket; after
        a
        recovery that cut the window (end 7) and before any send, one more open is allowed."""
        if not callback_committed or verified or self._current is not None:
            return False
        record = self._record
        if record is not None:
            if record.ticket_id != ticket_id:
                return False
            if not (record.end is End.REPLACED and not record.sent and record.opens == 1):
                return False
        else:
            record = _Record(ticket_id=ticket_id)
            self._record = record
        record.opens += 1
        record.end = None
        self._current = ticket_id
        self._open_at = self.clock()
        self._intervals.append((self._open_at, None))
        self._close_at = None
        self._end = None
        self._details_done = False
        self._in_turn = False
        self._limit_waiting = False
        self._no_details_timer = self.scheduler.call_later(
            LIMIT_NO_DETAILS_S, self._no_details_limit
        )
        self._timers = [
            self._no_details_timer,
            self.scheduler.call_later(LIMIT_TOTAL_S, self._total_limit),
        ]
        return True

    def details_complete(self) -> None:
        """Both the name and the number are held: the 90 s limit no longer applies."""
        if self._current is None or self._details_done:
            return
        self._details_done = True
        if self._no_details_timer is not None:
            self._no_details_timer.cancel()

    def add_close_listener(self, listener: Callable[[End], None]) -> None:
        """``listener(end)`` is called once for each close, after the window is closed."""
        self._listeners.append(listener)

    def caller_turn_started(self) -> None:
        if self._current is not None:
            self._in_turn = True

    def caller_turn_ended(self) -> None:
        self._in_turn = False
        if self._current is not None and self._limit_waiting:
            self.close(End.TIME_LIMIT)

    def mark_sent(self) -> None:
        """The save request has left: no reopen is allowed after that."""
        if self._record is not None:
            self._record.sent = True

    def close(self, end: End) -> bool:
        """Close at ``end``. Only the first reason counts; a second close is a no-op (False)."""
        if self._current is None or self._record is None:
            return False
        record = self._record
        record.end = end
        self._end = end
        self._close_at = self.clock()
        self._intervals[-1] = (self._intervals[-1][0], self._close_at)
        self._current = None
        self._limit_waiting = False
        for timer in self._timers:
            timer.cancel()
        if self._backstop is not None:
            self._backstop.cancel()
        self._timers = []
        self._no_details_timer = None
        self._backstop = None
        for listener in list(self._listeners):
            listener(end)
        return True

    def _no_details_limit(self) -> None:
        if self._current is not None and not self._details_done:
            self._limit()

    def _total_limit(self) -> None:
        self._limit()

    def _limit(self) -> None:
        """A time limit: close now, or wait for the caller turn in progress (condition b)."""
        if self._current is None:
            return
        if not self._in_turn:
            self.close(End.TIME_LIMIT)
            return
        self._limit_waiting = True
        if self._backstop is None:
            self._backstop = self.scheduler.call_later(BACKSTOP_S, self._backstop_fired)

    def _backstop_fired(self) -> None:
        self._backstop = None
        self.close(End.TIME_LIMIT)
