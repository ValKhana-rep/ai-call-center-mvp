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


# --- through the entrypoint: the real supervisor, adapter and timers ----------------------------


class _Session:
    closed = False

    def silence(self) -> None:
        return None

    async def aclose(self) -> None:
        self.closed = True


class _Entry:
    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        probe: SimpleNamespace,
        *,
        started: bool,
        connect_timeout_ms: int,
    ) -> None:
        self.ends: list[str] = []
        self.session_ends = 0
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
                return _Session()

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
                    observe(event, result)

                super().__init__(ports, **{**kwargs, "on_transition": record})
                entry.sup = self

        real_settings = CallStateSettings.from_mapping

        def settings(values: Any) -> CallStateSettings:
            scaled = {**values, "connect_timeout_ms": connect_timeout_ms, "end_flush_ms": 50}
            return real_settings(scaled)

        monkeypatch.setattr(agent, "CallStateSettings", SimpleNamespace(from_mapping=settings))
        monkeypatch.setattr(agent, "FrappeClient", _Frappe)
        monkeypatch.setattr(agent, "ModelSessionFactory", _Factory)
        monkeypatch.setattr(agent, "SessionRuntime", _Runtime)
        monkeypatch.setattr(agent, "CallSupervisor", _Supervisor)
        monkeypatch.setattr(agent, "call_binder", _Binder(_binding()))
        self.ctx = _Ctx(CALL_KEY, probe.events)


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
    await call.sup.aclose()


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
