"""S1-4c G2 stage 3a: the per-call wiring (callback_call), driven without agent.py.

The real SDK validates and calls the tools, the real ChatContext is filtered and the real stored
transcript is built. Made-up values only.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from google.genai import types
from livekit import rtc
from livekit.agents import Agent, AgentSession, llm, utils
from livekit.agents.llm import FunctionToolCall
from livekit.agents.llm import utils as llm_utils
from livekit.plugins.google.realtime import realtime_api

from receptionist import callback_call as cc_mod
from receptionist import callback_details as cd
from receptionist import callback_tools as ct
from receptionist import say_lines
from receptionist import tools as receptionist_tools
from receptionist.call_wiring import EscalationMap
from receptionist.callback_mask import MaskError
from receptionist.callback_window import MARKER, End
from receptionist.frappe_client import FrappeClient, SessionContext
from receptionist.log_redaction import install_log_redaction
from receptionist.recovery import RecoveryContext
from receptionist.secrets import Secret
from receptionist.tools import KeyLedger
from receptionist.transcript import CallTranscript, IssuedCodes
from tests.callback_server_fake import (
    BASE_URL,
    CallbackSite,
    receptionist_credential,
    trusted_credential,
)
from tests.fake_io import FakeAudioOutput
from tests.fake_llm import FakeLLM, FakeLLMResponse
from tests.fake_realtime import FakeRealtimeModel, fake_capabilities
from tests.test_callback_window import FakeClock

TICKET = "HD-TKT-0001"
NAME = "Ilse Varga"  # made up: the canary name
NUMBER = "+44 7700 900777"  # made up: the canary number
CANARY = ("Varga", "Ilse", "900777", "7700 900", "7700900")


class Rig:
    def __init__(self) -> None:
        self.site = CallbackSite()
        self.clock = FakeClock()
        self.context = SessionContext(Secret("MARKER-session"))
        transport = self.site.transport()
        self.trusted = FrappeClient(
            BASE_URL, trusted_credential(), session=self.context, transport=transport
        )
        self.frappe = FrappeClient(
            BASE_URL, receptionist_credential(), session=self.context, transport=transport
        )
        self.said: list[str] = []
        self.session: object = object()
        self.items = 0
        self.call = cc_mod.CallbackCall(
            trusted=self.trusted,
            frappe=self.frappe,
            say=self.said.append,
            current_session=lambda: self.session,
            scheduler=self.clock,
            clock=self.clock,
        )

    def tools(self) -> dict[str, llm.RawFunctionTool[Any, Any]]:
        return {tool.info.name: tool for tool in self.call.bind_session()}

    def spoken(self) -> None:
        """The AI says its reply to the tool result."""
        self.call.agent_state("listening", "speaking")
        self.call.agent_state("speaking", "listening")

    def caller(self, text: str = "yes") -> None:
        self.call.user_state("listening", "speaking")
        self.items += 1
        self.call.transcribed(f"GI_{self.items}", text)
        self.call.user_state("speaking", "listening")


async def run(tool: llm.RawFunctionTool[Any, Any], **arguments: Any) -> dict[str, Any]:
    """The SDK's own argument step, then the tool."""
    args, kwargs = llm_utils.prepare_function_arguments(
        fnc=tool, json_arguments=json.dumps(arguments)
    )
    text = await tool(*args, **kwargs)
    for value in CANARY:
        assert value not in text, value
    data: dict[str, Any] = json.loads(text)
    return data


def verify(rig: Rig) -> None:
    later = datetime(2999, 1, 1, tzinfo=UTC)
    rig.context.set(Secret("MARKER-session"), verified_until=later)


def contents(ctx: llm.ChatContext) -> list[str | None]:
    return [item.text_content for item in ctx.items if isinstance(item, llm.ChatMessage)]


async def held(rig: Rig) -> dict[str, llm.RawFunctionTool[Any, Any]]:
    bound = rig.tools()
    assert rig.call.committed(TICKET, unanswered=False) is not None
    reply = await run(bound[cc_mod.PROPOSE_TOOL], name=NAME, number=NUMBER)
    assert reply["status"] == "held_both"
    return bound


# --- the offer -----------------------------------------------------------------------------------


async def test_the_first_committed_ticket_creates_the_tools_once_with_the_window_open() -> None:
    rig = Rig()
    assert rig.call.tools is None and not rig.call.window.is_open
    words = rig.call.committed(TICKET, unanswered=False)
    assert words is not None and words.startswith(cd.LINE_1)
    assert rig.call.window.is_open
    first = rig.call.tools
    assert rig.call.committed("HD-TKT-0002", unanswered=False) is None
    assert rig.call.tools is first


async def test_a_transfer_before_any_ticket_does_not_block_line_1b() -> None:
    rig = Rig()
    rig.call.escalating("warm_transfer")
    rig.call.observe(transition(audit=("hold.started",)), "initial_hold")
    words = rig.call.committed(TICKET, unanswered=True)
    assert words is not None and words.startswith(cd.LINE_1B)


async def test_a_verified_caller_gets_no_offer_and_a_later_verification_stops() -> None:
    rig = Rig()
    verify(rig)
    assert rig.call.committed(TICKET, unanswered=False) is None
    assert rig.call.tools is None

    other = Rig()
    bound = await held(other)
    verify(other)
    other.spoken()
    other.caller()
    reply = await run(bound[cc_mod.CONFIRM_TOOL])
    assert reply["status"] == "refused"
    assert other.call.window.end is End.VERIFIED
    assert other.site.attempts == []


def test_a_time_limit_says_line_7_through_say() -> None:
    async def scenario() -> None:
        rig = Rig()
        rig.call.committed(TICKET, unanswered=False)
        rig.clock.advance(91.0)
        assert len(rig.said) == 1 and rig.said[0].startswith(cd.LINE_7)

    asyncio.run(scenario())


# --- the turn stamps ------------------------------------------------------------------------------


async def test_the_real_gemini_order_the_replys_own_start_is_not_the_yes() -> None:
    """Gemini reports "speech started" when its reply to a tool result begins, and the caller's
    transcript can arrive after the tool call that it triggered."""
    rig = Rig()
    bound = await held(rig)
    rig.call.user_state("listening", "speaking")  # the read-back's own generation starts
    rig.call.agent_state("listening", "speaking")
    rig.call.user_state("speaking", "listening")
    assert (await run(bound[cc_mod.CONFIRM_TOOL]))["reason"] == "same_turn"
    assert rig.site.attempts == []


async def test_a_start_after_the_spoken_question_is_no_yes_without_a_transcription() -> None:
    rig = Rig()
    bound = await held(rig)
    rig.spoken()
    rig.call.user_state("listening", "speaking")  # the reply that carries the confirm call
    reply = await run(bound[cc_mod.CONFIRM_TOOL])
    assert reply["reason"] == "same_turn" and "Nothing was sent" in reply["instruction"]
    assert rig.site.attempts == []


async def test_a_speech_that_was_already_running_at_the_result_does_not_arm() -> None:
    rig = Rig()
    rig.call.agent_state("listening", "speaking")  # "let me note that"
    bound = await held(rig)
    rig.call.agent_state("speaking", "listening")
    rig.caller()
    assert (await run(bound[cc_mod.CONFIRM_TOOL]))["reason"] == "same_turn"


class _Events:
    def hear(self, text: str) -> None:
        event = SimpleNamespace(transcript=text, item_id=text, is_final=True)
        self.handlers["user_input_transcribed"](event)

    def __init__(self) -> None:
        self.handlers: dict[str, Callable[[Any], None]] = {}

    def on(self, event: str, handler: Callable[[Any], None]) -> None:
        self.handlers[event] = handler

    def emit(self, event: str, old: str, new: str) -> None:
        self.handlers[event](SimpleNamespace(old_state=old, new_state=new))


async def test_only_the_current_sessions_events_stamp_a_turn() -> None:
    rig = Rig()
    old, new = _Events(), _Events()
    rig.call.attach_session(old)
    rig.call.attach_session(new)
    rig.session = new
    bound = await held(rig)
    new.emit("agent_state_changed", "listening", "speaking")
    new.emit("agent_state_changed", "speaking", "listening")
    old.hear("yes")
    assert (await run(bound[cc_mod.CONFIRM_TOOL]))["reason"] == "same_turn"
    new.emit("agent_state_changed", "listening", "speaking")
    new.emit("agent_state_changed", "speaking", "listening")
    new.hear("yes, right")
    assert (await run(bound[cc_mod.CONFIRM_TOOL]))["status"] == "saved"


# --- sessions and ends ----------------------------------------------------------------------------


async def test_tools_of_a_replaced_session_are_refused() -> None:
    rig = Rig()
    old = await held(rig)
    rig.call.recovered()
    new = rig.tools()
    rig.spoken()
    rig.caller()
    assert (await run(old[cc_mod.CONFIRM_TOOL]))["reason"] == "session_replaced"
    assert (await run(old[cc_mod.PROPOSE_TOOL], name=NAME))["reason"] == "session_replaced"
    assert (await run(new[cc_mod.CONFIRM_TOOL]))["status"] == "refused"
    assert rig.site.attempts == []


async def test_recovered_before_the_old_session_closes_ends_a_running_save() -> None:
    rig = Rig()
    rig.site.plan = ["hold"]
    bound = await held(rig)
    rig.spoken()
    rig.caller()
    save = asyncio.ensure_future(run(bound[cc_mod.CONFIRM_TOOL]))
    while not rig.site.attempts:
        await asyncio.sleep(0)
    rig.call.recovered()
    rig.site.release.set()
    assert await save == {"status": "recovered"}
    assert len(rig.site.attempts) == 1


async def test_a_tool_before_any_ticket_is_refused_and_its_values_are_masked() -> None:
    rig = Rig()
    bound = rig.tools()
    reply = await run(bound[cc_mod.PROPOSE_TOOL], name=NAME, number=NUMBER)
    assert (reply["status"], reply["reason"]) == ("refused", "not_offered")
    assert reply["instruction"] == ct.NOT_OFFERED_INSTRUCTION
    assert rig.call.mask(f"{NAME} on 07700 900777") == "[redacted:code] on [redacted:code]"


def transition(effects: tuple[str, ...] = (), audit: tuple[str, ...] = ()) -> Any:
    return SimpleNamespace(effects=effects, audit=audit)


@pytest.mark.parametrize(
    ("state", "end"),
    [
        ("escalation_requested", End.ESCALATION),
        ("initial_hold", End.ESCALATION),
        ("staff_admitting", End.ESCALATION),
        ("transferred", End.ESCALATION),
        ("staff_hold", End.ESCALATION),
        ("ended", End.CALL_END),
    ],
)
async def test_every_hold_transfer_and_end_state_stops_for_good(state: str, end: End) -> None:
    rig = Rig()
    bound = await held(rig)
    rig.call.observe(transition(), state)
    assert rig.call.window.end is end
    rig.call.observe(transition(effects=("ai.session_start:seeded",)), "ai_recovery")
    rig.call.observe(transition(), "ai_active")
    rig.spoken()
    rig.caller()
    assert (await run(bound[cc_mod.CONFIRM_TOOL]))["status"] == "refused"
    assert rig.call.committed(TICKET, unanswered=True) is None
    assert rig.site.attempts == []


@pytest.mark.parametrize(
    ("request_type", "end"),
    [("warm_transfer", End.ESCALATION), ("message", End.URGENT), ("callback", None)],
)
async def test_an_escalation_call_wins_over_the_collection(
    request_type: str, end: End | None
) -> None:
    rig = Rig()
    await held(rig)
    rig.call.escalating(request_type)
    assert rig.call.window.end is end


async def test_a_new_session_start_is_a_recovery() -> None:
    rig = Rig()
    await held(rig)
    rig.call.observe(transition(effects=("ai.session_start:seeded",)), "ai_recovery")
    assert rig.call.window.end is End.REPLACED


# --- the real SDK, the logs -----------------------------------------------------------------------


async def test_wrong_argument_types_reach_the_mask_through_a_real_session(
    caplog: pytest.LogCaptureFixture,
) -> None:
    install_log_redaction()
    caplog.set_level(logging.DEBUG)
    rig = Rig()
    bound = rig.tools()
    rig.call.committed(TICKET, unanswered=False)
    arguments = {"name": ["I", "l", "s", "e"], "number": [7700, 900777], "phone": "07700 900888"}
    said = "take this down"
    model = FakeLLM(
        fake_responses=[
            FakeLLMResponse(
                input=said,
                content="",
                ttft=0,
                duration=0,
                tool_calls=[
                    FunctionToolCall(
                        name=cc_mod.PROPOSE_TOOL,
                        arguments=json.dumps(arguments),
                        call_id="call-1",
                    )
                ],
            )
        ]
    )
    async with AgentSession(llm=model) as session:
        await session.start(Agent(instructions="test", tools=list(bound.values())))
        result: Any = await session.run(user_input=said)
        outputs = [
            event.item.output for event in result.events if event.type == "function_call_output"
        ]
    assert len(outputs) == 1 and json.loads(outputs[0])["status"] == "invalid_arguments"
    assert rig.call.mask("Ilse, 07700 900777, 07700 900888") == (
        "[redacted:code], [redacted:code], [redacted:code]"
    )
    logged = "".join(f"{record.getMessage()}{record.__dict__}" for record in caplog.records)
    for value in ("900777", "900888", '"I", "l"'):
        assert value not in logged, value


@pytest.mark.parametrize("tree", ["livekit.agents", "livekit.plugins.google"])
def test_the_sdks_pii_extras_are_dropped(tree: str, caplog: pytest.LogCaptureFixture) -> None:
    install_log_redaction()
    caplog.set_level(logging.DEBUG, logger=tree)
    logging.getLogger(tree).debug(
        "executing tool", extra={"function": "f", "lk.pii.arguments": NUMBER}
    )
    record = caplog.records[-1]
    record.getMessage()
    assert "lk.pii.arguments" not in record.__dict__
    assert record.__dict__["function"] == "f"


# --- what is kept ---------------------------------------------------------------------------------


def history(clock: FakeClock, rig: Rig) -> llm.ChatContext:
    """Real ChatMessage items on the window's epoch clock: before, inside and after the window."""
    ctx = llm.ChatContext.empty()

    def say(role: Any, text: str) -> None:
        clock.advance(2.0)
        ctx.add_message(role=role, content=text, created_at=clock.now)

    say("user", "I need help with a booking")
    say("assistant", "I will ask the team to call you")
    say("user", "yes please")
    clock.advance(2.0)
    rig.call.committed(TICKET, unanswered=False)
    say("assistant", "What name should I note?")
    say("user", "it is for my stay")
    say("assistant", "And the number?")
    clock.advance(1.0)
    rig.call.stop(End.DECLINED)
    say("user", "thanks, anything on parking?")
    say("assistant", "Yes, there is parking.")
    say("user", "good, and breakfast?")
    say("assistant", "From seven.")
    return ctx


async def test_the_windows_turns_become_one_marker_and_calls_are_left_out() -> None:
    rig = Rig()
    ctx = history(rig.clock, rig)
    ctx.items.append(llm.FunctionCall(call_id="c", name="f", arguments=NUMBER))
    texts = contents(rig.call.filter_history(ctx))
    assert texts == [
        "I need help with a booking",
        "I will ask the team to call you",
        MARKER,  # "yes please" (lost with line 1) up to the close
        "Yes, there is parking.",
        "good, and breakfast?",
        "From seven.",
    ]
    assert "What name should I note?" not in texts and "it is for my stay" not in texts


async def test_a_value_given_later_is_masked_in_earlier_turns_of_transcript_and_seed() -> None:
    rig = Rig()
    ctx = llm.ChatContext.empty()
    ctx.add_message(role="user", content="this is Ilse Varga", created_at=rig.clock.now + 1)
    ctx.add_message(role="assistant", content="Hello.", created_at=rig.clock.now + 2)
    machine = SimpleNamespace(state="ai_active")
    transcript = CallTranscript(machine=lambda: machine)
    codes = IssuedCodes()
    recovery = RecoveryContext(now_ms=lambda: 0)
    recovery.mask = rig.call.mask
    transcript.capture(rig.call.filter_history(ctx))
    recovery.capture(rig.call.filter_history(ctx))
    recovery.note_escalation("callback", f"call {NAME} back", None)
    rig.call.committed(TICKET, unanswered=False)  # the values come afterwards
    bound = rig.tools()
    await run(bound[cc_mod.PROPOSE_TOOL], name=NAME, number=NUMBER)

    segments, _ = transcript.segments(rig.call.codes())
    block, _ = recovery.call_block("unanswered")
    for text in (json.dumps(segments), block):
        assert "Varga" not in text and "[redacted:code]" in text
    assert codes.patterns() == []


def test_a_mask_that_cannot_be_built_masks_every_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(**_: Any) -> Any:
        raise MaskError()

    async def scenario() -> None:
        rig = Rig()
        monkeypatch.setattr(cc_mod, "HeldValues", broken)
        rig.call._early.remember(number="07700900777")  # there is a value to hide
        assert rig.call.mask("anything") == "[redacted:code]"
        assert rig.call.codes().patterns()[0].sub("x", "a b\nc") == "x"
        ctx = llm.ChatContext.empty()
        ctx.add_message(role="user", content="hello", created_at=rig.clock.now + 1)
        assert contents(rig.call.filter_history(ctx)) == [MARKER]

    asyncio.run(scenario())


# --- line 1b through the say lines' offer ---------------------------------------------------------


async def test_line_1b_is_offered_only_for_a_saved_callback_record() -> None:
    rig = Rig()
    escalations = EscalationMap()
    offer = cc_mod.UnansweredOffer(rig.call, escalations)
    await offer.wait()
    assert offer.take() is None
    entry = escalations.record(TICKET, 1)

    async def reset() -> None:
        entry.callback_saved = True

    entry.reset_task = asyncio.ensure_future(reset())
    await offer.wait()
    words = offer.take()
    assert words is not None and words.startswith(cd.LINE_1B)


async def test_a_committed_callback_escalation_tells_the_hook() -> None:
    rig = Rig()
    seen: list[str] = []
    await receptionist_tools.escalate(
        rig.frappe,
        KeyLedger(),
        "callback",
        "please call back",
        on_callback_committed=seen.append,
    )
    await receptionist_tools.escalate(
        rig.frappe,
        KeyLedger(),
        "message",
        "a note",
        on_callback_committed=seen.append,
    )
    assert seen == ["HD-TKT-MSG-0001"]


class _Offer:
    def __init__(self, words: str | None) -> None:
        self.words = words
        self.taken = 0

    async def wait(self) -> None:
        return None

    def take(self) -> str | None:
        self.taken += 1
        return self.words

    def failed(self) -> None:
        return None


async def spoken_line(
    monkeypatch: pytest.MonkeyPatch, effect: str, offer: _Offer, *, promised: bool = False
) -> str:
    """The instruction the say lines give the model for one effect."""
    said: list[str] = []

    async def played() -> None:
        return None

    def generate_reply(**kwargs: Any) -> Any:
        said.append(kwargs["instructions"])
        return SimpleNamespace(wait_for_playout=played)

    session = SimpleNamespace(generate_reply=generate_reply)
    monkeypatch.setattr(say_lines, "agent_session_of", lambda _ai: session)

    async def promise() -> bool:
        return promised

    async def line_done() -> None:
        return None

    speaker = say_lines.LineSpeaker(
        current_ai=lambda: session,
        submit_line_done=line_done,
        reason_of=lambda: "unanswered",
        floor_is_ai=lambda: True,
        audit=lambda _name: None,
        promise=promise,
        offer=offer,
    )
    await speaker(effect)
    while not said:
        await asyncio.sleep(0)
    return said[0]


@pytest.mark.parametrize("effect", ["ai.say:recovery", "ai.say:no_recipients"])
async def test_line_1b_replaces_the_no_promise_line_only_when_offered(
    monkeypatch: pytest.MonkeyPatch, effect: str
) -> None:
    words = await spoken_line(monkeypatch, effect, _Offer(cd.LINE_1B))
    prefix = say_lines.OFFER_AFTER_RECOVERY if effect == "ai.say:recovery" else ""
    assert words == prefix + cd.LINE_1B
    plain = await spoken_line(monkeypatch, effect, _Offer(None))
    assert "Do not promise a callback" in plain
    offer = _Offer(cd.LINE_1B)
    promised = await spoken_line(monkeypatch, effect, offer, promised=True)
    assert cd.LINE_1B not in promised and offer.taken == 0


# --- the points of the review before the wiring ---------------------------------------------------


async def test_values_in_the_wrong_field_are_masked_and_plain_words_are_not() -> None:
    rig = Rig()
    bound = rig.tools()
    rig.call.committed(TICKET, unanswered=False)
    await run(bound[cc_mod.PROPOSE_TOOL], name="07700 900777", number="Ilse Varga")
    assert rig.call.mask("Ilse Varga, 07700900777") == "[redacted:code], [redacted:code]"
    await run(bound[cc_mod.PROPOSE_TOOL], number="same number")
    await run(bound[cc_mod.PROPOSE_TOOL], number="oh seven seven five")
    assert rig.call.mask("the same number at seven") == "the same number at seven"


async def test_a_late_save_of_an_old_session_does_not_disarm_the_new_one() -> None:
    rig = Rig()
    rig.site.plan = ["hold"]
    old = await held(rig)
    rig.spoken()
    rig.caller()
    save = asyncio.ensure_future(run(old[cc_mod.CONFIRM_TOOL]))
    while not rig.site.attempts:
        await asyncio.sleep(0)
    rig.tools()  # the new session
    rig.spoken()
    rig.site.release.set()
    await save
    assert rig.call._armed


async def test_line_1b_that_cannot_be_asked_closes_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig()
    escalations = EscalationMap()
    escalations.record(TICKET, 1).callback_saved = True

    def broken(**_: Any) -> Any:
        raise RuntimeError("no reply")

    session = SimpleNamespace(generate_reply=broken)
    monkeypatch.setattr(say_lines, "agent_session_of", lambda _ai: session)

    async def done() -> None:
        return None

    speaker = say_lines.LineSpeaker(
        current_ai=lambda: session,
        submit_line_done=done,
        reason_of=lambda: "unanswered",
        floor_is_ai=lambda: True,
        audit=lambda _name: None,
        offer=cc_mod.UnansweredOffer(rig.call, escalations),
    )
    await speaker("ai.say:no_recipients")
    while rig.call.tools is None:
        await asyncio.sleep(0)
    await asyncio.sleep(0.01)
    assert not rig.call.window.is_open


def test_a_no_is_not_a_yes_says_the_confirm_tool() -> None:
    assert "a changed value is not a yes" in ct.CONFIRM_DESCRIPTION


# --- the SDK's own loggers ------------------------------------------------------------------------


def _everything(records: list[logging.LogRecord]) -> str:
    return "".join(f"{r.getMessage()} {r.args!r} {r.__dict__!r}" for r in records)


@contextlib.asynccontextmanager
async def realtime(rig: Rig) -> AsyncIterator[tuple[AgentSession[Any], Any, list[dict[str, Any]]]]:
    """A real AgentSession on a realtime model, up to the spoken offer: the session, the model's
    session and the tool results as they come."""
    model = FakeRealtimeModel(capabilities=fake_capabilities())
    async with AgentSession(llm=model) as session:
        session.output.audio = FakeAudioOutput()
        rig.session = session
        rig.call.attach_session(session)
        await session.start(Agent(instructions="test", tools=list(rig.call.bind_session())))
        rig.call.committed(TICKET, unanswered=False)
        live = model.active_session
        outputs: list[dict[str, Any]] = []
        session.on(
            "function_tools_executed",
            lambda e: outputs.extend(json.loads(o.output) for o in e.function_call_outputs if o),
        )
        arguments = json.dumps({"name": NAME, "number": NUMBER})
        hear(live, "GI_1", f"{NAME}, {NUMBER}", final=True)
        await generation(live, call=(cc_mod.PROPOSE_TOOL, arguments))
        await until(lambda: len(outputs) == 1)
        yield session, live, outputs


def hear(live: Any, item: str, text: str, *, final: bool = False) -> None:
    live.emit(
        "input_audio_transcription_completed",
        llm.InputTranscriptionCompleted(item_id=item, transcript=text, is_final=final),
    )


READ_BACK = f"I have {NAME}, and the number {NUMBER}. Is that right?"


async def test_the_real_realtime_events_and_no_value_in_any_sdk_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The normal yes, in the plugin's order: one server message opens the generation, carries the
    transcription and then the tool call. Every SDK logger runs at DEBUG."""
    install_log_redaction()
    caplog.set_level(logging.DEBUG)
    rig = Rig()
    async with realtime(rig) as (_session, live, outputs):
        await generation(live, text=READ_BACK)
        await until(lambda: rig.call._armed)
        await generation(live, call=(cc_mod.CONFIRM_TOOL, "{}"))  # the model's own turn
        await until(lambda: len(outputs) == 2)
        assert outputs[1]["reason"] == "same_turn" and rig.site.attempts == []
        await generation(live, text="Sorry, is that right?")
        await until(lambda: rig.call._armed)
        await generation(live, heard=("GI_2", "yes"), call=(cc_mod.CONFIRM_TOOL, "{}"))
        await until(lambda: len(outputs) == 3)
        assert outputs[2]["status"] == "saved" and len(rig.site.attempts) == 1
    logged = _everything(caplog.records)
    for value in CANARY:
        assert value not in logged, value


@pytest.mark.parametrize("interrupted", [False, True], ids=["played_out", "interrupted"])
async def test_a_no_after_a_confirm_in_the_read_backs_breath_saves_nothing(
    interrupted: bool,
) -> None:
    """The reviewer's two cases: one generation holds the read-back and the confirm call, and the
    caller's "No" comes afterwards. A true yes succeeds once the AI has asked again."""
    rig = Rig()
    async with realtime(rig) as (session, live, outputs):
        states: list[str] = []
        session.on("agent_state_changed", lambda e: states.append(e.new_state))
        await generation(live, text=READ_BACK, call=(cc_mod.CONFIRM_TOOL, "{}"), seconds=0.5)
        if interrupted:
            await until(lambda: "speaking" in states)
            live.emit("input_speech_started", llm.InputSpeechStartedEvent())
        hear(live, "GI_2", "No,")
        await until(lambda: "speaking" in states and states[-1] != "speaking")
        hear(live, "GI_2", "No, that is wrong", final=True)
        await until(lambda: len(outputs) == 2)
        assert outputs[1]["reason"] == "same_turn" and rig.site.attempts == []
        await asyncio.sleep(0.1)
        assert rig.site.attempts == []
        await generation(live, text="Sorry, is that right?")
        await until(lambda: rig.call._armed)
        await generation(live, heard=("GI_3", "yes, it is"), call=(cc_mod.CONFIRM_TOOL, "{}"))
        await until(lambda: len(outputs) == 3)
        assert outputs[2]["status"] == "saved" and len(rig.site.attempts) == 1


async def test_a_confirm_between_the_read_back_and_the_words_saves_nothing() -> None:
    rig = Rig()
    async with realtime(rig) as (_session, live, outputs):
        await generation(live, text=READ_BACK)
        await until(lambda: rig.call._armed)
        await generation(live, call=(cc_mod.CONFIRM_TOOL, "{}"))
        await until(lambda: len(outputs) == 2)  # the answer to the call is there first
        hear(live, "GI_2", "No, that is wrong", final=True)
        await asyncio.sleep(0.1)
        assert outputs[1]["reason"] == "same_turn" and rig.site.attempts == []


async def test_the_time_limit_ends_a_loop_of_early_confirms() -> None:
    rig = Rig()
    bound = await held(rig)
    for _ in range(5):
        rig.spoken()
        assert (await run(bound[cc_mod.CONFIRM_TOOL]))["reason"] == "same_turn"
    rig.clock.advance(181.0)
    assert not rig.call.window.is_open and rig.said[-1].startswith(cd.LINE_7)
    rig.spoken()
    rig.caller()
    reply = await run(bound[cc_mod.CONFIRM_TOOL])
    assert reply["status"] == "refused" and reply["reason"] != "same_turn"
    assert rig.site.attempts == []


def test_the_rules_do_not_hold_line_5() -> None:
    assert cd.LINE_5 not in cc_mod.CALLBACK_INSTRUCTIONS
    assert "exact sentence" in cc_mod.CALLBACK_INSTRUCTIONS


@pytest.mark.parametrize("field", ["name", "number"])
async def test_a_name_and_a_number_in_one_field_are_both_masked(field: str) -> None:
    rig = Rig()
    bound = rig.tools()
    rig.call.committed(TICKET, unanswered=False)
    await run(bound[cc_mod.PROPOSE_TOOL], **{field: "Ilse Varga, 07700 900777"})
    assert rig.call.mask("Ilse Varga on 07700900777") == "[redacted:code] on [redacted:code]"


async def until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.005)


async def generation(
    live: Any,
    *,
    text: str = "",
    call: tuple[str, str] | None = None,
    heard: tuple[str, str] | None = None,
    seconds: float = 0.1,
) -> None:
    """One model turn as the Google plugin reports an unasked one: speech started, the
    generation, then what one server message holds: the caller's transcription before the tool
    call. ``seconds`` is the length of the spoken audio."""
    live.emit("input_speech_started", llm.InputSpeechStartedEvent())
    messages: Any = utils.aio.Chan()
    functions: Any = utils.aio.Chan()
    live.emit(
        "generation_created",
        llm.GenerationCreatedEvent(
            message_stream=messages,
            function_stream=functions,
            user_initiated=False,
            response_id=f"r{time.time()}",
        ),
    )
    if heard is not None:
        hear(live, *heard)
    if text:
        words: Any = utils.aio.Chan()
        audio: Any = utils.aio.Chan()
        modalities: Any = asyncio.get_running_loop().create_future()
        modalities.set_result(["audio", "text"])
        messages.send_nowait(
            llm.MessageGeneration(
                message_id=f"m{time.time()}",
                text_stream=words,
                audio_stream=audio,
                modalities=modalities,
            )
        )
        words.send_nowait(text)
        words.close()
        samples = int(24000 * seconds)
        audio.send_nowait(
            rtc.AudioFrame(
                data=b"\x00\x01" * samples,
                sample_rate=24000,
                num_channels=1,
                samples_per_channel=samples,
            )
        )
        audio.close()
    if call is not None:
        functions.send_nowait(
            llm.FunctionCall(call_id=f"c{time.time()}", name=call[0], arguments=call[1])
        )
    messages.close()
    functions.close()
    if heard is not None:
        hear(live, *heard, final=True)
    live.emit(
        "input_speech_stopped",
        llm.InputSpeechStoppedEvent(user_transcription_enabled=False),
    )


@pytest.mark.parametrize("tree", ["livekit.agents", "livekit.plugins.google"])
def test_nested_extras_of_the_sdk_trees_carry_no_value(
    tree: str, caplog: pytest.LogCaptureFixture
) -> None:
    install_log_redaction()
    caplog.set_level(logging.DEBUG, logger=tree)
    log = logging.getLogger(tree)
    log.debug("<<< received response", extra={"lk.pii.response": {"a": [{"b": NAME}]}})
    log.warning("x", extra={"lk.pii.content": NUMBER, "lk.pii.generation": repr([NAME])})
    logged = _everything(caplog.records)
    for value in CANARY:
        assert value not in logged, value


async def test_the_google_plugins_own_debug_logs_carry_no_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The plugin's own message handlers, its debug switch on, with no connection."""
    install_log_redaction()
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(realtime_api, "lk_google_debug", 1)
    live = MagicMock()
    live._chat_ctx = llm.ChatContext.empty()
    live._open_call_ids, live._synthetic_call_ids = set(), set()
    live._current_generation = realtime_api._ResponseGeneration(
        message_ch=utils.aio.Chan(),
        function_ch=utils.aio.Chan(),
        input_id="GI_1",
        response_id="GR_1",
        text_ch=utils.aio.Chan(),
        audio_ch=utils.aio.Chan(),
        _created_timestamp=time.time(),
    )
    session_class = realtime_api.RealtimeSession
    live._mark_current_generation_done = lambda: session_class._mark_current_generation_done(live)
    session_class._handle_server_content(
        live,
        types.LiveServerContent(
            input_transcription=types.Transcription(text=f"{NAME} {NUMBER}"),
            output_transcription=types.Transcription(text=f"I have {NAME}"),
        ),
    )
    session_class._handle_tool_calls(
        live,
        types.LiveServerToolCall(
            function_calls=[types.FunctionCall(id="1", name="f", args={"name": NAME})]
        ),
    )
    assert any(r.name.startswith("livekit.plugins.google") for r in caplog.records)
    logged = _everything(caplog.records)
    for value in CANARY:
        assert value not in logged, value


# --- round 3 --------------------------------------------------------------------------------------


async def test_line_1b_for_another_ticket_is_not_offered() -> None:
    rig = Rig()
    rig.call.committed(TICKET, unanswered=False)
    rig.call.recovered()
    escalations = EscalationMap()
    escalations.record("HD-TKT-0002", 1).callback_saved = True
    assert cc_mod.UnansweredOffer(rig.call, escalations).take() is None
    assert not rig.call.window.is_open


def test_the_rules_say_what_to_do_when_the_caller_asks_to_hear_them_again() -> None:
    assert "hear the details again" in cc_mod.CALLBACK_INSTRUCTIONS


@pytest.mark.parametrize("word", ["room", "mobile", "phone", "reception", "ask", "desk"])
async def test_hotel_and_phone_words_are_no_part_of_a_name(word: str) -> None:
    rig = Rig()
    bound = rig.tools()
    rig.call.committed(TICKET, unanswered=False)
    await run(bound[cc_mod.PROPOSE_TOOL], name=f"Ilse {word.title()}")
    said = f"the {word} for Ilse {word.title()}"
    assert rig.call.mask(said) == f"the {word} for [redacted:code]"
