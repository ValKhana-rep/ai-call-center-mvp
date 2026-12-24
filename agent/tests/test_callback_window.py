"""S1-4c G2 stage 1: the window (open, the nine ends, the time limits, condition b) and the overlap
rule.

Injected clock and scheduler: no real sleeps. Pure: no LiveKit, no Frappe.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pytest

from receptionist import callback_window as cw
from receptionist.callback_window import CallbackWindow, End


@dataclass
class _Timer:
    due: float
    fn: Callable[[], None]
    cancelled: bool = False

    def cancel(self) -> None:
        self.cancelled = True


@dataclass
class FakeClock:
    """The clock and the scheduler together: ``advance`` runs the timers that fall due, in order."""

    now: float = 1000.0
    timers: list[_Timer] = field(default_factory=list)

    def __call__(self) -> float:
        return self.now

    def call_later(self, delay: float, fn: Callable[[], None]) -> _Timer:
        timer = _Timer(due=self.now + delay, fn=fn)
        self.timers.append(timer)
        return timer

    def advance(self, seconds: float) -> None:
        target = self.now + seconds
        while True:
            due = [t for t in self.timers if not t.cancelled and t.due <= target]
            if not due:
                break
            timer = min(due, key=lambda t: t.due)
            self.timers.remove(timer)
            self.now = max(self.now, timer.due)
            timer.fn()
        self.now = target

    def live(self) -> int:
        return sum(1 for t in self.timers if not t.cancelled)


def window(clock: FakeClock) -> CallbackWindow:
    return CallbackWindow(clock=clock, scheduler=clock)


def opened(clock: FakeClock, ticket: str = "HD-0001") -> CallbackWindow:
    w = window(clock)
    assert w.open(ticket, callback_committed=True, verified=False) is True
    return w


# -------------------------------------------------------------------------------------------------


def test_the_window_opens_only_for_a_committed_callback_of_an_unverified_session() -> None:
    clock = FakeClock()
    assert window(clock).open("HD-1", callback_committed=False, verified=False) is False
    assert window(clock).open("HD-1", callback_committed=True, verified=True) is False
    assert window(clock).open("HD-1", callback_committed=True, verified=False) is True


def test_a_second_open_for_the_same_ticket_is_refused() -> None:
    clock = FakeClock()
    w = opened(clock)
    assert w.open("HD-0001", callback_committed=True, verified=False) is False
    assert w.is_open


def test_open_records_the_time_and_starts_the_two_limits() -> None:
    clock = FakeClock()
    w = opened(clock)
    assert w.open_at == clock.now
    assert clock.live() == 2  # the 90 s limit and the 3 min limit


# -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("end", [e for e in End if e is not End.TIME_LIMIT])
def test_each_end_closes_the_window_alone(end: End) -> None:
    clock = FakeClock()
    w = opened(clock)
    clock.advance(5)
    assert w.close(end) is True
    assert w.is_open is False
    assert w.end is end
    assert w.close_at == clock.now
    assert clock.live() == 0  # both limits are cancelled
    clock.advance(500)
    assert w.end is end  # the limits do not fire again


def test_there_are_nine_ends() -> None:
    assert len(End) == 9


def test_the_90_second_limit_closes_alone_with_the_time_limit_end() -> None:
    clock = FakeClock()
    w = opened(clock)
    clock.advance(89.9)
    assert w.is_open
    clock.advance(0.1)
    assert w.is_open is False and w.end is End.TIME_LIMIT
    assert w.close_at == clock.now


def test_the_3_minute_limit_closes_alone_when_the_details_are_complete_early() -> None:
    clock = FakeClock()
    w = opened(clock)
    clock.advance(10)
    w.details_complete()
    clock.advance(169.9)
    assert w.is_open
    clock.advance(0.1)
    assert w.is_open is False and w.end is End.TIME_LIMIT


def test_complete_details_stop_the_90_second_limit_only() -> None:
    clock = FakeClock()
    w = opened(clock)
    w.details_complete()
    clock.advance(120)
    assert w.is_open  # the 90 s limit no longer applies
    clock.advance(60)
    assert w.end is End.TIME_LIMIT


def test_the_first_reason_wins_and_a_second_close_is_a_no_op() -> None:
    clock = FakeClock()
    w = opened(clock)
    assert w.close(End.DECLINED) is True
    assert w.close(End.URGENT) is False
    assert w.end is End.DECLINED


def test_an_urgent_end_closes_at_once_even_during_a_caller_turn() -> None:
    clock = FakeClock()
    w = opened(clock)
    w.caller_turn_started()
    assert w.close(End.URGENT) is True
    assert w.end is End.URGENT and w.close_at == clock.now


# -------------------------------------------------------------------------------------------------


def test_at_the_limit_the_window_waits_for_the_caller_turn_to_end() -> None:
    clock = FakeClock()
    w = opened(clock)
    clock.advance(85)
    w.caller_turn_started()
    clock.advance(5)  # the limit is reached while the caller is still speaking
    assert w.is_open
    clock.advance(6)
    w.caller_turn_ended()  # the turn ends at 96 s: still inside, closed at its end
    assert w.is_open is False and w.end is End.TIME_LIMIT
    assert w.close_at == pytest.approx(clock.now)


def test_the_wait_for_the_turn_is_capped_at_15_seconds() -> None:
    clock = FakeClock()
    w = opened(clock)
    clock.advance(85)
    w.caller_turn_started()
    clock.advance(5 + 14.9)
    assert w.is_open
    clock.advance(0.1)  # 15 s after the limit: closed even though the turn goes on
    assert w.is_open is False and w.end is End.TIME_LIMIT
    assert w.close_at == pytest.approx(1000.0 + 90 + cw.BACKSTOP_S)


def test_a_turn_that_started_before_the_limit_is_inside_the_window() -> None:
    clock = FakeClock()
    w = opened(clock)
    clock.advance(88)
    w.caller_turn_started()
    clock.advance(4)  # 92 s: the limit has passed, the turn goes on
    w.caller_turn_ended()
    assert w.is_open is False and w.end is End.TIME_LIMIT


def test_without_a_caller_turn_the_limit_closes_at_once() -> None:
    clock = FakeClock()
    w = opened(clock)
    w.caller_turn_started()
    w.caller_turn_ended()
    clock.advance(90)
    assert w.end is End.TIME_LIMIT
    assert w.close_at == pytest.approx(clock.now)


def test_the_3_minute_limit_also_waits_for_the_caller_turn_but_no_longer_than_15_seconds() -> None:
    clock = FakeClock()
    w = opened(clock)
    w.details_complete()
    clock.advance(175)
    w.caller_turn_started()
    clock.advance(5)  # 180 s: the total limit is reached while the caller speaks
    assert w.is_open
    clock.advance(10)  # 190 s: still inside, the turn goes on
    assert w.is_open
    clock.advance(5)  # 195 s: the 15 s wait is over
    assert w.is_open is False and w.end is End.TIME_LIMIT
    assert w.close_at == pytest.approx(1000.0 + 180 + cw.BACKSTOP_S)


# -------------------------------------------------------------------------------------------------


def test_after_a_recovery_that_cut_the_window_one_more_open_is_allowed() -> None:
    clock = FakeClock()
    w = opened(clock)
    w.close(End.REPLACED)
    assert w.open("HD-0001", callback_committed=True, verified=False) is True
    assert w.close(End.REPLACED) is True
    assert w.open("HD-0001", callback_committed=True, verified=False) is False  # not a third


def test_after_a_send_a_recovery_allows_no_reopen() -> None:
    clock = FakeClock()
    w = opened(clock)
    w.mark_sent()
    w.close(End.REPLACED)
    assert w.open("HD-0001", callback_committed=True, verified=False) is False


@pytest.mark.parametrize("end", [End.DECLINED, End.GIVEN_UP, End.SAVE_ANSWERED, End.CALL_END])
def test_no_other_end_allows_a_reopen(end: End) -> None:
    clock = FakeClock()
    w = opened(clock)
    w.close(end)
    assert w.open("HD-0001", callback_committed=True, verified=False) is False


def test_a_different_ticket_gets_no_second_window_in_the_same_call() -> None:
    clock = FakeClock()
    window = CallbackWindow(clock=clock, scheduler=clock)
    assert window.open("HD-0001", callback_committed=True, verified=False) is True
    window.close(End.ESCALATION)
    assert window.open("HD-0002", callback_committed=True, verified=False) is False


# -------------------------------------------------------------------------------------------------


def test_overlap_is_interval_intersection_with_strict_edges() -> None:
    assert cw.overlaps(5, 15, 10, 20) is True  # starts before, ends inside
    assert cw.overlaps(12, 18, 10, 20) is True  # inside
    assert cw.overlaps(5, 25, 10, 20) is True  # starts before, ends after
    assert cw.overlaps(15, 25, 10, 20) is True  # starts inside, ends after
    assert cw.overlaps(1, 10, 10, 20) is False  # ends exactly at the opening: not inside
    assert cw.overlaps(20, 30, 10, 20) is False  # starts exactly at the closing
    assert cw.overlaps(1, 9, 10, 20) is False
    assert cw.overlaps(21, 30, 10, 20) is False


def test_an_open_window_has_no_closing_edge() -> None:
    assert cw.overlaps(50, 60, 10, None) is True
    assert cw.overlaps(1, 9, 10, None) is False


@pytest.mark.parametrize(
    "start,end",
    [(None, 5), (5, None), (None, None)],
)
def test_an_unknown_edge_is_overlapping_so_the_turn_is_dropped(start: Any, end: Any) -> None:
    assert cw.overlaps(start, end, 10, 20) is True
    assert cw.overlaps(start, end, 100, 200) is True


def test_a_turn_is_bounded_by_its_neighbours_on_both_sides() -> None:
    # stamps in history order: a turn's edges are the stamps of its neighbours
    intervals = cw.turn_intervals([10.0, 20.0, 30.0], first_start=0.0, last_end=40.0)
    assert intervals == [(0.0, 20.0), (10.0, 30.0), (20.0, 40.0)]


def test_a_turn_with_an_unknown_stamp_or_a_non_monotone_order_is_unclear() -> None:
    assert cw.turn_intervals([10.0, None, 30.0], None, 40.0)[1] == (None, None)
    assert cw.turn_intervals([10.0, 5.0, 30.0], 0.0, 40.0)[1] == (None, None)
    first = cw.turn_intervals([10.0, 20.0], None, 40.0)[0]
    assert first == (None, 20.0)  # no known call start: the first turn is unclear


def test_consecutive_overlapping_turns_become_one_marker() -> None:
    turns = ["a", "b", "c", "d", "e"]
    flags = [False, True, True, False, True]
    folded = cw.fold_markers(turns, flags)
    assert folded == ["a", cw.Marker(), "d", cw.Marker()]
    assert cw.MARKER == "[callback details not kept]"


def test_no_overlap_keeps_every_turn() -> None:
    assert cw.fold_markers(["a", "b"], [False, False]) == ["a", "b"]


def test_the_whole_call_overlapping_is_one_marker() -> None:
    assert cw.fold_markers(["a", "b", "c"], [True, True, True]) == [cw.Marker()]


def test_fold_rejects_mismatched_flags() -> None:
    with pytest.raises(ValueError):
        cw.fold_markers(["a"], [True, False])


def test_marker_text_is_the_fixed_text_and_carries_no_turn_text() -> None:
    assert cw.Marker().text == "[callback details not kept]"
    assert "Grace" not in repr(cw.Marker())


# -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(200))
def test_random_turns_fold_into_one_marker_per_overlapping_run(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 (seeded, test data only)
    count = rng.randint(0, 12)
    ordered = sorted(rng.uniform(0, 300) for _ in range(count))
    stamps: list[float | None] = list(ordered)
    if count and rng.random() < 0.2:
        stamps[rng.randrange(count)] = None  # an unknown stamp
    first = 0.0 if rng.random() < 0.8 else None
    last = 400.0 if rng.random() < 0.8 else None
    open_at = rng.uniform(0, 300)
    close_at = None if rng.random() < 0.3 else open_at + rng.uniform(0, 120)
    intervals = cw.turn_intervals(stamps, first, last)
    flags = [cw.overlaps(s, e, open_at, close_at) for s, e in intervals]
    turns = list(range(count))
    folded = cw.fold_markers(turns, flags)
    kept = [item for item in folded if isinstance(item, int)]
    # every kept turn is known not to overlap the window
    for index in kept:
        start, end = intervals[index]
        assert start is not None and end is not None
        assert not (start < (close_at if close_at is not None else float("inf")) and end > open_at)
    # the overlapping runs are the markers, one each
    runs = 0
    previous = False
    for flag in flags:
        if flag and not previous:
            runs += 1
        previous = flag
    markers = [item for item in folded if isinstance(item, cw.Marker)]
    assert len(markers) == runs
    assert len(kept) + sum(flags) == count
