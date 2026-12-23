"""The caller hears "I am connecting you" before the hold (T10), and "nobody can join" when no staff
member is available (T11).

Both lines are asked for while the ``escalate`` tool call is still open. Gemini answers nothing
while a blocking tool call is open, the plugin gives up on a ``generate_reply`` after 5 s
(livekit-plugins-google 1.8.12, realtime_api.py:970), and the SDK sends the tool's result only when
no speech is current or queued (livekit-agents 1.8.12, agent_activity.py:5044): a line asked for
from inside the tool waits for the result, and the result waits for the line. So the line travels
in the tool result, and the model's own reply to that result is the line.

The first part runs the pinned SDK's real ``AgentSession``, activity, tool execution and speech
queue, the real supervisor, gate, speaker, hold and ``escalate`` tool. Only the provider (which
answers nothing while a call is open), the audio output and Frappe are fakes. No network.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from types import SimpleNamespace
from typing import Any

import pytest
from livekit import rtc
from livekit.agents import AgentSession, llm, utils

from receptionist import call_contract as cc
from receptionist.agent import Receptionist, receptionist_session
from receptionist.call_state import CallStateSettings
from receptionist.call_wiring import EscalationMap, SupervisorEscalationGate
from receptionist.handoff import ConversationHold
from receptionist.say_lines import (
    LINE_INSTRUCTIONS,
    LINE_NO_RECIPIENTS_TWIN,
    TOOL_LINE_TAIL,
    LineSpeaker,
)
from receptionist.supervisor import CallSupervisor
from receptionist.tools import HANDOFF_MESSAGES
from tests.fake_io import FakeAudioOutput
from tests.fake_realtime import (
    FakeRealtimeModel,
    FakeRealtimeSession,
    _audio_frame,
    fake_capabilities,
)
from tests.test_s14c_f1_endings import LogSession, Model, Ports
from tests.test_s14c_pr_b_round1 import ESCALATE, TICKET, Router, committed
from tests.test_say_lines import FakeAgentSession, FakeHandle, Harness, settle
from tests.test_supervisor import CALL_KEY, GUEST, _connected

CONNECTING = "I am connecting you with the front desk now, please stay on the line."
NOBODY = "Nobody from the front desk can join right now."
GIVE_UP_S = 5.0  # the plugin's own limit for a generate_reply (realtime_api.py:970)


async def eventually(condition: Callable[[], bool], timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "the condition was never reached"
        await asyncio.sleep(0.005)


class Answer:
    """One turn of the provider: the words it speaks, how long, and the tools it calls."""

    def __init__(self, text: str = "", *, seconds: float = 0.3, tool: str | None = None) -> None:
        self.text = text
        self.seconds = seconds
        self.tool = tool


class BlockingToolsSession(FakeRealtimeSession):  # type: ignore[misc]
    """A provider with blocking tools: while a call is open it answers nothing, and a tool result
    starts its next turn (``auto_tool_reply_generation``, as the Google plugin declares)."""

    def __init__(self, model: Any, answers: Sequence[Answer], **kwargs: Any) -> None:
        super().__init__(model, **kwargs)
        self.answers = list(answers)
        self.open_calls: set[str] = set()
        self.results: list[str] = []
        self._turns = 0

    def turn(self, answer: Answer, arguments: dict[str, Any] | None = None) -> None:
        """A turn the provider starts itself."""
        self.emit("generation_created", self._generation(answer, arguments, asked=False))

    def generate_reply(self, **kwargs: Any) -> asyncio.Future[llm.GenerationCreatedEvent]:
        fut: asyncio.Future[llm.GenerationCreatedEvent] = super().generate_reply(**kwargs)

        def give_up() -> None:
            if not fut.done():
                fut.set_exception(llm.RealtimeError("generate_reply timed out"))

        if self.open_calls:
            asyncio.get_running_loop().call_later(GIVE_UP_S, give_up)
        else:
            fut.set_result(self._generation(Answer("a requested reply"), None, asked=True))
        return fut

    async def update_chat_ctx(self, chat_ctx: llm.ChatContext) -> None:
        await super().update_chat_ctx(chat_ctx)
        for item in chat_ctx.items:
            if isinstance(item, llm.FunctionCallOutput) and item.call_id in self.open_calls:
                self.open_calls.discard(item.call_id)
                self.results.append(item.output)
                if self.answers:
                    asyncio.get_running_loop().call_soon(self.turn, self.answers.pop(0))

    def _generation(
        self, answer: Answer, arguments: dict[str, Any] | None, *, asked: bool
    ) -> llm.GenerationCreatedEvent:
        self._turns += 1
        messages = utils.aio.Chan[llm.MessageGeneration]()
        calls = utils.aio.Chan[llm.FunctionCall]()
        if answer.text:
            text = utils.aio.Chan[str]()
            audio = utils.aio.Chan[Any]()
            modalities: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
            modalities.set_result(["audio", "text"])
            messages.send_nowait(
                llm.MessageGeneration(
                    message_id=f"message-{self._turns}",
                    text_stream=text,
                    audio_stream=audio,
                    modalities=modalities,
                )
            )
            text.send_nowait(answer.text)
            text.close()
            audio.send_nowait(_audio_frame(answer.seconds))
            audio.close()
        messages.close()
        if answer.tool is not None:
            call_id = f"call-{self._turns}"
            self.open_calls.add(call_id)
            calls.send_nowait(
                llm.FunctionCall(
                    call_id=call_id, name=answer.tool, arguments=json.dumps(arguments or {})
                )
            )
        calls.close()
        return llm.GenerationCreatedEvent(
            message_stream=messages,
            function_stream=calls,
            user_initiated=asked,
            response_id=f"response-{self._turns}",
        )


class BlockingToolsModel(FakeRealtimeModel):  # type: ignore[misc]
    def __init__(self, answers: Sequence[Answer]) -> None:
        super().__init__(
            capabilities=fake_capabilities(
                message_truncation=False,
                manual_function_calls=False,
                per_response_tool_choice=False,
                supports_say=False,
            )
        )
        self._answers = answers

    def session(self, *, turn_detection_disabled: bool = False) -> BlockingToolsSession:
        made = BlockingToolsSession(
            self, self._answers, turn_detection_disabled=turn_detection_disabled
        )
        self.created_sessions.append(made)
        return made


class ClockPorts(Ports):
    """The supervisor's ports on the real clock (from 1 s, when the caller connected). The hold is
    the real one, and the instants of the escalation and of the hold are kept."""

    def __init__(self) -> None:
        super().__init__()
        self._start = time.monotonic()
        self.hold: Callable[[], None] = lambda: None
        self.escalated_at: int | None = None
        self.hold_at: int | None = None

    def now_ms(self) -> int:
        return 1_000 + int((time.monotonic() - self._start) * 1000)

    def audit(self, name: str) -> None:
        super().audit(name)
        if name == "escalation.requested":
            self.escalated_at = self.now_ms()

    async def effect(self, name: str) -> None:
        if name == "ai.hold":
            self.hold_at = self.now_ms()
            self.hold()
        await super().effect(name)

    @property
    def wait_ms(self) -> int:
        """From the escalation to the hold."""
        assert self.escalated_at is not None and self.hold_at is not None
        return self.hold_at - self.escalated_at


def build_gate(
    supervisor: CallSupervisor, ports: ClockPorts, speaker: LineSpeaker
) -> SupervisorEscalationGate:
    """The gate as the entrypoint builds it."""
    return SupervisorEscalationGate(supervisor, ports, EscalationMap(), lines=speaker)


class Call:
    """One connected call whose caller asks for a person."""

    def __init__(
        self,
        session: AgentSession[Any],
        model: BlockingToolsModel,
        supervisor: CallSupervisor,
        ports: ClockPorts,
        audits: list[str],
        client: Router,
    ) -> None:
        self.session = session
        self.supervisor = supervisor
        self.ports = ports
        self.audits = audits
        self.client = client
        self._model = model
        self.played: list[bool] = []  # one entry per playout that ended: True when heard in full

    @property
    def provider(self) -> BlockingToolsSession:
        made: BlockingToolsSession = self._model.created_sessions[-1]
        return made

    @property
    def message(self) -> str:
        """The guidance the escalate result gave the model."""
        text: str = json.loads(self.provider.results[0])["message"]
        return text

    def ask_for_a_person(self) -> None:
        self.provider.turn(
            Answer(tool="escalate"),
            {"request_type": "warm_transfer", "summary": "the caller asks for a person"},
        )


@contextlib.asynccontextmanager
async def connected_call(
    *answers: Answer,
    recipients: int = 2,
    transition_line_max_ms: int | None = None,
    promise: Callable[[], Awaitable[bool]] | None = None,
    frappe_waits: asyncio.Event | None = None,
) -> AsyncIterator[Call]:
    ports = ClockPorts()
    timing: dict[str, int] = {}
    if transition_line_max_ms is not None:
        timing["transition_line_max_ms"] = transition_line_max_ms
    supervisor = CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping(timing),
    )
    audits: list[str] = []
    model = BlockingToolsModel(answers)
    client = Router(
        {
            ESCALATE: [
                committed(
                    ESCALATE,
                    ticket_id=TICKET,
                    handoff_status="queued",
                    n=1,
                    live_recipients=recipients,
                )
            ]
        },
        hold=frappe_waits,
    )
    async with AgentSession[Any]() as session:
        output = FakeAudioOutput()
        session.output.audio = output
        speaker = LineSpeaker(
            current_ai=lambda: session,
            submit_line_done=lambda: supervisor.submit(supervisor.event(cc.EVENT_AI_LINE_DONE)),
            reason_of=lambda: supervisor.machine.ctx.recovery_reason,
            floor_is_ai=lambda: supervisor.machine.ctx.floor == cc.FLOOR_AI,
            audit=audits.append,
            promise=promise,
        )
        ports.speak = speaker
        ports.hold = ConversationHold(session).hold
        supervisor.attach_ai_session(Model(LogSession([])))
        await _connected(supervisor, ports)
        gate = build_gate(supervisor, ports, speaker)
        call = Call(session, model, supervisor, ports, audits, client)
        output.on("playback_finished", lambda event: call.played.append(not event.interrupted))
        agent = Receptionist(client, model=model, gate=gate, greet=False)  # type: ignore[arg-type]
        await session.start(agent)
        try:
            yield call
        finally:
            await supervisor.aclose()


# --- T10 with the pinned SDK --------------------------------------------------------------------


async def test_the_connecting_line_is_heard_and_the_hold_starts_when_it_has_played() -> None:
    async with connected_call(Answer(CONNECTING)) as call:
        call.ask_for_a_person()
        await eventually(lambda: call.ports.hold_at is not None, 8)
        assert call.played == [True]  # the line was heard in full, and before the hold
        assert call.supervisor.machine.state == cc.STATE_INITIAL_HOLD
        assert call.ports.wait_ms < 2_000  # no 5 s of silence: the hold follows the line
        assert LINE_INSTRUCTIONS["transition"] in call.message
        assert call.provider.generate_reply_calls == 0  # nothing asked while the call was open


async def test_the_hold_starts_at_the_line_limit_when_the_model_never_replies() -> None:
    async with connected_call() as call:
        call.ask_for_a_person()
        await eventually(lambda: call.ports.hold_at is not None, 9)
        assert call.played == []
        assert 5_900 <= call.ports.wait_ms <= 8_000  # transition_line_max_ms, the backstop (T20)
        assert call.supervisor.machine.state == cc.STATE_INITIAL_HOLD


async def test_a_reply_without_a_word_does_not_start_the_hold_early() -> None:
    first = Answer(tool="check_verification")  # the model calls a tool instead of speaking
    async with connected_call(first, Answer(CONNECTING), transition_line_max_ms=2_000) as call:
        call.ask_for_a_person()
        await eventually(lambda: call.ports.hold_at is not None, 5)
        assert call.played == [True]  # the caller still heard a sentence before the hold
        assert 1_900 <= call.ports.wait_ms <= 4_000


async def test_a_line_the_caller_talks_over_leaves_the_hold_to_the_limit() -> None:
    line = Answer(CONNECTING, seconds=3.0)
    async with connected_call(line, transition_line_max_ms=1_500) as call:
        call.ask_for_a_person()
        await eventually(lambda: "say.played:transition" in call.audits, 3)
        await asyncio.sleep(0.2)
        await call.session.interrupt(force=True)
        await asyncio.sleep(0.2)
        assert call.ports.hold_at is None  # not held at once in the middle of a sentence
        await eventually(lambda: call.ports.hold_at is not None, 3)
        assert call.ports.wait_ms >= 1_400


async def _caller_speaks_while_the_tool_is_open(call: Call, frappe: asyncio.Event) -> None:
    """Two caller turns are answered before the model is sent the escalate result: one playing when
    the tool returns, so the SDK holds the result back, and one that starts after the escalation."""
    call.ask_for_a_person()
    await eventually(lambda: bool(call.client.calls), 3)
    call.provider.turn(Answer("One moment.", seconds=1.0))
    frappe.set()
    await eventually(lambda: call.ports.escalated_at is not None, 3)
    await asyncio.sleep(0.1)  # the tool has returned
    call.provider.turn(Answer("Yes, I can hear you.", seconds=0.3))
    assert call.provider.results == []  # the result is not sent yet: neither reply can be the line


async def test_a_reply_that_starts_before_the_result_is_sent_is_not_the_line() -> None:
    frappe = asyncio.Event()
    async with connected_call(Answer(CONNECTING), frappe_waits=frappe) as call:
        await _caller_speaks_while_the_tool_is_open(call, frappe)
        await eventually(lambda: call.ports.hold_at is not None, 8)
        assert "say.reply_before_result" in call.audits
        assert call.played == [True, True, True]  # both answers and then the line, all heard
        assert call.ports.wait_ms < 4_000  # the hold follows the line, not the limit
        assert call.provider.generate_reply_calls == 0


async def test_with_only_earlier_replies_the_limit_starts_the_hold() -> None:
    frappe = asyncio.Event()
    async with connected_call(frappe_waits=frappe, transition_line_max_ms=2_000) as call:
        await _caller_speaks_while_the_tool_is_open(call, frappe)
        await eventually(lambda: call.ports.hold_at is not None, 5)
        assert call.played == [True, True]
        assert 1_900 <= call.ports.wait_ms <= 4_000


# --- T11 with the pinned SDK --------------------------------------------------------------------


@pytest.mark.parametrize("saved", [True, False])
async def test_with_no_staff_available_the_result_carries_the_right_line(saved: bool) -> None:
    async def promise() -> bool:
        await asyncio.sleep(0.05)  # the callback record is confirmed while the tool still runs
        return saved

    async with connected_call(Answer(NOBODY), recipients=0, promise=promise) as call:
        call.ask_for_a_person()
        await eventually(lambda: bool(call.played), 8)
        assert call.played == [True]
        assert (LINE_INSTRUCTIONS["no_recipients"] in call.message) is saved
        assert (LINE_NO_RECIPIENTS_TWIN in call.message) is not saved
        assert ("call them back" in call.message) is saved
        assert LINE_INSTRUCTIONS["transition"] not in call.message
        await asyncio.sleep(0.1)
        assert call.ports.hold_at is None and call.supervisor.machine.state == cc.STATE_AI_ACTIVE
        assert call.provider.generate_reply_calls == 0


def test_the_entrypoint_gives_the_gate_the_calls_line_speaker() -> None:
    source = inspect.getsource(receptionist_session)
    assert "SupervisorEscalationGate(supervisor, ports, escalations, lines=speaker)" in source


# --- results that must not carry a line ---------------------------------------------------------


async def test_an_escalation_the_machine_did_not_take_keeps_the_plain_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ports = ClockPorts()
    supervisor = CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping({}),
    )  # nobody connected: the machine ignores ai.escalate (Z01)
    session = ReplyingSession()
    speaker = LineSpeaker(
        current_ai=lambda: session,
        submit_line_done=lambda: supervisor.submit(None),
        reason_of=lambda: None,
        floor_is_ai=lambda: True,
        audit=lambda _name: None,
    )
    ports.speak = speaker

    gate = build_gate(supervisor, ports, speaker)
    # The machine changed its mind after the check: the commit is made, T10 is not.
    monkeypatch.setattr(gate, "escalation_allowed", lambda: True)
    client = Router(
        {ESCALATE: [committed(ESCALATE, ticket_id=TICKET, handoff_status="queued", n=1)]}
    )
    agent = Receptionist(client, gate=gate)  # type: ignore[arg-type]
    result = json.loads(await agent.escalate("warm_transfer", "a person"))
    assert result["message"] == HANDOFF_MESSAGES["queued"]
    assert session.listeners == [] and session.replies == []


# --- the speaker alone --------------------------------------------------------------------------


class LineHandle(FakeHandle):
    def __init__(self, *, words: bool) -> None:
        super().__init__()
        self.chat_items = [SimpleNamespace(role="assistant")] if words else []


class ReplyingSession(FakeAgentSession):
    """An agent session whose realtime model answers a tool result by itself."""

    def __init__(self) -> None:
        super().__init__()
        capabilities = SimpleNamespace(auto_tool_reply_generation=True)
        self.current_agent = SimpleNamespace(
            realtime_llm_session=SimpleNamespace(capabilities=capabilities)
        )
        self.listeners: list[Callable[[Any], None]] = []
        self.results: list[Any] = []
        self.current_agent.realtime_llm_session.chat_ctx = SimpleNamespace(items=self.results)

    def on(self, event: str, callback: Callable[[Any], None]) -> None:
        assert event == "speech_created"
        self.listeners.append(callback)

    def off(self, event: str, callback: Callable[[Any], None]) -> None:
        assert event == "speech_created"
        self.listeners.remove(callback)

    def give_result(self, message: str = LINE_INSTRUCTIONS["transition"] + TOOL_LINE_TAIL) -> None:
        """The SDK handed the plugin the result of an escalate call, by default this one's."""
        output = json.dumps({"message": message})
        self.results.append(
            SimpleNamespace(type="function_call_output", name="escalate", output=output)
        )

    def speech(self, *, asked: bool = False, words: bool = True) -> LineHandle:
        handle = LineHandle(words=words)
        for callback in list(self.listeners):
            callback(SimpleNamespace(speech_handle=handle, user_initiated=asked))
        return handle


def replying(monkeypatch: pytest.MonkeyPatch) -> tuple[Harness, ReplyingSession, LineSpeaker]:
    harness = Harness(monkeypatch)
    session = ReplyingSession()
    harness.session = session
    harness.current = session
    return harness, session, harness.speaker()


async def finish(handle: LineHandle) -> None:
    handle.playout.set_result(None)
    await settle()


async def test_only_the_first_reply_the_model_starts_is_the_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, session, speaker = replying(monkeypatch)
    _, text = await speaker.in_tool(speaker("ai.say:transition"))
    assert text is not None and text.startswith(LINE_INSTRUCTIONS["transition"])
    assert session.replies == []  # nothing is asked of the model while the tool call is open
    early = session.speech()  # the caller spoke before the result was sent
    await finish(early)
    assert harness.submitted == 0 and "say.reply_before_result" in harness.audits
    session.give_result()
    await finish(session.speech(asked=True))  # a reply somebody else asked for
    assert harness.submitted == 0
    line = session.speech()
    assert session.listeners == []  # and no later one
    await settle()
    assert harness.submitted == 0  # the hold waits for the playout
    await finish(line)
    assert harness.submitted == 1
    assert "say.played:transition" in harness.audits


async def test_the_result_of_another_escalation_is_not_this_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, session, speaker = replying(monkeypatch)
    session.give_result()  # an earlier transfer in this call, with the same words
    await speaker.in_tool(speaker("ai.say:transition"))
    session.give_result(HANDOFF_MESSAGES["queued"])  # a callback asked for before, handed over now
    await finish(session.speech())
    assert harness.submitted == 0 and "say.reply_before_result" in harness.audits
    session.give_result()
    await finish(session.speech())
    assert harness.submitted == 1


async def test_a_line_that_cannot_be_followed_is_still_in_the_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, session, speaker = replying(monkeypatch)
    del session.current_agent.realtime_llm_session.chat_ctx  # the model session is gone
    _, text = await speaker.in_tool(speaker("ai.say:transition"))
    assert text == LINE_INSTRUCTIONS["transition"] + TOOL_LINE_TAIL
    assert session.listeners == [] and harness.submitted == 0  # the timer starts the hold
    assert "say.not_followed" in harness.audits


@pytest.mark.parametrize("why", ["cut", "another_line", "floor", "stopping", "other_session"])
async def test_a_line_that_is_no_longer_wanted_takes_no_reply(
    monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    harness, session, speaker = replying(monkeypatch)
    await speaker.in_tool(speaker("ai.say:transition"))
    if why == "cut":
        await speaker("ai.say_cut")
    elif why == "another_line":
        await speaker("ai.say:max_duration")
    elif why == "floor":
        harness.floor_ai = False  # held, handed over, or the call ended
    elif why == "stopping":
        speaker._stopping = lambda: True
    else:
        harness.current = ReplyingSession()  # the session was closed and replaced
    session.give_result()
    await finish(session.speech())
    assert harness.submitted == 0
    assert "say.played:transition" not in harness.audits
    assert session.listeners == []


async def test_a_stop_that_is_held_back_does_not_bring_the_line_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, session, speaker = replying(monkeypatch)
    await speaker.in_tool(speaker("ai.say:transition"))
    session.give_result()
    speaker._stopping = lambda: True
    session.speech()
    speaker._stopping = lambda: False
    await finish(session.speech())
    assert harness.submitted == 0


async def test_a_cut_while_the_reply_plays_stops_it_and_reports_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, session, speaker = replying(monkeypatch)
    await speaker.in_tool(speaker("ai.say:transition"))
    session.give_result()
    line = session.speech()
    await speaker("ai.say_cut")
    assert line.interrupted == [True]
    await finish(line)
    assert harness.submitted == 0


async def test_a_reply_without_words_is_not_reported_as_the_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, session, speaker = replying(monkeypatch)
    await speaker.in_tool(speaker("ai.say:transition"))
    session.give_result()
    await finish(session.speech(words=False))
    assert harness.submitted == 0
    assert "say.unspoken:transition" in harness.audits


async def test_a_line_cut_before_the_tool_returns_is_not_in_the_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, session, speaker = replying(monkeypatch)

    async def claimed_at_once() -> None:
        await speaker("ai.say:transition")
        await speaker("ai.say_cut")  # T22: a staff member joined before the tool returned

    _, text = await speaker.in_tool(claimed_at_once())
    assert text is None
    assert session.listeners == []


@pytest.mark.parametrize("line", ["transition", "no_recipients"])
async def test_a_model_that_does_not_answer_tool_results_keeps_the_requested_reply(
    monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    harness = Harness(monkeypatch)  # the text pipeline: no realtime session
    speaker = harness.speaker()
    _, text = await speaker.in_tool(speaker(f"ai.say:{line}"))
    await settle()
    assert text is None
    assert harness.session.replies == [
        {"instructions": LINE_INSTRUCTIONS[line], "allow_interruptions": False}
    ]


async def test_outside_a_tool_the_line_is_still_a_requested_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, session, speaker = replying(monkeypatch)
    await speaker.in_tool(settle())  # an earlier tool call leaves nothing behind
    await speaker("ai.say:transition")
    assert len(session.replies) == 1 and session.listeners == []


# --- a recorded line, once there is one ---------------------------------------------------------


class OneShotAudio:
    """A recorded line that can be fetched once."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def __call__(self, line: str) -> AsyncIterator[rtc.AudioFrame] | None:
        self.asked.append(line)
        if len(self.asked) > 1:
            return None

        async def frames() -> AsyncIterator[rtc.AudioFrame]:
            return
            yield  # pragma: no cover - makes this an async generator

        return frames()


def recorded(
    monkeypatch: pytest.MonkeyPatch, *, fails: bool
) -> tuple[Harness, ReplyingSession, LineSpeaker, OneShotAudio]:
    harness, session, _ = replying(monkeypatch)
    session.say_fails = fails
    audio = OneShotAudio()
    return harness, session, harness.speaker(audio_for=audio), audio


async def test_a_recorded_line_is_fetched_once_and_plays_while_the_tool_is_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, session, speaker, audio = recorded(monkeypatch, fails=False)
    _, text = await speaker.in_tool(speaker("ai.say:transition"))
    assert audio.asked == ["transition"]
    assert len(session.says) == 1 and session.replies == []
    assert text is None and session.listeners == []
    await settle()
    assert harness.submitted == 0
    session.handles[0].playout.set_result(None)
    await settle()
    assert harness.submitted == 1  # the hold follows the recorded line


@pytest.mark.parametrize("line", ["transition", "no_recipients"])
async def test_a_recorded_line_that_fails_in_the_tool_goes_into_the_result(
    monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    _, session, speaker, audio = recorded(monkeypatch, fails=True)
    _, text = await speaker.in_tool(speaker(f"ai.say:{line}"))
    await settle()
    assert audio.asked == [line]
    assert session.replies == []  # never a requested reply inside the open tool call
    assert text is not None and text.startswith(LINE_INSTRUCTIONS[line])
    assert len(session.listeners) == (1 if line == "transition" else 0)
