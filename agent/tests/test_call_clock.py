"""The call clock starts at zero (the state machine arms its timers as times on that clock).

``LiveKitSupervisorPorts.now_ms`` is the production clock. These tests run the real adapter and the
real supervisor on a host that has been up for a long time: only the adapter's source of monotonic
time is replaced, so that the uptime is large whatever the machine that runs the test.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest

from receptionist import agent, room_adapter
from receptionist import call_contract as cc
from receptionist.call_state import CallStateSettings
from receptionist.config import VoiceInfo
from receptionist.guest_ledger import MeasuredUsage
from receptionist.room_adapter import LiveKitSupervisorPorts
from receptionist.supervisor import CallSupervisor
from tests.test_entrypoint_wiring import CALL_KEY, _Binder, _binding, _Ctx, probe

__all__ = ["probe"]  # the fixture

GUEST = "guest-1"
UPTIME_S = 30 * 24 * 3600.0  # a host that has been up for a month
S = 1_000


class Uptime:
    """The adapter's ``time``: a long-running host whose monotonic time the test moves."""

    def __init__(self) -> None:
        self.elapsed = 0.0
        self.time = time.time

    def monotonic(self) -> float:
        return UPTIME_S + self.elapsed


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> Uptime:
    uptime = Uptime()
    monkeypatch.setattr(room_adapter, "time", uptime)
    return uptime


async def _no_session() -> Any:
    raise AssertionError("no AI session is started here")


def _adapter() -> LiveKitSupervisorPorts:
    async def nothing(*_args: Any, **_kwargs: Any) -> None:
        return None

    api = SimpleNamespace(room=SimpleNamespace(update_room_metadata=nothing, delete_room=nothing))
    room = SimpleNamespace(
        local_participant=SimpleNamespace(track_publications={}), remote_participants={}
    )
    return LiveKitSupervisorPorts(api, "room-1", room, start_session=_no_session)  # type: ignore[arg-type]


def _supervisor(ports: LiveKitSupervisorPorts, **settings: int) -> CallSupervisor:
    return CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping(settings),
    )


def test_the_clock_starts_at_zero_when_the_adapter_is_made(host: Uptime) -> None:
    ports = _adapter()
    host.elapsed = 7.5
    assert ports.now_ms() == 7_500  # counted from the creation, not from the first reading
    assert ports.now_ms() == 7_500  # the same for every caller
    host.elapsed = 9.0
    assert ports.now_ms() == 9_000
    later = _adapter()  # each call has its own clock
    assert later.now_ms() == 0 and ports.now_ms() == 9_000


def test_the_clock_of_a_new_adapter_is_near_zero_on_the_real_time_source() -> None:
    ports = _adapter()
    first = ports.now_ms()
    assert 0 <= first < 1_000
    assert ports.now_ms() >= first


async def test_a_call_lives_past_the_join_on_a_long_running_host(host: Uptime) -> None:
    ports = _adapter()
    sup = _supervisor(ports)
    host.elapsed = 2.0
    await sup.guest_joined(GUEST, "s1")
    assert sup.machine.state == cc.STATE_AI_ACTIVE and not sup.machine.ended
    assert sup.machine.ctx.connected_at == 2 * S
    await sup.aclose()


async def test_the_connect_timeout_ends_an_unjoined_call_at_130_s_and_not_earlier(
    host: Uptime,
) -> None:
    sup = _supervisor(_adapter())
    sup.arm_timers()
    host.elapsed = 129.999
    await sup.submit(None)
    assert sup.machine.state == cc.STATE_CONNECTING
    host.elapsed = 130.0
    await sup.submit(None)
    assert sup.machine.ended and sup.machine.ctx.end_reason == "no_show"
    await sup.aclose()


async def test_the_connect_timer_is_armed_at_the_start_for_130_s(host: Uptime) -> None:
    sup = _supervisor(_adapter())
    assert sup._timer is None
    sup.arm_timers()
    assert sup._timer is not None
    assert sup._timer.when() - asyncio.get_running_loop().time() == pytest.approx(130, abs=1)
    await sup.aclose()


async def test_the_call_limit_and_the_hold_limit_run_from_their_own_moments(host: Uptime) -> None:
    sup = _supervisor(_adapter())
    host.elapsed = 5.0
    await sup.guest_joined(GUEST, "s1")
    assert sup.machine.ctx.timers["max_call"] == 905 * S  # 900 s from the join
    host.elapsed = 10.0
    await sup.escalate(live=True, recipients=1)
    assert sup.machine.ctx.timers["initial_hold_max"] == 130 * S  # 120 s from the escalation
    host.elapsed = 129.999
    await sup.submit(None)
    assert sup.machine.state not in cc.RECOVERY_STATES
    host.elapsed = 130.0
    await sup.submit(None)
    assert sup.machine.state in cc.RECOVERY_STATES
    host.elapsed = 904.999
    await sup.submit(None)
    assert not sup.machine.ended
    host.elapsed = 905.0
    await sup.submit(None)
    assert sup.machine.ended and sup.machine.ctx.end_reason == "max_duration"
    await sup.aclose()


async def test_a_join_that_arrives_at_the_connect_deadline_is_too_late(host: Uptime) -> None:
    # call-state.md section 3 judges a timer by its exact deadline: connect_timeout is 130 000 ms
    # (row T02). The contract does not state the tie itself: a join that arrives at that same
    # instant is the code's rule, and a timer due at that time runs first (_advance_timers).
    sup = _supervisor(_adapter())
    sup.arm_timers()
    host.elapsed = 130.0
    await sup.guest_joined(GUEST, "s1")
    assert sup.machine.ended and sup.machine.ctx.end_reason == "no_show"
    assert sup.machine.ctx.connected_at == 0  # the join never connected the call
    assert sup.machine.state != cc.STATE_AI_ACTIVE
    await sup.aclose()


async def test_a_join_that_arrived_just_before_the_deadline_wins_even_when_processed_after_it(
    host: Uptime,
) -> None:
    # call-state.md section 3: an input is judged by the time it arrived, so a join stamped 129.999
    # s still wins when a slow step makes it run at 130 s or later.
    sup = _supervisor(_adapter())
    sup.arm_timers()
    await sup._lock.acquire()  # a slow step: every input behind it waits for the call's lock
    try:
        host.elapsed = 129.999
        join = asyncio.ensure_future(sup.guest_joined(GUEST, "s1"))  # stamped at 129.999 s
        await asyncio.sleep(0)  # the join has been stamped and is waiting for the lock
        host.elapsed = 130.0
        deadline = asyncio.ensure_future(sup.submit(None))  # the connect deadline's pass, behind it
        await asyncio.sleep(0)
    finally:
        sup._lock.release()
    await asyncio.gather(join, deadline)
    assert sup.machine.state == cc.STATE_AI_ACTIVE and not sup.machine.ended
    # Stamped before the deadline. The clock truncates a float: 129.999 s reads 129 998 or 129 999.
    assert 129_000 <= sup.machine.ctx.connected_at < 130_000
    await sup.aclose()


# --- through the entrypoint: the real supervisor, adapter and timers ----------------------------

# The failure audits of agent/src: each one names a failure (a failed, unhandled or timed-out
# effect, write, call or close, a lost or dropped step, a failed observer, a second settlement).
# None of them is emitted by the endings these tests run; the first look below checks that.
FAULT_AUDITS = (
    "effect.failed",
    "effect.unhandled",
    "finalization.write_lost",
    "finalization.retry",
    "finalization.not_started",
    "lifecycle.failed",
    "metadata.write_failed",
    "metadata.flush_timeout",
    "lk.delete_failed",
    "lk.remove_failed",
    "lk.unpublish_timeout",
    "ai.close_failed",
    "ai.close_timeout",
    "ai.silence_failed",
    "keepalive.failed",
    "timer.dropped",
    "call_log.start_lost",
    "call_log.end_lost",
    "call_log.evidence_failed",
    "ledger.settle_duplicate",
)


class _Session:
    def __init__(self) -> None:
        self.closed = False
        self.closed_event = asyncio.Event()

    def silence(self) -> None:
        return None

    async def aclose(self) -> None:
        self.closed = True
        self.closed_event.set()


def _voice(settings: Any, spend: Any = None) -> SimpleNamespace:
    # A real voice label: the usage ledger reads it at settlement (a bare object() would raise).
    return SimpleNamespace(
        info=VoiceInfo("gemini-live", "gemini-3.8-live"), new_model=None, session_options=None
    )


class _Entry:
    """The entrypoint with its LiveKit, Frappe and model dependencies replaced. The supervisor, the
    adapter, the effects and the timers are the real ones. The outermost calls a fake can record are
    kept: the reservation's settlement (the binder) and the room deletion (the LiveKit room api).
    Failed effects are audited by name, and those audits are kept too."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        probe: SimpleNamespace,
        *,
        started: bool,
        connect_timeout_ms: int,
        hold_first_start: bool = False,
        first_start_raises: bool = False,
    ) -> None:
        self.ends: list[str] = []
        self.audits: list[str] = []
        self.deleted: list[str] = []
        self.session_ends = 0
        self.sessions: list[_Session] = []
        self.binder = _Binder(_binding())
        self.start_began = asyncio.Event()
        self.start_release = asyncio.Event()
        self.ended = asyncio.Event()
        self.sup: CallSupervisor
        entry = self

        class _Frappe:
            def __init__(self, *_args: Any, session: Any = None, **_kwargs: Any) -> None:
                self.session = session or SimpleNamespace(ever_verified=False, ended=False)

            async def call(self, *_args: Any, **_kwargs: Any) -> Any:
                return SimpleNamespace(succeeded=True, data={}, code=None)

            async def aclose(self) -> None:
                return None

        class _Factory:
            def __init__(self, **_kwargs: Any) -> None:
                self.starts = 0

            async def start(self, _seed: Any) -> _Session:
                self.starts += 1
                entry.start_began.set()
                if hold_first_start:
                    await entry.start_release.wait()
                if first_start_raises:
                    raise RuntimeError("the provider refused the session")
                session = _Session()
                entry.sessions.append(session)
                return session

            async def start_first(self, seed: Any) -> _Session:  # the first start (P-426)
                return await self.start(seed)

        class _Runtime:
            def __init__(self, *_args: Any, **_kwargs: Any) -> None:
                self.state = "active" if started else "new"

            async def start(self) -> bool:
                return started

            async def close(self, *, disconnected: bool = False) -> None:
                entry.session_ends += 1

        class _Supervisor(CallSupervisor):
            def __init__(self, ports: Any, **kwargs: Any) -> None:
                observe = kwargs["on_transition"]

                def record(event: Any, result: Any) -> None:
                    if "call.ended" in result.audit:
                        entry.ends.append(result.row_id)
                        entry.ended.set()
                    observe(event, result)

                super().__init__(ports, **{**kwargs, "on_transition": record})
                entry.sup = self

        real_settings = CallStateSettings.from_mapping

        def settings(values: Any) -> CallStateSettings:
            scaled = {**values, "connect_timeout_ms": connect_timeout_ms, "end_flush_ms": 500}
            return real_settings(scaled)

        async def delete_room(request: Any) -> None:
            entry.deleted.append(request.room)

        async def nothing(*_args: Any, **_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(agent, "CallStateSettings", SimpleNamespace(from_mapping=settings))
        monkeypatch.setattr(agent, "FrappeClient", _Frappe)
        monkeypatch.setattr(agent, "ModelSessionFactory", _Factory)
        monkeypatch.setattr(agent, "SessionRuntime", _Runtime)
        monkeypatch.setattr(agent, "CallSupervisor", _Supervisor)
        monkeypatch.setattr(agent, "call_binder", self.binder)
        monkeypatch.setattr(agent, "build_voice", _voice)
        monkeypatch.setattr(agent, "_audit_line", self.audits.append)
        self.ctx = _Ctx(CALL_KEY, probe.events)
        room_api = SimpleNamespace(
            delete_room=delete_room, update_room_metadata=nothing, remove_participant=nothing
        )
        self.ctx.api = SimpleNamespace(room=room_api)


async def _let_the_job_end(call: _Entry) -> None:
    """The job's own shutdown runs (the callback the entrypoint registered), then the supervisor is
    closed, then a wait longer than the end flush (500 ms here), so that a late task of the call
    has run."""
    await call.ctx.callbacks[0]()
    await call.sup.aclose()
    await asyncio.sleep(0.6)


def _assert_once(call: _Entry) -> None:
    assert [rid for rid, _ in call.binder.settled] == ["res-1"]  # the reservation is settled once
    assert call.deleted == [CALL_KEY]  # this call's room is deleted once
    assert [name for name in call.audits if name in FAULT_AUDITS] == []  # no failure audit
    # Nothing was measured, so the full reservation settles (P-326): fail closed.
    _, aggregate = call.binder.settled[0]
    assert MeasuredUsage.from_fields(aggregate.fields, aggregate.model_sessions) is None


@pytest.mark.parametrize("started", [True, False])
async def test_nobody_joins_and_the_call_ends_by_itself(
    monkeypatch: pytest.MonkeyPatch, probe: SimpleNamespace, host: Uptime, started: bool
) -> None:
    host.monotonic = lambda: UPTIME_S + time.monotonic()  # type: ignore[method-assign]
    call = _Entry(monkeypatch, probe, started=started, connect_timeout_ms=400)
    loop = asyncio.get_running_loop()
    began = loop.time()
    await asyncio.wait_for(agent.receptionist_session(call.ctx), timeout=8)  # type: ignore[arg-type]
    assert loop.time() - began >= 0.39  # not before the timeout
    assert call.ends == ["T02"] and call.sup.machine.ctx.end_reason == "no_show"
    assert call.session_ends == int(started)  # end_session only for a started session
    assert call.ctx.shutdown_reasons == ["call ended"]
    # Two looks. The first is the ending's own work, before the job's shutdown: the shutdown settles
    # too (CallShutdown), so without this look it would repair a missing settlement unseen. The
    # second, after the shutdown, aclose and a short wait, catches a late second settlement or
    # deletion.
    _assert_once(call)
    await _let_the_job_end(call)
    _assert_once(call)


@pytest.mark.parametrize("release_after_end", [False, True])
@pytest.mark.parametrize("start_raises", [False, True])
async def test_the_connect_timeout_ends_a_call_whose_first_session_is_still_starting(
    monkeypatch: pytest.MonkeyPatch,
    probe: SimpleNamespace,
    host: Uptime,
    start_raises: bool,
    release_after_end: bool,
) -> None:
    host.monotonic = lambda: UPTIME_S + time.monotonic()  # type: ignore[method-assign]
    call = _Entry(
        monkeypatch,
        probe,
        started=True,
        connect_timeout_ms=400,
        hold_first_start=True,
        first_start_raises=start_raises,
    )
    task = asyncio.ensure_future(agent.receptionist_session(call.ctx))  # type: ignore[arg-type]
    await asyncio.wait_for(call.start_began.wait(), timeout=5)  # the first start is pending
    await asyncio.wait_for(call.ended.wait(), timeout=5)  # nobody joins: the timeout ends the call
    if release_after_end:
        # The call has ended completely first: the supervisor is done and the room is deleted.
        await asyncio.wait_for(call.sup.done.wait(), timeout=5)
        assert call.deleted == [CALL_KEY]
    call.start_release.set()  # the start now returns, or raises: at the end, or after it
    await asyncio.wait_for(task, timeout=8)
    assert call.ends == ["T02"] and call.sup.machine.ctx.end_reason == "no_show"
    assert call.session_ends == 1  # end_session runs once, for the started runtime
    assert call.ctx.shutdown_reasons == ["call ended"]  # the job ends with its normal shutdown
    assert call.sup.ai_session is None  # the late session is never adopted as the call's AI
    # Two looks. The first is the ending's own work, before the job's shutdown: the shutdown settles
    # too (CallShutdown), so without this look it would repair a missing settlement unseen. The
    # second, after the shutdown, aclose and a short wait, catches a late second settlement or
    # deletion.
    _assert_once(call)
    await _let_the_job_end(call)
    _assert_once(call)
    if start_raises:
        assert call.sessions == []  # nothing was started, so nothing is left to close
    else:
        (session,) = call.sessions
        await asyncio.wait_for(session.closed_event.wait(), timeout=5)
        assert session.closed and "ai.late_session_closed" in call.audits


async def test_a_caller_in_the_room_is_not_ended_as_a_no_show(
    monkeypatch: pytest.MonkeyPatch, probe: SimpleNamespace, host: Uptime
) -> None:
    host.monotonic = lambda: UPTIME_S + time.monotonic()  # type: ignore[method-assign]
    call = _Entry(monkeypatch, probe, started=True, connect_timeout_ms=400)
    call.ctx.room.remote_participants[GUEST] = SimpleNamespace(identity=GUEST, sid="s1")
    task = asyncio.ensure_future(agent.receptionist_session(call.ctx))  # type: ignore[arg-type]
    await asyncio.sleep(1.0)  # well past the connect timeout
    assert call.sup.machine.state == cc.STATE_AI_ACTIVE and call.ends == []
    task.cancel()
    await call.sup.aclose()
