"""S1-4c F1: the FIRST session's start raises. The call ends, whether or not the caller is already
connected: T03 while connecting, C15 afterwards.

The real entrypoint, supervisor, adapter, factory, ledger, guard and the pinned SDK's session and
RoomIO run here; the room, the server API, Frappe and the realtime model are fakes. The clean-up of
the failed start is held in ``RoomIO.aclose`` for the cases that need something to happen in it.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from livekit.agents import Agent
from livekit.agents.voice.room_io import RoomIO

from receptionist import agent, call_wiring
from receptionist.call_wiring import first_session_lost
from receptionist.room_adapter import LiveKitSupervisorPorts
from receptionist.supervisor import CallSupervisor
from tests.test_entrypoint_wiring import CALL_KEY, _Binder, _binding
from tests.test_s14c_f1_round4 import _until
from tests.test_s14c_f1_round6 import Room, _Model
from tests.test_spend_guard import spend_settings
from tests.test_usage_aggregate import VOICE

GUEST = "guest-1"
CLIENT_INITIATED = 1  # livekit DisconnectReason


class _Frappe:
    def __init__(self, *_args: Any, session: Any = None, **_kwargs: Any) -> None:
        self.session = session or SimpleNamespace(ever_verified=False, ended=False)

    async def call(self, *_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(succeeded=True, data={}, code=None)

    async def aclose(self) -> None:
        return None


class _Runtime:
    """``SessionRuntime`` as far as the call's end uses it; ``close`` sends at most once."""

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self.state = "active"
        self.ends = 0
        self.evidence = SimpleNamespace(tickets=[])

    async def start(self) -> bool:
        return True

    def freeze_outcome(self, *, disconnected: bool) -> Any:
        return SimpleNamespace(outcome="unknown", summary="")

    async def close(self, *, disconnected: bool = False) -> None:
        self.ends += self.state == "active"
        self.state = "ended"


class _Room(Room):
    name = CALL_KEY

    def __init__(self, present: bool) -> None:
        super().__init__()
        self.local_participant.track_publications = {}
        self.guest = self.remote_participants.popitem()[1]
        self.guest.identity = self.guest.name = GUEST
        if present:
            self.remote_participants[GUEST] = self.guest

    def emit(self, event: str, *args: Any) -> None:
        for callback in list(self.listeners.get(event, [])):
            callback(*args)

    def join(self) -> None:
        self.remote_participants[GUEST] = self.guest
        self.emit("participant_connected", self.guest)

    def leave(self) -> None:
        self.remote_participants.pop(GUEST, None)
        self.guest.disconnect_reason = CLIENT_INITIATED
        self.emit("participant_disconnected", self.guest)


class Entry:
    """One run of the real entrypoint with a first start that raises."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, stage: str, *, present: bool) -> None:
        self.room = _Room(present)
        self.cleaning = asyncio.Event()  # the failed start's clean-up has begun
        self.release = asyncio.Event()
        self.release.set()
        self.ends: list[str] = []
        self.effects: list[str] = []
        self.channels: list[Any] = []
        self.handoffs: list[Any] = []
        self.shutdowns: list[str] = []
        self.callbacks: list[Any] = []
        self.binder = _Binder(_binding())
        self.runtime: _Runtime
        self.sup: CallSupervisor
        self.guard: Any
        self.api = SimpleNamespace(
            room=SimpleNamespace(
                remove_participant=AsyncMock(),
                delete_room=AsyncMock(),
                update_room_metadata=AsyncMock(),
                update_participant=AsyncMock(),
            )
        )
        self.ctx = SimpleNamespace(
            room=self.room,
            job=SimpleNamespace(metadata="{}"),
            api=self.api,
            log_context_fields={},
            connect=AsyncMock(),
            add_shutdown_callback=self.callbacks.append,
            shutdown=lambda reason="": self.shutdowns.append(reason),
        )
        self._patch(monkeypatch, stage)

    def _patch(self, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
        entry = self

        class _Agent(Agent):
            def __init__(self, _frappe: Any, *, model: Any, **_kwargs: Any) -> None:
                super().__init__(instructions="test", llm=model)
                if stage == "room_io":  # refused after RoomIO has started, before any activity
                    self._activity = SimpleNamespace()  # type: ignore[assignment]

            def caller_channel(self, *_args: Any, **_kwargs: Any) -> Any:
                entry.channels.append(self)
                return None

        def new_model() -> _Model:
            model = _Model(entry.room, fail=False)
            if stage == "activity":
                model.bring_up_error = RuntimeError("no model")
            return model

        class _Supervisor(CallSupervisor):
            def __init__(self, ports: Any, **kwargs: Any) -> None:
                observe = kwargs["on_transition"]

                def record(event: Any, result: Any) -> None:
                    if "call.ended" in result.audit:
                        entry.ends.append(result.row_id)
                    observe(event, result)

                super().__init__(ports, **{**kwargs, "on_transition": record})
                entry.sup = self

        real_effects = call_wiring.build_effects

        def effects(**kwargs: Any) -> Any:
            def recorded(name: str, handler: Any) -> Any:
                async def run(effect: str) -> None:
                    entry.effects.append(name)
                    await handler(effect)

                return run

            return {name: recorded(name, h) for name, h in real_effects(**kwargs).items()}

        real_wiring = call_wiring.close_wiring

        def wiring(**kwargs: Any) -> Any:
            entry.guard = kwargs["guard"]
            return real_wiring(**kwargs)

        def runtime(*args: Any, **kwargs: Any) -> _Runtime:
            entry.runtime = _Runtime(*args, **kwargs)
            return entry.runtime

        async def endpoint(*_args: Any, **_kwargs: Any) -> None:
            entry.handoffs.append("endpoint")

        def handoff_runtime(*_args: Any, **_kwargs: Any) -> _Handoff:
            entry.handoffs.append("runtime")
            return _Handoff()

        real_close = RoomIO.aclose

        async def held_close(room_io: RoomIO) -> None:
            entry.cleaning.set()
            await entry.release.wait()
            await real_close(room_io)

        monkeypatch.setattr(RoomIO, "aclose", held_close)
        # The adapter's clock is replaced, as in the stop lane: the state machine starts at 0 ms,
        # and LiveKitSupervisorPorts.now_ms gives the host's monotonic time, so the connect timer
        # would be due at the first input. That is not this change's subject.
        began = time.monotonic()
        monkeypatch.setattr(
            LiveKitSupervisorPorts,
            "now_ms",
            lambda _ports: 1_000 + int((time.monotonic() - began) * 1000),
        )
        for name, value in {
            "install_log_redaction": lambda: None,
            "keep_rpc_untraced": lambda room: None,
            "take_guest_context": lambda *args: None,
            "load_settings": lambda env=None: SimpleNamespace(
                frappe_base_url="https://frappe.example",
                receptionist=object(),
                trusted_runtime=object(),
                frappe_timeout_seconds=5,
                business_timezone="UTC",
                handoff=SimpleNamespace(),
                voice=SimpleNamespace(provider="gemini-live"),
            ),
            "load_spend_settings": lambda provider: spend_settings(),
            "build_voice": lambda settings, spend=None: SimpleNamespace(
                info=VOICE, new_model=new_model, session_options={}
            ),
            "call_binder": self.binder,
            "FrappeClient": _Frappe,
            "SessionRuntime": runtime,
            "CallSupervisor": _Supervisor,
            "Receptionist": _Agent,
            "build_effects": effects,
            "close_wiring": wiring,
            "HandoffRuntime": handoff_runtime,
            "livekit_minter": lambda settings: None,
            "acquire_handoff_endpoint": endpoint,
        }.items():
            monkeypatch.setattr(agent, name, value)

    def start(self) -> asyncio.Task[None]:
        return asyncio.ensure_future(agent.receptionist_session(self.ctx))  # type: ignore[arg-type]

    async def finished(self, task: asyncio.Task[None]) -> None:
        await asyncio.wait_for(task, timeout=8)

    async def shut_down(self) -> None:
        """What the job does after ``ctx.shutdown``."""
        for callback in self.callbacks:
            await callback()

    @property
    def reason(self) -> str:
        return str(self.sup.machine.ctx.end_reason)

    def removed(self) -> list[str]:
        return [call.args[0].identity for call in self.api.room.remove_participant.call_args_list]


class _Handoff:
    completed_staff_user = None

    def attach(self, room: Any) -> None:
        return None

    async def aclose(self) -> None:
        return None

    def finalize_evidence(self) -> None:
        return None

    def grant_confirmed(self) -> None:
        return None

    def withdraw_ungranted(self) -> None:
        return None


def _ended_once(call: Entry, row: str, reason: str) -> None:
    assert call.ends == [row] and call.reason == reason
    assert call.runtime.ends == 1
    assert call.effects.count("ledger.settle") == 1
    assert len(call.binder.settled) == 1
    assert call.binder.settled[0][1].fields == {}  # usage missing: the full reservation
    assert call.shutdowns == ["call ended"]  # no backstop
    # nothing was registered for the ended call
    assert call.channels == [] and call.handoffs == []


STAGES = ("room_io", "activity")


@pytest.mark.parametrize("stage", STAGES)
async def test_a_start_that_raises_before_the_caller_is_there_ends_at_t03(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    call = Entry(monkeypatch, stage, present=False)
    await call.finished(call.start())
    await call.shut_down()
    _ended_once(call, "T03", "ai_unavailable")
    assert "frappe.call_log_end" not in call.effects  # never connected: no call log


@pytest.mark.parametrize("stage", STAGES)
async def test_a_start_that_raises_with_the_caller_in_the_room_ends_at_c15(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    call = Entry(monkeypatch, stage, present=True)
    await call.finished(call.start())
    await call.shut_down()
    _ended_once(call, "C15", "provider_error")
    assert call.effects.count("frappe.call_log_end") == 1
    assert GUEST in call.removed()


@pytest.mark.parametrize("stage", STAGES)
async def test_a_caller_who_joins_during_the_clean_up_gets_one_end(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    call = Entry(monkeypatch, stage, present=False)
    call.release.clear()
    task = call.start()
    await asyncio.wait_for(call.cleaning.wait(), 5)
    call.room.join()
    await _until(lambda: call.sup.machine.state == "ai_active")
    call.release.set()
    await call.finished(task)
    await call.shut_down()
    _ended_once(call, "C15", "provider_error")
    assert GUEST in call.removed()


async def test_a_caller_who_joins_after_the_failure_was_applied_adds_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call = Entry(monkeypatch, "activity", present=False)
    task = call.start()
    await _until(lambda: bool(call.ends), timeout=5)
    call.room.join()
    await call.finished(task)
    await call.shut_down()
    _ended_once(call, "T03", "ai_unavailable")


@pytest.mark.parametrize("stage", STAGES)
async def test_a_caller_who_leaves_during_the_clean_up_ends_it_normally(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    call = Entry(monkeypatch, stage, present=True)
    call.release.clear()
    task = call.start()
    await asyncio.wait_for(call.cleaning.wait(), 5)
    await _until(lambda: call.sup.machine.state == "ai_active")
    call.room.leave()
    await _until(lambda: call.sup.machine.ended)
    call.release.set()
    await call.finished(task)
    await call.shut_down()
    _ended_once(call, "C10", "guest_hangup")
    assert call.effects.count("frappe.call_log_end") == 1


async def test_a_spend_stop_during_the_clean_up_is_the_one_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call = Entry(monkeypatch, "activity", present=True)
    call.release.clear()
    task = call.start()
    await asyncio.wait_for(call.cleaning.wait(), 5)
    await _until(lambda: call.sup.machine.state == "ai_active")
    call.guard.stop("spend-ceiling")
    await _until(lambda: call.sup.machine.ended)
    call.release.set()
    await call.finished(task)
    await call.shut_down()
    _ended_once(call, "C16", "max_duration")


async def test_a_job_shutdown_during_the_clean_up_ends_and_settles_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call = Entry(monkeypatch, "activity", present=True)
    call.release.clear()
    task = call.start()
    await asyncio.wait_for(call.cleaning.wait(), 5)
    stopping = asyncio.ensure_future(call.shut_down())
    await asyncio.sleep(0.05)
    call.release.set()
    await stopping
    await call.finished(task)
    assert len(call.ends) <= 1 and call.runtime.ends == 1
    assert len(call.binder.settled) == 1
    assert call.binder.settled[0][1].fields == {}
    assert call.shutdowns == ["call ended"]
    assert call.channels == [] and call.handoffs == []


def test_the_first_sessions_loss_holds_only_while_no_session_is_attached() -> None:
    sup = SimpleNamespace(ai_session=None, machine=SimpleNamespace(state="ai_active"))
    lost = first_session_lost(sup)
    for state in call_wiring.SESSION_LOST_STATES:
        sup.machine.state = state
        assert lost()  # nothing was ever attached
    for state in ("connecting", "transferred", "staff_hold", "ended"):
        sup.machine.state = state
        assert not lost()
    sup.machine.state = "ai_active"
    sup.ai_session = object()  # a later session: this failure is not its loss
    assert not lost()
