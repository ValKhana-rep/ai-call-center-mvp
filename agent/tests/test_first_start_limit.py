"""The first model start has FIRST_START_LIMIT_S (P-426). A start that does not come back in time is
given up: reported missing and silenced at once, cancelled, and the call ends as a first start that
raised does (T03 while connecting, C15 with the guest connected). The real entrypoint, supervisor,
factory, ledger and guard run here; the SDK start is a fake that holds, and the limits are cut short
so that no case waits for the real 20 s."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

from receptionist import agent, model_session
from receptionist.model_session import ModelSessionFactory
from tests.test_s14c_f1_first_start import GUEST, Entry, _ended_once

LIMIT_S = 0.2
CLEANUP_S = 0.3


async def _until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("the condition was never reached")
        await asyncio.sleep(0.005)


_HELD: list[FakeStart] = []
_ENTRIES: list[asyncio.Task[None]] = []


@pytest.fixture(autouse=True)
async def _settle_when_the_test_ends() -> AsyncIterator[None]:
    """When a test ends, its entry task is cancelled and a stubborn start is released, both bounded,
    so that a failing test cannot leave the loop waiting on them."""
    yield
    for task in _ENTRIES:
        task.cancel()
    for start in _HELD:
        start.release.set()
    if _ENTRIES:
        await asyncio.wait(_ENTRIES, timeout=5)
    _ENTRIES.clear()
    _HELD.clear()


def _begin(call: Entry) -> asyncio.Task[None]:
    task = call.start()
    _ENTRIES.append(task)
    return task


class FakeStart:
    """The SDK start the factory calls. ``raises`` raises; ``hangs`` never returns and honours the
    cancel; ``stubborn`` ignores the cancel and returns once ``release`` is set; ``quick`` returns
    well inside the limit."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, how: str) -> None:
        self.how = how
        self.sessions: list[Any] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False
        _HELD.append(self)
        monkeypatch.setattr(model_session, "start_session", self.run)
        monkeypatch.setattr(model_session, "FIRST_START_LIMIT_S", LIMIT_S)
        monkeypatch.setattr(model_session, "START_CLEANUP_LIMIT_S", CLEANUP_S)

    async def run(self, session: Any, *_args: Any, **_kwargs: Any) -> None:
        self.sessions.append(session)
        self.entered.set()
        if self.how == "raises":
            raise RuntimeError("no model")
        if self.how == "hangs":
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        if self.how == "quick":
            await asyncio.sleep(LIMIT_S / 4)
            return
        while not self.release.is_set():  # the cancel is ignored: the start goes on
            with contextlib.suppress(asyncio.CancelledError):
                await self.release.wait()


async def _shut_down(call: Entry) -> None:
    """The job's shutdown, bounded: a start that is never given up must fail a test, not hang it."""
    async with asyncio.timeout(10):
        await call.shut_down()


def _record_factories(monkeypatch: pytest.MonkeyPatch) -> list[ModelSessionFactory]:
    made: list[ModelSessionFactory] = []

    class Recording(ModelSessionFactory):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            made.append(self)

    monkeypatch.setattr(agent, "ModelSessionFactory", Recording)
    return made


def _count_charges_at_settlement(monkeypatch: pytest.MonkeyPatch, call: Entry) -> list[int]:
    """How many sessions the guard has charged each time the call settles."""
    charged: list[int] = []
    settle = call.binder.settle

    async def counting(reservation_id: str, aggregate: Any) -> None:
        charged.append(len(call.guard._unfinished))
        await settle(reservation_id, aggregate)

    monkeypatch.setattr(call.binder, "settle", counting)
    return charged


def _expected_end(present: bool) -> tuple[str, str]:
    return ("C15", "provider_error") if present else ("T03", "ai_unavailable")


def test_the_first_start_has_twenty_seconds() -> None:
    assert model_session.FIRST_START_LIMIT_S == 20.0


@pytest.mark.parametrize("present", [False, True], ids=["connecting", "connected"])
@pytest.mark.parametrize("how", ["raises", "hangs"])
async def test_a_first_start_that_does_not_come_back_ends_as_one_that_raises(
    monkeypatch: pytest.MonkeyPatch, present: bool, how: str
) -> None:
    FakeStart(monkeypatch, how)
    call = Entry(monkeypatch, "none", present=present)
    task = _begin(call)
    await call.finished(task)
    await _shut_down(call)
    _ended_once(call, *_expected_end(present))
    if present:
        assert GUEST in call.removed() and call.effects.count("frappe.call_log_end") == 1
    else:
        assert "frappe.call_log_end" not in call.effects


@pytest.mark.parametrize("present", [False, True], ids=["connecting", "connected"])
async def test_a_start_that_ignores_its_cancel_is_silent_and_charged_at_the_limit(
    monkeypatch: pytest.MonkeyPatch, present: bool
) -> None:
    start = FakeStart(monkeypatch, "stubborn")
    call = Entry(monkeypatch, "none", present=present)
    charged = _count_charges_at_settlement(monkeypatch, call)
    loop = asyncio.get_running_loop()
    began = loop.time()
    task = _begin(call)
    await _until(lambda: bool(call.ends))
    # the limit, then the cleanup's own limit: the call ends within both
    assert loop.time() - began < LIMIT_S + CLEANUP_S + 1.0
    (failed,) = start.sessions
    assert failed.input.audio_enabled is False and failed.output.audio_enabled is False
    await call.finished(task)
    await _shut_down(call)
    _ended_once(call, *_expected_end(present))
    assert charged == [1]  # charged once, and before the call settled
    assert len(call.guard._unfinished) == 1
    start.release.set()  # let the stubborn start end, so that no task is left behind


@pytest.mark.parametrize("when", ["before", "after"])
async def test_a_start_that_returns_after_its_limit_is_closed_and_never_adopted(
    monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    start = FakeStart(monkeypatch, "stubborn")
    made = _record_factories(monkeypatch)
    call = Entry(monkeypatch, "none", present=False)
    charged = _count_charges_at_settlement(monkeypatch, call)
    cleanups_before = set(model_session._cleanups)
    task = _begin(call)
    await _until(lambda: bool(call.ends))
    assert call.sup.ai_session is None and call.channels == []
    if when == "before":
        start.release.set()
        await _until(lambda: not model_session._cleanups - cleanups_before)
        await call.finished(task)
        await _shut_down(call)
    else:
        await call.finished(task)
        await _shut_down(call)
        start.release.set()
        await _until(lambda: not model_session._cleanups - cleanups_before)
    _ended_once(call, "T03", "ai_unavailable")
    assert made[0].starts == 0 and call.sup.ai_session is None
    assert call.handoffs == []
    assert charged == [1] and len(call.guard._unfinished) == 1
    assert len(call.binder.settled) == 1 and call.binder.settled[0][1].fields == {}
    assert start.sessions[0].input.audio_enabled is False


async def test_a_start_that_is_just_in_time_is_adopted_and_charges_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = FakeStart(monkeypatch, "quick")
    call = Entry(monkeypatch, "none", present=False)
    task = _begin(call)
    await _until(lambda: hasattr(call, "sup") and call.sup.ai_session is not None)
    assert call.ends == [] and call.guard._unfinished == []
    assert getattr(call.sup.ai_session, "session", None) is start.sessions[0]
    await _shut_down(call)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def test_a_job_cancelled_during_the_first_start_is_cleaned_missing_and_charged_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = FakeStart(monkeypatch, "hangs")
    call = Entry(monkeypatch, "none", present=False)
    charged = _count_charges_at_settlement(monkeypatch, call)
    task = _begin(call)
    await asyncio.wait_for(start.entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _shut_down(call)
    (failed,) = start.sessions
    assert start.cancelled  # the start itself was cancelled, not only reported
    assert failed.input.audio_enabled is False and failed.output.audio_enabled is False
    assert charged == [1] and len(call.guard._unfinished) == 1
    assert len(call.binder.settled) == 1 and call.binder.settled[0][1].fields == {}
    assert call.channels == []
