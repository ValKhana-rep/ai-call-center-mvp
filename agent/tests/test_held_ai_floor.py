"""The held AI and the staff microphone: the join of the hold, the floor check and the grant.

The hold keeps the AI's track published, because the same session speaks again on it when nobody
answers (T31). So the floor check has to see that a published track is silent, and it must never see
that while a frame can still reach the caller. Everything here runs through the real entrypoint
under the SDK's own job runner: the real ``ModelSessionFactory``, ``AgentSession``, ``RoomIO``,
``ConversationHold``, ``LiveKitSupervisorPorts`` and ``CallSupervisor``, with a real audio source.
The model, the room and the server API are stand-ins; no network is used.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Callable
from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from livekit import rtc
from livekit.agents import llm, utils
from livekit.agents.voice.agent_activity import AgentActivity
from livekit.agents.voice.room_io._output import _ParticipantAudioOutput
from livekit.agents.voice.speech_handle import SpeechHandle

from receptionist import agent, model_session
from receptionist import call_contract as cc
from receptionist.call_state import CallStateSettings
from receptionist.config import ApiCredential
from receptionist.frappe_client import FrappeClient
from receptionist.handoff import ConversationHold
from receptionist.model_session import ModelSessionFactory
from receptionist.supervisor import CallSupervisor
from tests.conftest import BASE_URL
from tests.contract_fake import FakeSite
from tests.fake_realtime import (
    FakeRealtimeModel,
    FakeRealtimeSession,
    _audio_frame,
    fake_capabilities,
)
from tests.real_job import RealJob
from tests.test_entrypoint_wiring import CALL_KEY, _Binder, _binding
from tests.test_usage_aggregate import VOICE

GUEST = "guest-1"
STAFF = "staff-1"
REFUSED_MS = 150  # floor_verify_ms where no grant may come; the other cases keep the real 2 s


class _Provider(FakeRealtimeSession):  # type: ignore[misc]
    """Answers each requested reply at once with ``line_s`` seconds of audio."""

    line_s = 0.1

    def generate_reply(self, **kwargs: Any) -> asyncio.Future[llm.GenerationCreatedEvent]:
        fut: asyncio.Future[llm.GenerationCreatedEvent] = super().generate_reply(**kwargs)
        audio, event = self._generation(asked=True)
        if self.line_s:
            audio.send_nowait(_audio_frame(self.line_s))
        audio.close()
        fut.set_result(event)
        return fut

    def speak(self) -> Any:
        """A turn the provider starts itself. Returns its audio, open until the test closes it."""
        audio, event = self._generation(asked=False)
        self.emit("generation_created", event)
        return audio

    def call_tool(self, name: str, arguments: str) -> None:
        """A turn of the provider that says nothing and calls one tool."""
        messages = utils.aio.Chan[llm.MessageGeneration]()
        messages.close()
        calls = utils.aio.Chan[llm.FunctionCall]()
        calls.send_nowait(llm.FunctionCall(call_id="c1", name=name, arguments=arguments))
        calls.close()
        event = llm.GenerationCreatedEvent(
            message_stream=messages, function_stream=calls, user_initiated=False
        )
        self.emit("generation_created", event)

    def _generation(self, *, asked: bool) -> tuple[Any, llm.GenerationCreatedEvent]:
        text = utils.aio.Chan[str]()
        text.send_nowait("synthetic words")
        text.close()
        audio = utils.aio.Chan[rtc.AudioFrame]()
        modalities: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        modalities.set_result(["audio", "text"])
        messages = utils.aio.Chan[llm.MessageGeneration]()
        messages.send_nowait(
            llm.MessageGeneration(
                message_id=utils.shortuuid("m_"),
                text_stream=text,
                audio_stream=audio,
                modalities=modalities,
            )
        )
        messages.close()
        calls = utils.aio.Chan[llm.FunctionCall]()
        calls.close()
        return audio, llm.GenerationCreatedEvent(
            message_stream=messages, function_stream=calls, user_initiated=asked
        )


class _Model(FakeRealtimeModel):  # type: ignore[misc]
    def session(self, *, turn_detection_disabled: bool = False) -> _Provider:
        made = _Provider(self, turn_detection_disabled=turn_detection_disabled)
        self.created_sessions.append(made)
        return made


def _person(identity: str) -> Any:
    return SimpleNamespace(
        identity=identity,
        sid=f"PA_{identity}",
        name=identity,
        kind=rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD,
        track_publications={},
        attributes={},
        disconnect_reason=None,
    )


async def _until(true: Callable[[], Any], timeout_s: float = 5.0) -> None:
    async with asyncio.timeout(timeout_s):
        while not true():
            await asyncio.sleep(0.002)


class Rig:
    """One call of the real entrypoint, the guest in the room."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        site: FakeSite,
        credential: ApiCredential,
        trusted_credential: ApiCredential,
    ) -> None:
        self.sup: Any = None
        self.hold: Any = None
        self.factory: Any = None
        self.models: list[_Model] = []
        self.settings: dict[str, int] = {}
        self.events: list[str] = []  # frames given to the source and grants, in order
        self.at_grant: list[tuple[float, float, bool]] = []
        rig = self

        class Supervisor(CallSupervisor):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                rig.sup = self

        class Hold(ConversationHold):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                rig.hold = self

        class Factory(ModelSessionFactory):
            def __init__(self, **kwargs: Any) -> None:
                super().__init__(**kwargs)
                rig.factory = self

        def new_model() -> _Model:
            self.models.append(_Model(capabilities=fake_capabilities(supports_say=False)))
            return self.models[-1]

        def call_settings(values: dict[str, int]) -> CallStateSettings:
            return CallStateSettings.from_mapping({**values, **self.settings})

        settings = SimpleNamespace(
            frappe_base_url=BASE_URL,
            receptionist=credential,
            trusted_runtime=trusted_credential,
            frappe_timeout_seconds=5,
            business_timezone="UTC",
            handoff=None,
            voice=SimpleNamespace(provider="gemini-live"),
        )
        for name, value in {
            "install_log_redaction": lambda: None,
            "take_guest_context": lambda *args: None,
            "load_settings": lambda env=None: settings,
            "load_spend_settings": lambda provider: None,
            "build_voice": lambda settings, spend=None: SimpleNamespace(
                info=VOICE, new_model=new_model, session_options={}
            ),
            "call_binder": _Binder(_binding()),
            "FrappeClient": partial(FrappeClient, transport=site.transport()),
            "CallSupervisor": Supervisor,
            "ConversationHold": Hold,
            "ModelSessionFactory": Factory,
            "CallStateSettings": SimpleNamespace(from_mapping=call_settings),
        }.items():
            monkeypatch.setattr(agent, name, value)
        self.job = RealJob(monkeypatch, agent.receptionist_session, CALL_KEY)
        self.job.cut_entrypoint_wait(monkeypatch, 0.05)
        self.room: Any = self.job.room
        self._prepare_room()
        self.job.api.room.update_participant.side_effect = self._permission

    def _prepare_room(self) -> None:
        """``publish_track`` and ``unpublish_track`` keep the list as ``rtc.LocalParticipant``."""
        self.room.register_byte_stream_handler = lambda *args: None
        self.room.unregister_byte_stream_handler = lambda *args: None
        self.room.remote_participants[GUEST] = _person(GUEST)
        local = self.room.local_participant
        self.tracks: dict[str, Any] = local.track_publications
        published = 0

        async def publish(track: Any, _options: Any = None) -> Any:
            nonlocal published
            published += 1
            return self.publish(f"TR_{published}", track)

        async def unpublish(sid: str) -> None:
            self.tracks.pop(sid, None)

        local.publish_track, local.unpublish_track = publish, unpublish
        local.set_attributes = AsyncMock()

    def publish(self, sid: str, track: Any = None) -> Any:
        self.tracks[sid] = SimpleNamespace(
            sid=sid,
            kind=rtc.TrackKind.KIND_AUDIO,
            track=track,
            wait_for_subscription=AsyncMock(),
        )
        return self.tracks[sid]

    async def _permission(self, request: Any) -> None:
        if request.permission.can_publish:
            out = self.output
            self.events.append("grant")
            self.at_grant.append(
                (out._audio_source.queued_duration, out._pushed_duration, out._audio_buf.empty())
            )

    # -- what the tests read -------------------------------------------------------------------

    @property
    def session(self) -> Any:
        return self.sup.ai_session.session

    @property
    def output(self) -> _ParticipantAudioOutput:
        return self.factory.started[0].session._room_io._audio_output  # type: ignore[no-any-return]

    @property
    def provider(self) -> _Provider:
        return self.models[-1].created_sessions[-1]  # type: ignore[no-any-return]

    @property
    def state(self) -> str:
        return str(self.sup.machine.state)

    @property
    def floor(self) -> str:
        return str(self.sup.machine.ctx.floor)

    # -- the call ------------------------------------------------------------------------------

    async def up(self) -> None:
        """The AI has the call, its track is published and its greeting has played."""
        self.job.start()
        await _until(lambda: self.job.errors or (self.sup and self.sup.ai_session))
        assert not self.job.errors
        await _until(lambda: self.state == cc.STATE_AI_ACTIVE and self.tracks)
        source: Any = self.output._audio_source
        capture = source.capture_frame

        async def recorded(frame: Any) -> None:
            self.events.append("frame")
            await capture(frame)

        source.capture_frame = recorded
        await _until(lambda: self.provider.generate_reply_calls and self.quiet)

    @property
    def quiet(self) -> bool:
        return self.session.current_speech is None and self.output._pushed_duration == 0

    async def escalate(self, row: str) -> None:
        """Up to the moment before the staff member joins by ``row``."""
        if row == "T22":
            self.provider.line_s = 3.0  # the connecting line still plays
        await self.sup.escalate(live=True, recipients=1)
        if row == "T22":
            await _until(lambda: self.output._audio_source.queued_duration > 0)
            assert self.state == cc.STATE_ESCALATION_REQUESTED
        else:
            await _until(lambda: self.state == cc.STATE_INITIAL_HOLD)
            await _until(lambda: not self.hold._tasks)
            assert self.hold.held and self.quiet

    async def staff_join(self, identity: str = STAFF) -> None:
        assert await self.sup.admit_staff(identity)
        person = _person(identity)
        self.room.remote_participants[identity] = person
        self.room.emit("participant_connected", person)

    async def decided(self) -> None:
        await _until(lambda: self.floor == cc.FLOOR_STAFF or self.sup.machine.ended)

    async def assert_refused(self) -> None:
        """No grant, then the end the contract has for it (G06)."""
        await self.staff_join()
        await self.decided()
        assert "grant" not in self.events
        assert self.sup.machine.ended
        assert self.sup.machine.ctx.end_reason == "floor_unverifiable"

    async def close(self) -> None:
        self.job.ctx.shutdown()
        await self.job.finished()


@pytest.fixture
async def rig(
    monkeypatch: pytest.MonkeyPatch,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> AsyncIterator[Rig]:
    made = Rig(monkeypatch, site, credential, trusted_credential)
    yield made
    await made.close()


# --- 1. the transfer ----------------------------------------------------------------------------


@pytest.mark.parametrize("row", ["T22", "T32"])
async def test_staff_get_the_floor_from_a_held_ai_whose_track_stays_published(
    rig: Rig, row: str
) -> None:
    await rig.up()
    await rig.escalate(row)
    await rig.staff_join()
    await rig.decided()
    assert rig.sup.machine.ctx.end_reason is None
    assert rig.floor == cc.FLOOR_STAFF and rig.events.count("grant") == 1
    assert rig.hold.held and list(rig.tracks) == ["TR_1"]
    await rig.sup.submit(rig.sup.event(cc.EVENT_ADMISSION_COMPLETED))
    assert rig.state == cc.STATE_TRANSFERRED  # the call goes on, now without the AI
    assert rig.sup.ai_session is None and not rig.tracks


# --- 2. never two voices ------------------------------------------------------------------------


def _never() -> asyncio.Task[Any]:
    return asyncio.ensure_future(asyncio.Event().wait())


def _open_segment(rig: Rig) -> None:
    rig.output._pushed_duration = 0.1


def _waiting_frame(rig: Rig) -> None:
    # Not the channel the forwarding task reads, so the frame stays in it.
    rig.output._audio_buf = utils.aio.Chan[rtc.AudioFrame]()
    rig.output._audio_buf.send_nowait(_audio_frame(0.05))


def _buffered_rest(rig: Rig) -> None:
    rig.output._audio_bstream.push(b"\x00\x01" * 24)  # 1 ms: less than a frame


def _frame_in_hand(rig: Rig) -> None:
    rig.output._forwarding_idle.clear()


def _playout_wait(rig: Rig) -> None:
    rig.output._flush_task = _never()


def _source_queue(rig: Rig) -> None:
    source: Any = rig.output._audio_source

    async def feed() -> None:
        while not rig.sup.machine.ended:
            await source.capture_frame(_audio_frame(0.05))

    rig.output.feeding = asyncio.ensure_future(feed())  # type: ignore[attr-defined]


def _output_on(rig: Rig) -> None:
    rig.session.output.set_audio_enabled(True)


def _not_held(rig: Rig) -> None:
    rig.hold._on = False


def _interrupt_failed(rig: Rig) -> None:
    def fails(**_kwargs: Any) -> None:
        raise RuntimeError("synthetic: not interrupted")

    rig.session.interrupt = fails
    rig.hold.hold()  # nothing plays and no speech is left: only the failure says so


def _cut_speech(rig: Rig, *, generation_done: bool) -> None:
    speech = SpeechHandle.create()
    speech._authorize_generation()
    speech._cancel()
    if generation_done:
        speech._mark_generation_done()
    rig.session._activity._current_speech = speech  # not done: its tool is still open


def _interrupted_speech_still_generating(rig: Rig) -> None:
    _cut_speech(rig, generation_done=False)


def _foreign_track(rig: Rig) -> None:
    rig.publish("TR_other")


def _no_session(rig: Rig) -> None:
    rig.sup._ai = None


def _publish_unanswered(rig: Rig) -> None:
    # A session being started: the room has the track before ``publish_track`` has returned it.
    rig.output._publication = None


def _name_gone(rig: Rig) -> None:
    rig.output.__dict__["_audio_buf_was"] = rig.output.__dict__.pop("_audio_buf")


@pytest.mark.parametrize(
    "fault",
    [
        _open_segment,
        _waiting_frame,
        _buffered_rest,
        _frame_in_hand,
        _playout_wait,
        _source_queue,
        _output_on,
        _not_held,
        _interrupt_failed,
        _interrupted_speech_still_generating,
        _foreign_track,
        _no_session,
        _publish_unanswered,
        _name_gone,
    ],
)
async def test_staff_are_not_granted_while_the_ai_may_be_heard(
    rig: Rig, fault: Callable[[Rig], None]
) -> None:
    rig.settings["floor_verify_ms"] = REFUSED_MS
    await rig.up()
    await rig.escalate("T32")
    fault(rig)
    await rig.assert_refused()


async def test_an_interrupt_that_failed_leaves_a_speech_that_still_holds_the_track(
    rig: Rig,
) -> None:
    """The output is off, but a generation takes its audio output when it starts: the old one
    still has the way to the track. Nothing plays at the check; a frame could come later."""
    rig.settings["floor_verify_ms"] = REFUSED_MS
    await rig.up()
    audio = rig.provider.speak()
    await _until(lambda: rig.session.current_speech is not None)
    old = rig.session.current_speech

    def fails(**_kwargs: Any) -> None:
        raise RuntimeError("synthetic: not interrupted")

    rig.session.interrupt = fails
    await rig.sup.escalate(live=True, recipients=1)
    await rig.sup.submit(rig.sup.event(cc.EVENT_AI_LINE_DONE))
    await _until(lambda: not rig.hold._tasks)
    assert rig.state == cc.STATE_INITIAL_HOLD and rig.session.output.audio_enabled is False
    assert rig.session.current_speech is old and rig.output._pushed_duration == 0
    await rig.assert_refused()
    audio.close()


async def test_a_session_being_started_in_the_room_is_not_silent(rig: Rig) -> None:
    rig.settings["floor_verify_ms"] = REFUSED_MS
    await rig.up()
    await rig.escalate("T32")
    extra = await rig.factory.start()  # published, not the call's AI
    await _until(lambda: len(rig.tracks) == 2)
    rig.hold.hold()  # the start released the hold
    await _until(lambda: not rig.hold._tasks)
    await rig.assert_refused()
    await extra.aclose()


async def test_a_release_between_the_check_and_the_grant_stops_the_grant(rig: Rig) -> None:
    """The check was good, then the hold is released before T40 runs (a release owed since an
    earlier staff member left). The microphone stays off; the admission has failed."""
    await rig.up()
    await rig.escalate("T32")
    verify = rig.sup._floor.verify_silent

    async def then_released(role: str, timeout_ms: int) -> bool:
        ok: bool = await verify(role, timeout_ms)
        if role == cc.FLOOR_AI and ok:
            rig.hold.release()
        return ok

    rig.sup._floor.verify_silent = then_released
    await rig.staff_join()
    await _until(lambda: rig.state != cc.STATE_STAFF_ADMITTING)
    await _until(lambda: rig.job.api.room.remove_participant.await_count)
    assert "grant" not in rig.events
    assert rig.state == cc.STATE_INITIAL_HOLD


@pytest.mark.parametrize("how", ["missing", "raises", "none"])
async def test_every_private_name_that_cannot_be_read_is_not_silent(rig: Rig, how: str) -> None:
    await rig.up()
    await rig.escalate("T32")
    session, output, tracks = rig.session, rig.output, list(rig.tracks.values())
    silent = partial(model_session.held_ai_silent, rig.hold, session, tracks)
    assert silent() is True

    class Raises:
        def __getattr__(self, name: str) -> Any:
            raise RuntimeError("synthetic")

        def __eq__(self, other: object) -> bool:
            raise RuntimeError("synthetic")

        __hash__ = None  # type: ignore[assignment]

    names = [(session, "_room_io"), (session._room_io, "_audio_output")]
    names += [(output, name) for name in OUTPUT_NAMES]
    for owner, name in names:
        if how == "none" and name == "_flush_task":
            continue  # None is its value before the first playout
        real = owner.__dict__.pop(name)
        if how != "missing":
            owner.__dict__[name] = Raises() if how == "raises" else None
        try:
            assert silent() is False, name
        finally:
            owner.__dict__[name] = real
        assert silent() is True


async def test_an_interrupted_speech_whose_generation_is_done_is_over(rig: Rig) -> None:
    await rig.up()
    await rig.escalate("T32")
    _cut_speech(rig, generation_done=True)
    await rig.staff_join()
    await rig.decided()
    assert rig.floor == cc.FLOOR_STAFF and rig.sup.machine.ctx.end_reason is None


@pytest.mark.parametrize("row", ["T22", "T32"])
async def test_a_tool_still_open_does_not_end_the_call_and_its_result_makes_no_sound(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, row: str
) -> None:
    """P-450: the tool began before the hold and is open 3 s after the join."""
    asked, answer = asyncio.Event(), asyncio.Event()
    call = FrappeClient.call

    async def slow(self: FrappeClient, method: str, *args: Any, **kwargs: Any) -> Any:
        if method == "kb.search_kb":
            asked.set()
            await answer.wait()
        return await call(self, method, *args, **kwargs)

    monkeypatch.setattr(FrappeClient, "call", slow)
    await rig.up()
    rig.provider.call_tool("search_kb", '{"query": "waiting time"}')
    await asyncio.wait_for(asked.wait(), 5)
    await rig.sup.escalate(live=True, recipients=1)
    if row == "T32":
        await rig.sup.submit(rig.sup.event(cc.EVENT_AI_LINE_DONE))
    await rig.staff_join()
    await asyncio.sleep(3)
    assert rig.sup.machine.ctx.end_reason is None
    assert rig.floor == cc.FLOOR_STAFF and rig.events.count("grant") == 1
    answer.set()  # the late result, and a turn the provider starts after it
    later = rig.provider.speak()
    later.send_nowait(_audio_frame(0.2))
    later.close()
    await asyncio.sleep(0.3)
    assert rig.events[-1] == "grant" and rig.output._audio_source.queued_duration == 0


# --- 3. the order, with real frames -------------------------------------------------------------


async def test_speech_cut_in_the_middle_ends_before_the_grant(rig: Rig) -> None:
    await rig.up()
    audio = rig.provider.speak()
    for _ in range(40):
        audio.send_nowait(_audio_frame(0.05))
    source = rig.output._audio_source
    await _until(lambda: source.queued_duration > 0.1)
    go = asyncio.Event()
    interrupt = rig.session.interrupt

    async def late(**kwargs: Any) -> None:
        await go.wait()
        await interrupt(**kwargs)

    rig.session.interrupt = late
    await rig.sup.escalate(live=True, recipients=1)
    await rig.staff_join()  # T22: held, but the old speech still plays
    await _until(lambda: rig.hold.held)
    before = rig.events.count("frame")
    await asyncio.sleep(0.15)
    assert rig.events.count("frame") > before and source.queued_duration > 0
    assert "grant" not in rig.events and rig.state == cc.STATE_STAFF_ADMITTING
    go.set()
    # Before the rest of the 2 s of speech could have played out: it was cut.
    await _until(lambda: "grant" in rig.events, 1.5)
    assert rig.at_grant == [(0.0, 0, True)]  # the queue had ended when the update was sent
    for _ in range(4):  # the provider goes on: nothing of it reaches the track
        audio.send_nowait(_audio_frame(0.05))
    later = rig.provider.speak()
    later.send_nowait(_audio_frame(0.2))
    later.close()
    await asyncio.sleep(0.1)
    assert rig.events[-1] == "grant" and source.queued_duration == 0


# --- 4. nobody answers --------------------------------------------------------------------------


async def test_the_ai_speaks_again_on_the_same_track_and_a_second_transfer_works(
    rig: Rig,
) -> None:
    rig.settings |= {"initial_hold_max_ms": 1000, "invite_renotify_ms": 9000}
    await rig.up()
    await rig.escalate("T32")
    held, frames = rig.session, rig.events.count("frame")
    await _until(lambda: rig.state == cc.STATE_AI_ACTIVE)
    assert rig.session is held and rig.session.output.audio_enabled is True
    assert list(rig.tracks) == ["TR_1"] and not rig.hold.held
    await _until(lambda: rig.events.count("frame") > frames)  # the recovery line
    await _until(lambda: rig.quiet)
    rig.room.remote_participants.pop(STAFF, None)
    await rig.escalate("T32")
    await rig.staff_join()
    await rig.decided()
    assert rig.floor == cc.FLOOR_STAFF and rig.events[-1] == "grant"
    assert list(rig.tracks) == ["TR_1"] and len(rig.models) == 1


# --- the pinned SDK -----------------------------------------------------------------------------

OUTPUT_NAMES = (
    "_publication",
    "_pushed_duration",
    "_audio_buf",
    "_audio_bstream",
    "_forwarding_idle",
    "_flush_task",
    "_audio_source",
)


async def test_the_private_sdk_names_the_floor_check_relies_on_are_still_there(rig: Rig) -> None:
    """``model_session.held_ai_silent`` is the one user; a pinned SDK change fails here."""
    await rig.up()
    assert rig.session._room_io._audio_output is rig.output
    for name in OUTPUT_NAMES:
        assert name in rig.output.__dict__, name
    assert isinstance(SpeechHandle.create()._generations, list)
    assert rig.output._audio_buf.empty() is True
    assert rig.output._audio_bstream.buffered_duration == 0
    assert rig.output._forwarding_idle.is_set() is True
    assert rig.output._audio_source.queued_duration == 0
    # A generation takes the audio output when it starts, and never while output is off: this is
    # why a speech must be over, and why none that starts in the hold can reach the track.
    line = "audio_output = self._session.output.audio if self._session.output.audio_enabled else"
    for task in ("_realtime_generation_task_impl", "_tts_task_impl", "_pipeline_reply_task_impl"):
        assert line in inspect.getsource(getattr(AgentActivity, task)), task
