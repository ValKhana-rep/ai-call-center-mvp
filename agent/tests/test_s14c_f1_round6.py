"""S1-4c F1, fix round 6.

A: a charge past the ceiling during the staff part holds the stop back and silences at once, also
when no other AI session is open and nothing happens afterwards.

B: a start that raises after the SDK began is not "no session": its usage is missing and charged,
what the SDK left is closed, and a retry starts only when it is silent or gone. The B cases run the
pinned SDK's real ``AgentSession``, ``RoomIO`` and activity, with a fake realtime model and room.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from collections import defaultdict
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from livekit import rtc
from livekit.agents import Agent, AgentSession
from livekit.agents.voice.room_io import RoomIO, RoomOptions

from receptionist import call_contract as cc
from receptionist import model_session
from receptionist.model_session import ModelSessionFactory
from tests.fake_realtime import FakeRealtimeModel, FakeRealtimeSession
from tests.test_s14c_f1_round4 import Call, Sdk, _low, _until, sdk
from tests.test_s14c_f1_round5 import STAFF_STATES, _goes_on, _staff_call
from tests.test_supervisor import GUEST, settle

__all__ = ["sdk"]  # the fixture


# --- A: the charge alone -----------------------------------------------------------------------


@pytest.mark.parametrize("state", STAFF_STATES)
@pytest.mark.parametrize("path", ["unfinished", "session_closed"])
async def test_a_charge_alone_silences_and_is_remembered(sdk: Sdk, state: str, path: str) -> None:
    call = Call(sdk, **_low())
    old = await _staff_call(call, state, charge=False)
    assert call.charged == 0
    old.input.enabled = old.output.enabled = True
    if path == "unfinished":
        call.guard.charge_unfinished(old)  # the only live session
    else:
        old.realtime.emit("generation_created", None)
        call.guard.session_closed(old)  # its worst case, at its close
    assert old.silent
    assert call.guard._held_back == "spend-ceiling"
    await settle()
    _goes_on(call, state)
    old.close_gate.set()
    await call.staff_leave()
    await _until(lambda: bool(call.binder.settled))
    assert call.ends == ["C16"] and len(sdk.started) == 1


# --- B: the pinned SDK's own start -------------------------------------------------------------


class Room:
    """What RoomIO needs of a room: listeners, stream handlers, one participant, tracks."""

    name = "test-room"

    def __init__(self) -> None:
        self.listeners: dict[str, list[Callable[..., None]]] = defaultdict(list)
        self.handlers: set[str] = set()
        self.published: dict[str, str] = {}
        self.publishes = 0
        self.unpublish_error = False
        self.local_participant = SimpleNamespace(
            identity="agent",
            publish_track=self._publish,
            unpublish_track=self._unpublish,
            register_rpc_method=lambda *_a, **_k: None,
            set_attributes=self._set_attributes,
        )
        self.remote_participants = {
            GUEST: SimpleNamespace(
                identity=GUEST,
                kind=rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD,
                attributes={},
                track_publications={},
                disconnect_reason=None,
                sid="PA_guest",
                name=GUEST,
                _info=SimpleNamespace(client_protocol=0),
            )
        }

    def isconnected(self) -> bool:
        return True

    def on(self, event: str, callback: Callable[..., None]) -> None:
        self.listeners[event].append(callback)

    def off(self, event: str, callback: Callable[..., None]) -> None:
        if callback in self.listeners[event]:
            self.listeners[event].remove(callback)

    def register_byte_stream_handler(self, topic: str, _handler: Any) -> None:
        self.handlers.add(topic)

    def unregister_byte_stream_handler(self, topic: str) -> None:
        self.handlers.discard(topic)

    def register_text_stream_handler(self, topic: str, _handler: Any) -> None:
        self.handlers.add(topic)

    def unregister_text_stream_handler(self, topic: str) -> None:
        self.handlers.discard(topic)

    async def _set_attributes(self, _attributes: Any) -> None:
        return None

    async def _publish(self, track: Any, _options: Any = None) -> Any:
        self.publishes += 1
        sid = f"TR_{self.publishes}"
        self.published[sid] = track.name

        async def subscribed() -> None:
            return None

        return SimpleNamespace(sid=sid, wait_for_subscription=subscribed)

    async def _unpublish(self, sid: str) -> None:
        if self.unpublish_error:
            raise RuntimeError("unpublish failed")
        self.published.pop(sid, None)

    @property
    def listener_count(self) -> int:
        return sum(len(items) for items in self.listeners.values())


class _Model(FakeRealtimeModel):  # type: ignore[misc]
    """The first session fails its bring-up after the output track is published."""

    def __init__(self, room: Room, *, fail: bool) -> None:
        super().__init__()
        self._room = room
        self._fail = fail

    def session(self, *, turn_detection_disabled: bool = False) -> FakeRealtimeSession:
        made = super().session(turn_detection_disabled=turn_detection_disabled)
        if self._fail:
            room = self._room

            async def fail_after_publish(*_args: Any, **_kwargs: Any) -> None:
                await _until(lambda: bool(room.published))
                raise RuntimeError("no model")

            made._update_session = fail_after_publish
        return made


class Real:
    """A call whose recovery sessions are real SDK sessions on a fake room and model."""

    def __init__(self, sdk: Sdk, stage: str | None, **spend: Any) -> None:
        self.call = Call(sdk, **spend)
        self.room = Room()
        self.stage = stage  # where the next start fails: None, "room_io" or "activity"
        self.sessions: list[AgentSession[Any]] = []
        self.models: list[_Model] = []
        self.agents: list[Agent] = []

    def use_the_sdk(self, monkeypatch: pytest.MonkeyPatch, real: tuple[Any, Any]) -> None:
        """From here every start is the pinned SDK's own."""
        monkeypatch.setattr(model_session, "AgentSession", real[0])
        monkeypatch.setattr(model_session, "start_session", real[1])
        factory = self.call.factory
        factory._room = self.room  # type: ignore[assignment]

        def new_model() -> _Model:
            model = _Model(self.room, fail=self.stage == "activity")
            self.models.append(model)
            return model

        def make_agent(model: Any, _seed: Any) -> Agent:
            agent = Agent(instructions="test", llm=model)
            if self.stage == "room_io":
                # the SDK refuses it after RoomIO has started, before any activity
                agent._activity = SimpleNamespace()  # type: ignore[assignment]
            self.stage = None  # only the next start fails
            self.agents.append(agent)
            return agent

        attach = factory._attach_usage

        def recording_attach(session: Any) -> None:
            self.sessions.append(session)
            attach(session)

        factory._new_model = new_model
        factory._make_agent = make_agent
        factory._attach_usage = recording_attach

    async def close(self) -> None:
        for session in self.sessions:
            await session.aclose()


def _sdk_start() -> tuple[Any, Any]:
    """The names the factory starts a session with, as they are now."""
    names = ("AgentSession", "start_session")
    first, second = (getattr(model_session, name) for name in names)
    return first, second


@pytest.fixture
def real_sdk() -> tuple[Any, Any]:
    """Taken before the ``sdk`` fixture replaces them."""
    return _sdk_start()


async def _recover(
    real_sdk: tuple[Any, Any],
    sdk: Sdk,
    monkeypatch: pytest.MonkeyPatch,
    stage: str | None,
    **spend: Any,
) -> Real:
    real = Real(sdk, stage, **spend)
    # the call up to the staff's part runs on the fake SDK (again, after an earlier real call)
    fakes = sdk.__dict__.setdefault("fakes", _sdk_start())
    monkeypatch.setattr(model_session, "AgentSession", fakes[0])
    monkeypatch.setattr(model_session, "start_session", fakes[1])
    await real.call.reach("transferred")
    real.use_the_sdk(monkeypatch, real_sdk)
    return real


def _sdk_tasks() -> set[str]:
    names = set()
    for task in asyncio.all_tasks():
        frame = getattr(task.get_coro(), "cr_code", None)
        if frame is not None and "livekit/agents/voice" in frame.co_filename and not task.done():
            names.add(task.get_coro().__qualname__)  # type: ignore[union-attr]
    return names


@pytest.mark.parametrize("stage", ["room_io", "activity"])
async def test_a_failed_start_leaves_nothing_and_the_retry_has_one_voice(
    real_sdk: tuple[Any, Any], sdk: Sdk, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    # what a running session holds, for comparison
    control = await _recover(real_sdk, sdk, monkeypatch, None)
    await control.call.staff_leave()
    await _until(lambda: control.call.sup.machine.state == cc.STATE_AI_ACTIVE)
    await _until(lambda: bool(control.room.published))
    await asyncio.sleep(0.05)
    running = (control.room.listener_count, len(control.room.published), _sdk_tasks())
    await control.close()
    control.room.published.clear()
    await asyncio.sleep(0.05)

    real = await _recover(real_sdk, sdk, monkeypatch, stage)
    call = real.call
    await call.staff_leave()
    await _until(lambda: call.sup.machine.state == cc.STATE_AI_ACTIVE, timeout=5)
    await asyncio.sleep(0.05)
    failed, retry = real.sessions
    assert call.ports.audits.count("recovery.start_failed") == 1
    # one voice, and nothing of the failed attempt: the same as one running session
    assert failed.input.audio_enabled is False and failed.output.audio_enabled is False
    assert (real.room.listener_count, len(real.room.published), _sdk_tasks()) == running
    if stage == "activity":
        assert real.models[0].active_session.closed
    assert retry.output.audio_enabled and call.sup._unsilenced == 0
    assert call.guard._live == [retry]
    assert call.charged == pytest.approx(call.reserve)  # the failed attempt, once
    await call.hang_up()
    await _until(lambda: bool(call.binder.settled))
    assert call.aggregate().fields == {}  # missing: the full reservation settles
    assert call.charged == pytest.approx(call.reserve)
    await real.close()


class _Broken:
    """Makes a part of the failed attempt's cleanup hang or raise."""

    def __init__(self, how: str) -> None:
        self.how = how
        self.release = asyncio.Event()

    async def __call__(self, *_args: Any, **_kwargs: Any) -> None:
        if self.how == "hangs":
            await self.release.wait()
        raise RuntimeError("cleanup failed")


@pytest.mark.parametrize("how", ["hangs", "raises"])
@pytest.mark.parametrize("silent", [True, False])
async def test_a_cleanup_that_fails_is_bounded_and_never_makes_a_second_voice(
    real_sdk: tuple[Any, Any],
    sdk: Sdk,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
    silent: bool,
) -> None:
    broken = _Broken(how)
    monkeypatch.setattr(model_session, "START_CLEANUP_LIMIT_S", 0.3)
    monkeypatch.setattr(RoomIO, "aclose", broken.__call__)
    if not silent:

        def no_switch(*_args: Any) -> None:
            raise RuntimeError("no audio switch")

        from livekit.agents.voice.io import AgentInput

        real_switch = AgentInput.set_audio_enabled

        def first_only(self: Any, enabled: bool) -> None:
            if not enabled:
                no_switch()
            real_switch(self, enabled)

        monkeypatch.setattr(AgentInput, "set_audio_enabled", first_only)
    real = await _recover(real_sdk, sdk, monkeypatch, "activity")
    call = real.call
    loop = asyncio.get_running_loop()
    started = loop.time()
    await call.staff_leave()
    if silent:
        await _until(lambda: call.sup.machine.state == cc.STATE_AI_ACTIVE, timeout=5)
        assert len(real.sessions) == 2 and call.sup._unsilenced == 0
    else:
        await _until(lambda: call.sup.machine.ended, timeout=5)
        assert len(real.sessions) == 1  # no second voice
        assert call.ends == ["T65"]
        assert call.sup.machine.ctx.end_reason == "recovery_failed"
    assert loop.time() - started < 3
    assert not real.room.published or silent
    if not silent:
        await _until(lambda: bool(call.binder.settled))
        assert call.aggregate().fields == {}
    assert call.charged == pytest.approx(call.reserve)
    broken.release.set()
    with contextlib.suppress(Exception):
        await real.close()


async def test_a_failed_start_that_is_gone_is_retried_even_if_a_switch_failed(
    real_sdk: tuple[Any, Any], sdk: Sdk, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livekit.agents.voice.io import AgentInput

    real_switch = AgentInput.set_audio_enabled

    def cannot_switch_off(self: Any, enabled: bool) -> None:
        if not enabled:
            raise RuntimeError("no audio switch")
        real_switch(self, enabled)

    monkeypatch.setattr(AgentInput, "set_audio_enabled", cannot_switch_off)
    real = await _recover(real_sdk, sdk, monkeypatch, "activity")
    call = real.call
    await call.staff_leave()
    await _until(lambda: call.sup.machine.state == cc.STATE_AI_ACTIVE, timeout=5)
    assert len(real.sessions) == 2 and call.sup._unsilenced == 0
    await real.close()


async def test_a_hung_activity_close_is_bounded(
    real_sdk: tuple[Any, Any], sdk: Sdk, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livekit.agents.voice.agent_activity import AgentActivity

    broken = _Broken("hangs")
    monkeypatch.setattr(model_session, "START_CLEANUP_LIMIT_S", 0.3)
    original = AgentActivity.aclose
    monkeypatch.setattr(AgentActivity, "aclose", broken.__call__)
    real = await _recover(real_sdk, sdk, monkeypatch, "activity")
    call = real.call
    await call.staff_leave()
    await _until(lambda: call.sup.machine.state == cc.STATE_AI_ACTIVE, timeout=5)
    failed, retry = real.sessions
    assert failed.output.audio_enabled is False and retry.output.audio_enabled
    assert len(real.room.published) == 1  # only the retry's track
    assert call.guard._live == [failed, retry]  # not known to be gone
    broken.release.set()
    monkeypatch.setattr(AgentActivity, "aclose", original)
    await real.close()


async def test_a_blocked_failed_start_with_a_remembered_stop_ends_max_duration(
    real_sdk: tuple[Any, Any], sdk: Sdk, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = await _recover(real_sdk, sdk, monkeypatch, "activity", **_low())
    call = real.call
    real.stage = "activity"
    monkeypatch.setattr(RoomIO, "aclose", _Broken("raises").__call__)
    from livekit.agents.voice.io import AgentInput

    def no_switch(self: Any, enabled: bool) -> None:
        raise RuntimeError("no audio switch")

    monkeypatch.setattr(AgentInput, "set_audio_enabled", no_switch)
    await call.staff_leave()
    await _until(lambda: call.sup.machine.ended, timeout=5)
    assert len(real.sessions) == 1 and call.ends == ["C16"]
    assert call.sup.machine.ctx.end_reason == "max_duration"


async def test_a_start_cancelled_by_the_shutdown_is_cleaned_missing_and_charged(
    real_sdk: tuple[Any, Any], sdk: Sdk, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = await _recover(real_sdk, sdk, monkeypatch, None)
    call = real.call
    original = FakeRealtimeSession._update_session

    async def never(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(FakeRealtimeSession, "_update_session", never)
    await call.staff_leave()
    await _until(lambda: bool(real.room.published))
    await call.shutdown()
    monkeypatch.setattr(FakeRealtimeSession, "_update_session", original)
    (failed,) = real.sessions
    assert failed.input.audio_enabled is False and failed.output.audio_enabled is False
    assert real.room.published == {} and real.room.listener_count == 0
    assert real.room.handlers == set()
    assert real.models[0].active_session.closed
    assert call.aggregate().fields == {}
    assert call.charged == pytest.approx(call.reserve)


async def test_the_first_start_that_raises_is_cleaned_missing_and_charged(
    real_sdk: tuple[Any, Any], sdk: Sdk, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Real(sdk, "activity")
    real.use_the_sdk(monkeypatch, real_sdk)
    with pytest.raises(RuntimeError):
        await real.call.factory.start()
    (failed,) = real.sessions
    assert failed.input.audio_enabled is False and failed.output.audio_enabled is False
    assert real.room.published == {} and real.room.listener_count == 0
    assert real.call.ledger.aggregate().fields == {}
    assert real.call.charged == pytest.approx(real.call.reserve)


async def test_an_exception_before_the_sdk_start_runs_no_session(
    real_sdk: tuple[Any, Any], sdk: Sdk, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = await _recover(real_sdk, sdk, monkeypatch, None)
    call = real.call
    make_agent = call.factory._make_agent
    failures = [True]

    def failing(model: Any, seed: Any) -> Agent:
        if failures:
            failures.pop()
            raise RuntimeError("no agent")
        return make_agent(model, seed)

    call.factory._make_agent = failing
    await call.staff_leave()
    await _until(lambda: call.sup.machine.state == cc.STATE_AI_ACTIVE, timeout=5)
    assert call.charged == 0
    assert "missing" not in str(call.ledger.aggregate().fields)
    assert call.ledger.aggregate().fields != {}
    await real.close()


def test_the_private_sdk_names_the_cleanup_relies_on_are_still_there() -> None:
    """``model_session.close_failed_start`` is the one user; a pinned SDK change fails here."""

    async def check() -> None:
        session: AgentSession[None] = AgentSession()
        for name in (
            "_room_io",
            "_activity",
            "_next_activity",
            "_forward_audio_atask",
            "_started",
        ):
            assert hasattr(session, name), name
        room_io = RoomIO(
            agent_session=session,
            room=Room(),  # type: ignore[arg-type]
            options=RoomOptions(text_input=False, text_output=False),
        )
        assert hasattr(room_io, "_audio_output")
        from livekit.agents.voice.room_io._output import _ParticipantAudioOutput

        assert "self._publication" in inspect.getsource(_ParticipantAudioOutput.__init__)
        # why session.aclose() is not enough: it does nothing before the start finished
        assert "if not self._started:\n                return" in inspect.getsource(
            AgentSession._aclose_locked
        )

    asyncio.run(check())


def test_the_factory_takes_the_cleanup_hooks() -> None:
    parameters = inspect.signature(ModelSessionFactory.__init__).parameters
    assert {"on_start_failed", "on_start_gone"} <= set(parameters)
