"""S1-4c G2 stage 3b: the callback name and number through the REAL entrypoint.

``receptionist_session`` with its real factory, recovery starter, supervisor, call state machine,
say lines and shutdown. Fakes only at the edges: the Frappe contract fake (plus the one G1 method),
the SDK session with its events, the room and the browser handoff runtime. Made-up values only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx2
import pytest
from livekit.agents import Agent, AgentSession, function_tool
from livekit.agents.llm import FunctionToolCall
from livekit.agents.llm import utils as llm_utils

from receptionist import agent, model_session, say_lines
from receptionist import call_contract as cc
from receptionist import callback_details as cd
from receptionist.agent import Receptionist
from receptionist.call_binding import CallBinding
from receptionist.call_state import CallStateSettings
from receptionist.call_wiring import CallEndTrigger
from receptionist.callback_window import MARKER, End
from receptionist.caller_channel import RPC_CODE
from receptionist.config import ApiCredential
from receptionist.frappe_client import FrappeClient
from receptionist.keepalive import SilenceKeepalive
from receptionist.log_redaction import install_log_redaction
from receptionist.model_session import ModelSessionFactory
from receptionist.supervisor import CallSupervisor
from tests.conftest import BASE_URL
from tests.contract_fake import FakeSite
from tests.fake_llm import FakeLLM, FakeLLMResponse
from tests.session_support import CALLER_EMAIL, seed_contacts
from tests.test_caller_channel import CALLER
from tests.test_s14c_f2_entrypoint import (
    SdkSession,
    _Binder,
    _Ctx,
    _Realtime,
    _until,
)

CALL_KEY = "acc-call-" + "0" * 26
NAME = "Ilse Varga"  # made up: the canary name
NUMBER = "07700 900777"  # made up: the canary number
NUMBER_STORED = "07700900777"
CANARY = ("Varga", "Ilse", "900777", "7700 900", "7700900")
SET_PATH = "ticket.set_callback_details"
PROPOSE = "propose_callback_details"
CONFIRM = "confirm_callback_details"
CALLBACK_TOOLS = {PROPOSE, CONFIRM, "decline_callback_details"}


class Session(SdkSession):
    """The SDK session with the events and the reply handle the wiring uses."""

    def __init__(self, wired: Wired) -> None:
        super().__init__()
        self.handlers: dict[str, list[Callable[[Any], None]]] = {}
        self.wired = wired
        self.current_agent = SimpleNamespace(realtime_llm_session=_Realtime())

    def on(self, event: str, handler: Any) -> None:
        self.handlers.setdefault(event, []).append(handler)

    def off(self, event: str, handler: Any) -> None:
        if handler in self.handlers.get(event, []):
            self.handlers[event].remove(handler)

    def emit(self, name: str, event: Any) -> None:
        for handler in list(self.handlers.get(name, [])):
            handler(event)

    def generate_reply(self, *, instructions: str, **kwargs: Any) -> Any:
        self.told.append(instructions)

        async def played() -> None:
            return None

        return SimpleNamespace(wait_for_playout=played, done=lambda: True, chat_items=[])

    async def aclose(self) -> None:
        call = self.wired.call
        if call is not None:
            self.wired.open_at_close.append(call.window.is_open)
        await super().aclose()


class Wired:
    def __init__(self, site: FakeSite) -> None:
        self.site = site
        self.sup: Any = None
        self.factory: Any = None
        self.call: Any = None
        self.ctx: _Ctx = _Ctx(CALL_KEY)
        self.task: asyncio.Future[None] | None = None
        self.sessions: list[Session] = []
        self.results: list[str] = []
        self.sent: list[tuple[str, str, bool]] = []  # method, body, window open when it arrived
        self.set_calls: list[dict[str, Any]] = []
        self.set_release = asyncio.Event()
        self.set_release.set()
        self.open_at_close: list[bool] = []
        self.items = 0

    # --- the edges --------------------------------------------------------------------------------

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        method = request.url.path.rsplit("ai_call_center.api.", 1)[-1]
        body = (request.content or b"").decode() + str(request.url.query)
        is_open = self.call is not None and self.call.window.is_open
        self.sent.append((method, body, is_open))
        if method != SET_PATH:
            return self.site.handle(request)
        self.set_calls.append(json.loads(request.content))
        await self.set_release.wait()
        data = {"ticket_id": self.set_calls[-1]["ticket_id"], "saved": True}
        envelope = {"status": "committed", "correlation_id": "fake", "operation_id": "op"}
        return httpx2.Response(200, json={"message": {**envelope, "data": data}})

    # --- driving the call -------------------------------------------------------------------------

    @property
    def session(self) -> Session:
        return self.sessions[-1]

    @property
    def agent(self) -> Receptionist:
        current = self.sup.ai_session
        assert current is not None
        kept: Receptionist = current.agent
        return kept

    def tools(self) -> dict[str, Any]:
        return {tool.info.name: tool for tool in self.agent.tools}  # type: ignore[union-attr]

    async def tool(self, tool_name: str, /, *, of: Any = None, **arguments: Any) -> dict[str, Any]:
        """The SDK's own argument step, then the tool, as a model call would run it."""
        fnc = (of if of is not None else self.tools())[tool_name]
        args, kwargs = llm_utils.prepare_function_arguments(
            fnc=fnc, json_arguments=json.dumps(arguments)
        )
        text = await fnc(*args, **kwargs)
        self.results.append(text)
        data: dict[str, Any] = json.loads(text)
        return data

    def turn(self, role: Any, text: str) -> None:
        time.sleep(0.002)  # distinct epoch stamps
        self.session.history.add_message(role=role, content=text, created_at=time.time())

    def ai_says(self) -> None:
        for old, new in (("listening", "speaking"), ("speaking", "listening")):
            self.session.emit("agent_state_changed", SimpleNamespace(old_state=old, new_state=new))

    def transcribed(self, text: str, item: str | None = None, *, final: bool = True) -> None:
        """The caller's input transcription, as the speech provider reports it."""
        self.items += 1
        event = SimpleNamespace(transcript=text, item_id=item or f"GI_{self.items}", is_final=final)
        self.session.emit("user_input_transcribed", event)

    def caller_starts(self) -> None:
        event = SimpleNamespace(old_state="listening", new_state="speaking")
        self.session.emit("user_state_changed", event)

    async def callback_ticket(self) -> dict[str, Any]:
        return await self.tool(
            "escalate", request_type="callback", summary="The caller asks for a call back."
        )

    async def held(self) -> dict[str, Any]:
        """A callback ticket, line 1, both values held and read back."""
        result = await self.callback_ticket()
        self.turn("assistant", "What name should I note?")
        self.turn("user", f"It is {NAME}, on {NUMBER}")
        self.transcribed(f"It is {NAME}, on {NUMBER}", "GI_values")
        assert (await self.tool(PROPOSE, name=NAME, number=NUMBER))["status"] == "held_both"
        self.turn("assistant", f"I have {NAME}, and the number {NUMBER}. Is that right?")
        return result

    def says_yes(self) -> None:
        self.ai_says()
        self.turn("user", "yes")
        self.caller_starts()
        self.transcribed("yes")

    async def saved(self) -> None:
        await self.held()
        self.says_yes()
        assert (await self.tool(CONFIRM))["status"] == "saved"

    def told(self) -> str:
        return "\n".join(line for session in self.sessions for line in session.told)

    async def verify(self) -> None:
        await self.agent._verification.tools.verify_customer(CALLER_EMAIL)
        answered = await self.ctx.room.local_participant.invoke(
            RPC_CODE, {"code": self.site.take_inbox_code()}
        )
        assert answered["result"] == "verified"

    async def end(self) -> None:
        await self.sup.guest_left("g1", "CLIENT_INITIATED")
        await _until(lambda: self.sup.machine.ended)

    async def shutdown(self) -> None:
        (callback,) = self.ctx.callbacks
        await callback()


def no_canary(text: str, where: str) -> None:
    for value in CANARY:
        assert value not in text, f"{where}: {value}"


@pytest.fixture
def handoff() -> bool:
    return False


@pytest.fixture
def web_chat() -> str | None:
    return None


@pytest.fixture
def hold_ms() -> int | None:
    return None  # the production time limit of the hold


@pytest.fixture
async def wired(
    monkeypatch: pytest.MonkeyPatch,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    handoff: bool,
    hold_ms: int | None,
    web_chat: str | None,
) -> Any:
    seed_contacts(site)
    holder = Wired(site)
    binding = CallBinding(
        reservation_id="res-1",
        call_key=CALL_KEY,
        guest_identity=CALLER,
        limit_s=600.0,
        minted_at=datetime(2026, 12, 24, tzinfo=UTC),
        admission_kind="none",
    )

    def make_session(**options: Any) -> Session:
        session = Session(holder)
        holder.sessions.append(session)
        return session

    async def start_session(session: Any, *args: Any, **kwargs: Any) -> None:
        return None

    def make_client(
        base_url: str, principal: Any, *, session: Any = None, timeout_seconds: float = 5.0
    ) -> FrappeClient:
        return FrappeClient(
            base_url,
            principal,
            session=session,
            transport=httpx2.MockTransport(holder.handle),
            timeout_seconds=timeout_seconds,
        )

    class RecordingSupervisor(CallSupervisor):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            holder.sup = self

    class ClockedReceptionist(Receptionist):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs.setdefault("clock", lambda: site.now)
            super().__init__(*args, **kwargs)

    class RecordingFactory(ModelSessionFactory):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            holder.factory = self

    real_call = getattr(agent, "CallbackCall", None)
    if real_call is not None:

        class RecordingCall(real_call):  # type: ignore[valid-type, misc]
            def __init__(self, **kwargs: Any) -> None:
                super().__init__(**kwargs)
                holder.call = self

        monkeypatch.setattr(agent, "CallbackCall", RecordingCall)

    handoff_runtime = MagicMock()
    handoff_runtime.withdraw_pending = AsyncMock()
    handoff_runtime.completed_staff_user = None
    handoff_runtime.server_committed = False
    monkeypatch.setattr(agent, "HandoffRuntime", lambda *args, **kwargs: handoff_runtime)
    monkeypatch.setattr(agent, "livekit_minter", lambda settings: None)
    monkeypatch.setattr(agent, "acquire_handoff_endpoint", AsyncMock(return_value=None))
    # the say lines know an SDK session by its class, which these fakes are not
    real_session_of = say_lines.agent_session_of
    monkeypatch.setattr(
        say_lines,
        "agent_session_of",
        lambda ai: ai if isinstance(ai, Session) else real_session_of(ai),
    )
    monkeypatch.setattr(model_session, "AgentSession", make_session)
    monkeypatch.setattr(model_session, "start_session", start_session)
    if hold_ms is not None:
        real_settings = CallStateSettings
        monkeypatch.setattr(
            agent,
            "CallStateSettings",
            SimpleNamespace(
                from_mapping=lambda values: real_settings.from_mapping(
                    {**values, "initial_hold_max_ms": hold_ms}
                )
            ),
        )
    monkeypatch.setattr(agent, "FrappeClient", make_client)
    monkeypatch.setattr(agent, "CallSupervisor", RecordingSupervisor)
    monkeypatch.setattr(agent, "ModelSessionFactory", RecordingFactory)
    monkeypatch.setattr(agent, "Receptionist", ClockedReceptionist)
    monkeypatch.setattr(agent, "call_binder", _Binder(binding))
    monkeypatch.setattr(agent, "keep_rpc_untraced", lambda room: None)
    monkeypatch.setattr(agent, "take_guest_context", lambda *args: web_chat)
    monkeypatch.setattr(agent, "load_spend_settings", lambda provider: None)
    monkeypatch.setattr(
        agent,
        "load_settings",
        lambda env=None: SimpleNamespace(
            frappe_base_url=BASE_URL,
            receptionist=credential,
            trusted_runtime=trusted_credential,
            frappe_timeout_seconds=5,
            business_timezone="UTC",
            handoff=SimpleNamespace() if handoff else None,
            voice=SimpleNamespace(provider="gemini-live"),
        ),
    )
    monkeypatch.setattr(
        agent,
        "build_voice",
        lambda settings, spend=None: SimpleNamespace(
            info=object(), new_model=lambda: None, session_options={}
        ),
    )
    monkeypatch.setattr(agent, "SilenceKeepalive", lambda: SilenceKeepalive(interval_s=0.001))
    holder.task = asyncio.ensure_future(agent.receptionist_session(holder.ctx))  # type: ignore[arg-type]
    await _until(lambda: holder.sup is not None and holder.factory is not None)
    await _until(lambda: holder.sup.ai_session is not None)
    await holder.sup.guest_joined(CALLER, "g1")
    assert holder.sup.machine.state == cc.STATE_AI_ACTIVE
    yield holder
    holder.set_release.set()
    holder.task.cancel()
    await asyncio.gather(holder.task, return_exceptions=True)


# --- the offer ------------------------------------------------------------------------------------


async def test_a_committed_callback_offers_line_1_and_keeps_the_guidance(wired: Wired) -> None:
    result = await wired.callback_ticket()
    assert cd.LINE_1 in result["message"]
    assert "Your callback request was recorded." in result["message"]
    assert "# Name and number for a callback" in result["message"]  # the rules travel with it
    assert cd.LINE_5 not in result["message"]  # line 5 comes only with a committed save
    assert wired.call.window.is_open


async def test_a_second_callback_ticket_offers_nothing_and_keeps_the_first(wired: Wired) -> None:
    await wired.callback_ticket()
    first = wired.call.tools
    second = await wired.tool("escalate", request_type="callback", summary="Another one.")
    assert cd.LINE_1 not in second["message"]
    assert wired.call.tools is first


async def test_a_message_or_an_unconfirmed_callback_offers_nothing(wired: Wired) -> None:
    await wired.tool("escalate", request_type="message", summary="A note for the team.")
    wired.site.write_status = "unknown"
    await wired.callback_ticket()
    assert wired.call.tools is None and not wired.call.window.is_open


async def test_a_refused_callback_offers_nothing(wired: Wired) -> None:
    wired.site.method_errors["ai_call_center.api.ticket.escalate"] = "policy_refused"
    await wired.callback_ticket()
    assert wired.call.tools is None


async def test_a_verified_caller_is_offered_nothing(wired: Wired) -> None:
    await wired.verify()
    result = await wired.callback_ticket()
    assert cd.LINE_1 not in result["message"]
    assert wired.call.tools is None and not wired.call.window.is_open


# --- nothing changes without an offer -------------------------------------------------------------


def _plain(wired: Wired) -> Receptionist:
    client = FrappeClient(BASE_URL, wired.agent._frappe._credential)
    return Receptionist(client, clock=lambda: wired.site.now, business_timezone="UTC",
                        handoff_enabled=False)  # fmt: skip


async def test_every_model_session_has_the_operators_tool_line(wired: Wired) -> None:
    assert wired.session.handlers["function_tools_executed"]


async def test_the_instructions_are_unchanged_and_only_three_tools_are_added(wired: Wired) -> None:
    plain = _plain(wired)
    assert wired.agent.instructions == plain.instructions
    names = set(wired.tools())
    base = {tool.info.name for tool in plain.tools}  # type: ignore[union-attr]
    assert names - base == CALLBACK_TOOLS and base <= names


@pytest.mark.parametrize("handoff", [True])
async def test_a_recovered_session_of_a_verified_caller_is_exactly_as_before(
    wired: Wired,
) -> None:
    await wired.verify()
    recovered = await _staff_segment(wired)
    names = {tool.info.name for tool in recovered.agent.tools}
    assert not names & CALLBACK_TOOLS


# --- a whole call: the canary ---------------------------------------------------------------------


async def test_a_whole_call_keeps_the_name_and_number_on_the_ticket_only(
    wired: Wired, caplog: pytest.LogCaptureFixture
) -> None:
    install_log_redaction()
    caplog.set_level(logging.DEBUG)
    wired.turn("assistant", "Hello, how can I help?")
    wired.turn("user", "Please have someone call me.")
    await wired.saved()
    assert [(c["name"], c["number"]) for c in wired.set_calls] == [(NAME, NUMBER_STORED)]
    wired.turn("assistant", cd.LINE_5)
    wired.turn("user", "Is there parking?")
    wired.turn("assistant", "Yes, there is.")
    wired.turn("user", f"By the way I am {NAME}, {NUMBER}")
    wired.turn("assistant", "Noted.")
    await wired.tool("search_kb", query=f"parking for {NAME}")
    await wired.tool(
        "create_ticket", category="faq", issue=f"{NAME} asks", summary=f"Ring {NUMBER}."
    )
    await wired.tool("escalate", request_type="message", summary=f"{NAME} on {NUMBER}")
    await wired.end()
    await wired.shutdown()

    for result in wired.results:
        no_canary(result, "tool result")
    for method, body, _ in wired.sent:
        if method != SET_PATH:
            no_canary(body, method)
    (stored,) = wired.site.transcripts.values()
    no_canary(json.dumps(stored, default=str), "stored transcript")
    methods = {method for method, _, _ in wired.sent}
    assert {"transcripts.store_transcript", "calls.end_call_log", "session.end_session"} <= methods
    segments = stored["segments"]
    markers = [s for s in segments if s["text"] == MARKER]
    # the server accepts only its own marker texts, so this one is a guest turn
    assert markers and all(s["kind"] == "guest" for s in markers)
    assert any("Is there parking?" in s["text"] or "Yes, there is." in s["text"] for s in segments)
    no_canary("".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records), "log")


@pytest.mark.parametrize("handoff", [True])
async def test_the_recovery_seed_of_a_saved_call_holds_no_value(wired: Wired) -> None:
    wired.turn("assistant", "Hello.")
    await wired.saved()
    wired.turn("assistant", cd.LINE_5)
    wired.turn("user", "And parking?")
    wired.turn("user", f"I am {NAME}, {NUMBER}")
    old = wired.tools()
    recovered = await _staff_segment(wired)
    seed = str(recovered.agent.chat_ctx.items[0].text_content)
    no_canary(seed, "recovery seed")
    assert MARKER in seed
    refused = await wired.tool(PROPOSE, of=old, name=NAME)
    assert refused["reason"] == "session_replaced"


# --- every end stops the collection first ---------------------------------------------------------


@pytest.mark.parametrize(
    ("handoff", "request_type"),
    [(True, "warm_transfer"), (True, "message"), (False, "message")],
)
async def test_an_escalation_closes_the_collection_before_it_is_sent(
    wired: Wired, request_type: str
) -> None:
    await wired.held()
    wired.sent.clear()
    await wired.tool("escalate", request_type=request_type, summary="There is smoke.")
    at_send = [open_ for method, _, open_ in wired.sent if method == "ticket.escalate"]
    assert at_send == [False]
    wired.says_yes()
    assert (await wired.tool(CONFIRM, of=wired.tools()))["status"] == "refused"
    assert wired.set_calls == []


@pytest.mark.parametrize("handoff", [True])
async def test_a_staff_join_stops_before_the_ai_session_is_closed_and_does_not_resume(
    wired: Wired,
) -> None:
    await wired.held()
    await _staff_segment(wired)
    assert wired.open_at_close and not any(wired.open_at_close)
    assert wired.call.window.end is End.ESCALATION
    assert cd.LINE_5 not in wired.told() and cd.LINE_1B not in wired.told()  # no second offer
    wired.says_yes()
    assert (await wired.tool(CONFIRM))["status"] == "refused"
    assert wired.set_calls == []


async def test_a_verification_closes_the_collection_at_once(wired: Wired) -> None:
    await wired.held()
    await wired.verify()
    assert wired.call.window.end is End.VERIFIED  # no caller turn and no tool call was needed
    wired.says_yes()
    assert (await wired.tool(CONFIRM))["status"] == "refused"
    assert wired.set_calls == []


async def test_the_end_of_the_call_stops_the_collection(wired: Wired) -> None:
    await wired.held()
    await wired.end()
    assert wired.call.window.end is End.CALL_END
    assert not any(wired.open_at_close)


async def test_a_job_shutdown_with_the_window_open_keeps_no_value(wired: Wired) -> None:
    """The shutdown without a terminal state: the writes of R2b 2b-2's shutdown path."""
    wired.turn("assistant", "Hello.")
    await wired.held()
    await wired.shutdown()
    assert wired.call.window.end is End.CALL_END
    assert not any(wired.open_at_close)
    (stored,) = wired.site.transcripts.values()
    no_canary(json.dumps(stored, default=str), "stored transcript")
    assert any(s["text"] == MARKER for s in stored["segments"])
    for method, body, _ in wired.sent:
        no_canary(body, method)


@pytest.mark.parametrize("cut", ["shutdown", "end", "escalation"])
async def test_a_save_cut_by_an_end_gets_no_line(wired: Wired, cut: str) -> None:
    await wired.held()
    wired.says_yes()
    wired.set_release.clear()
    save = asyncio.ensure_future(wired.tool(CONFIRM))
    await _until(lambda: bool(wired.set_calls))
    if cut == "shutdown":
        await wired.shutdown()
    elif cut == "end":
        await wired.end()
    else:
        await wired.tool("escalate", request_type="message", summary="There is smoke.")
    wired.set_release.set()
    assert await save == {"status": "stopped"}
    assert len(wired.set_calls) == 1
    assert cd.LINE_5 not in wired.told()


async def test_a_correction_during_the_save_gives_line_9_alone(wired: Wired) -> None:
    await wired.held()
    wired.says_yes()
    wired.set_release.clear()
    save = asyncio.ensure_future(wired.tool(CONFIRM))
    await _until(lambda: bool(wired.set_calls))
    await wired.tool(PROPOSE, number="07700 900778")
    wired.set_release.set()
    result = await save
    assert result["status"] == "saved"
    assert result["instruction"].startswith(cd.LINE_9) and cd.LINE_5 not in result["instruction"]
    assert cd.LINE_5 not in wired.told()


async def test_a_yes_said_before_the_read_back_was_heard_saves_nothing(wired: Wired) -> None:
    await wired.held()
    wired.caller_starts()  # the reply to the tool result begins: not the caller
    assert (await wired.tool(CONFIRM))["reason"] == "same_turn"
    assert wired.set_calls == []


async def test_the_models_own_turn_after_the_read_back_is_not_the_callers(wired: Wired) -> None:
    await wired.held()
    wired.ai_says()
    wired.caller_starts()  # the generation that carries the confirm call: nobody spoke
    assert (await wired.tool(CONFIRM))["reason"] == "same_turn"
    assert wired.set_calls == []


async def test_a_transcription_that_only_repeats_an_earlier_one_is_no_yes(wired: Wired) -> None:
    await wired.held()
    wired.ai_says()
    wired.transcribed(f"It is {NAME}, on {NUMBER}", "GI_values")  # the final of the earlier turn
    assert (await wired.tool(CONFIRM))["reason"] == "same_turn"
    assert wired.set_calls == []


async def test_a_confirm_without_the_callers_words_is_refused_at_once(wired: Wired) -> None:
    await wired.held()
    wired.ai_says()
    async with asyncio.timeout(0.5):  # no wait for a transcription
        refused = await wired.tool(CONFIRM)
    assert refused["reason"] == "same_turn" and "Nothing was sent" in refused["instruction"]
    wired.transcribed("No, that is wrong")  # what comes afterwards releases nothing
    await asyncio.sleep(0.05)
    assert wired.set_calls == []
    wired.says_yes()  # asked again, and the answer is there before the tool call
    assert (await wired.tool(CONFIRM))["status"] == "saved"


# --- refused again and again: the existing limits end it, and the call goes on ---


async def _the_call_goes_on(wired: Wired) -> None:
    assert not wired.call.window.is_open
    assert wired.set_calls == []
    assert wired.sup.machine.state == cc.STATE_AI_ACTIVE and not wired.sup.machine.ended
    later = await wired.tool("create_ticket", category="faq", issue="Parking", summary="Parking.")
    assert later["status"] == "committed"
    assert (await wired.tool(CONFIRM))["status"] == "refused"


async def test_confirms_without_words_and_new_read_backs_end_with_line_7(wired: Wired) -> None:
    """The third read-back is not asked for: line 7 (the existing limit of two)."""
    await wired.held()
    wired.ai_says()
    assert (await wired.tool(CONFIRM))["reason"] == "same_turn"
    assert (await wired.tool(PROPOSE, name=NAME, number=NUMBER))["status"] == "held_both"
    wired.ai_says()
    assert (await wired.tool(CONFIRM))["reason"] == "same_turn"
    given_up = await wired.tool(PROPOSE, name=NAME, number=NUMBER)
    assert given_up["status"] == "given_up" and given_up["instruction"].startswith(cd.LINE_7)
    assert wired.call.window.end is End.GIVEN_UP
    await _the_call_goes_on(wired)


async def test_repeated_confirms_without_a_new_read_back_end_at_the_time_limit(
    wired: Wired,
) -> None:
    """No count limits these: only the window's total time does (3 minutes), which says line 7."""
    await wired.held()
    for _ in range(10):
        wired.ai_says()
        assert (await wired.tool(CONFIRM))["reason"] == "same_turn"
    assert wired.call.window.is_open
    wired.call.window._total_limit()  # the 3 minute timer fires
    assert wired.call.window.end is End.TIME_LIMIT
    assert cd.LINE_7 in wired.session.told[-1]
    await _the_call_goes_on(wired)


@pytest.mark.parametrize("noise", [".", "...", "<noise>", " <noise> . ", "?!"])
async def test_noise_is_not_the_callers_words(wired: Wired, noise: str) -> None:
    await wired.held()
    wired.ai_says()
    wired.transcribed(noise)
    assert (await wired.tool(CONFIRM))["reason"] == "same_turn"
    assert wired.set_calls == []


async def test_line_7_starts_no_reply_while_the_call_is_stopping(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    await wired.callback_ticket()
    told = len(wired.session.told)
    monkeypatch.setattr(CallEndTrigger, "stopping", property(lambda _self: True))
    wired.call.window._total_limit()
    assert len(wired.session.told) == told


async def test_a_refusal_before_any_offer_says_nothing_was_saved(wired: Wired) -> None:
    refused = await wired.tool(CONFIRM)
    assert refused["reason"] == "not_offered" and "claim nothing" in refused["instruction"]


# --- the masks the first tests did not catch ------------------------------------------------------


@pytest.mark.parametrize("web_chat", [f"Guest: I am {NAME}, {NUMBER}"])
async def test_the_stored_web_chat_holds_no_value(wired: Wired) -> None:
    wired.turn("assistant", "Hello.")
    await wired.saved()
    await wired.end()
    await wired.shutdown()
    (stored,) = wired.site.transcripts.values()
    assert stored["chat_context"].startswith("Guest: I am ")
    no_canary(stored["chat_context"], "chat context")


@pytest.mark.parametrize("handoff", [True])
async def test_a_value_given_after_an_escalation_summary_is_not_in_the_seed(wired: Wired) -> None:
    wired.turn("assistant", "Hello.")
    await wired.tool("escalate", request_type="callback", summary=f"{NAME} wants a call.")
    wired.turn("assistant", "What name should I note?")
    await wired.tool(PROPOSE, name=NAME, number=NUMBER)
    recovered = await _staff_segment(wired)
    seed = str(recovered.agent.chat_ctx.items[0].text_content)
    assert "wants a call" in seed
    no_canary(seed, "recovery seed")


async def test_table_notes_and_a_cancel_reason_are_masked(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    await wired.held()
    wired.sent.clear()
    await wired.tool(
        "request_table",
        outlet_code="the-cascade",
        local_date="2026-12-30",
        local_time="19:00",
        party_size=2,
        notes=f"ask for {NAME} on {NUMBER}",
    )
    bodies = [body for _, body, _ in wired.sent]
    assert any("ask for" in body for body in bodies)  # the notes reached the server
    for body in bodies:
        no_canary(body, "table notes")
    reasons: list[str] = []

    async def cancel(appointment_id: str, expected_version: str, reason: str) -> str:
        reasons.append(reason)
        return json.dumps({"status": "refused"})

    monkeypatch.setattr(wired.agent._booking.tools, "cancel", cancel)
    await wired.tool("cancel", appointment_id="APT-1", expected_version="1", reason=NAME)
    assert reasons == ["[redacted:code]"]


async def test_no_callback_offer_without_a_requested_or_queued_status(wired: Wired) -> None:
    wired.site.handoff_status = "failed"
    await wired.callback_ticket()
    assert wired.call.tools is None


async def test_the_time_limit_is_said_in_the_current_session(wired: Wired) -> None:
    await wired.callback_ticket()
    wired.call.window._total_limit()
    assert cd.LINE_7 in wired.session.told[-1]


# --- line 1b --------------------------------------------------------------------------------------


async def _staff_segment(wired: Wired) -> Any:
    sup = wired.sup
    previous = sup.ai_session
    await sup.escalate(live=True, recipients=2)
    await sup.submit(sup.event(cc.EVENT_AI_LINE_DONE))
    assert await sup.admit_staff("staff-1")
    await sup.staff_joined("staff-1", "s1")
    await _until(lambda: sup.machine.ctx.floor == cc.FLOOR_STAFF)
    await sup.submit(sup.event(cc.EVENT_ADMISSION_COMPLETED))
    assert sup.machine.state == cc.STATE_TRANSFERRED and sup.ai_session is None
    await sup.staff_left("staff-1", "s1", "CLIENT_INITIATED")
    await _until(
        lambda: sup.machine.state == cc.STATE_AI_ACTIVE and sup.ai_session not in (None, previous)
    )
    return sup.ai_session


@pytest.mark.parametrize("handoff", [True])
async def test_nobody_to_join_offers_line_1b_on_the_transfer_ticket(wired: Wired) -> None:
    wired.site.live_recipients = 0
    await wired.tool("escalate", request_type="warm_transfer", summary="A person, please.")
    await _until(lambda: cd.LINE_1B in wired.told())
    assert wired.call.window.is_open
    await wired.tool(PROPOSE, name=NAME, number=NUMBER)
    wired.says_yes()
    assert (await wired.tool(CONFIRM))["status"] == "saved"
    assert wired.set_calls[0]["ticket_id"] == wired.site.tickets[-1].ticket_id


@pytest.mark.parametrize("handoff", [True])
@pytest.mark.parametrize("hold_ms", [50])
async def test_nobody_joined_in_time_offers_line_1b_after_the_hold(wired: Wired) -> None:
    await wired.tool("escalate", request_type="warm_transfer", summary="A person, please.")
    await _until(lambda: cd.LINE_1B in wired.told())
    assert cd.LINE_1B in wired.session.told[-1]
    assert wired.call.window.is_open


# --- the logs -------------------------------------------------------------------------------------


@pytest.mark.parametrize("fails", [False, True])
async def test_one_tool_call_is_found_in_the_log(
    fails: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Tool name, result code, duration and call reference, with no argument and no result text."""
    install_log_redaction()
    caplog.set_level(logging.DEBUG)

    @function_tool
    async def note_ticket(summary: str) -> str:
        """Note it.

        Args:
            summary: The text.
        """
        if fails:
            raise RuntimeError(f"broke on {summary}")
        return json.dumps({"status": "rejected", "code": "policy_refused", "note": summary})

    call = FunctionToolCall(
        name="note_ticket", arguments=json.dumps({"summary": NAME}), call_id="call-1"
    )
    model = FakeLLM(
        fake_responses=[
            FakeLLMResponse(input="go", content="", ttft=0, duration=0, tool_calls=[call])
        ]
    )
    async with AgentSession(llm=model) as session:
        agent.log_tool_calls(session, CALL_KEY)
        await session.start(Agent(instructions="test", tools=[note_ticket]))
        await session.run(user_input="go")
    (record,) = [r for r in caplog.records if r.getMessage().startswith("tool call ")]
    message = record.getMessage()
    assert "tool=note_ticket" in message and f"call={CALL_KEY}" in message
    assert ("code=tool_error" if fails else "status=rejected code=policy_refused") in message
    assert "duration_ms=" in message
    no_canary("".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records), "log")


# --- round 3 --------------------------------------------------------------------------------------


async def test_another_callback_ticket_after_a_recovery_is_offered_nothing(wired: Wired) -> None:
    """The collection belongs to the first ticket: an offer for a second one would save to it."""
    await wired.callback_ticket()
    wired.call.recovered()
    second = await wired.tool("escalate", request_type="callback", summary="Another matter.")
    assert cd.LINE_1 not in second["message"]
    assert not wired.call.window.is_open


async def test_more_words_under_an_id_heard_during_the_read_back_are_no_yes(wired: Wired) -> None:
    await wired.held()
    wired.transcribed("No,", "GI_over", final=False)  # said while the question is being read
    wired.ai_says()
    wired.transcribed("No, that is wrong", "GI_over")
    assert (await wired.tool(CONFIRM))["reason"] == "same_turn"
    assert wired.set_calls == []
    wired.says_yes()  # a later turn has a new id
    assert (await wired.tool(CONFIRM))["status"] == "saved"


async def test_digits_are_masked_in_written_texts_until_a_value_is_proposed(wired: Wired) -> None:
    await wired.callback_ticket()
    wired.sent.clear()
    await wired.tool(
        "create_ticket", category="faq", issue=f"ring {NUMBER}", summary=f"Ring {NUMBER}."
    )
    await wired.tool(
        "request_table",
        outlet_code="the-cascade",
        local_date="2026-12-30",
        local_time="19:00",
        party_size=2,
        notes=f"mobile {NUMBER}",
    )
    bodies = [body for _, body, _ in wired.sent]
    assert any("2026-12-30" in body for body in bodies)  # structured arguments stay whole
    for body in bodies:
        no_canary(body, "written before the proposal")


async def test_without_an_open_window_written_digits_stay(wired: Wired) -> None:
    wired.sent.clear()
    await wired.tool("create_ticket", category="faq", issue="Order 12345", summary="Order 12345.")
    assert any("Order 12345" in body for _, body, _ in wired.sent)


# --- P-446: only phone-like digit runs are hidden before a number is known ----------------------


@pytest.mark.parametrize(
    "text",
    [
        "Smoke in room 1204",
        "Rooms 1204 1205 are noisy",
        "Rooms 204, 205 and 1206",
        "Arrives 2026-12-30",
        "Arrives 30/12/2026",
        "Arrives 30.12.2026",
        "Arrives 30-12-2026",
        "Arrives 2026-12-30 14:30",
        "Booking HD-APT-00123 and HD-APT-1234567",
        "Price $1500000, code 4821, mail guest@example.com",
        "oh seven seven oh oh nine oh oh seven seven seven",  # words stay: digits only
    ],
)
async def test_written_text_keeps_rooms_dates_and_references(wired: Wired, text: str) -> None:
    await wired.callback_ticket()
    assert wired.call.mask_written(text) == text


@pytest.mark.parametrize(
    "number",
    [
        "07700 900777",
        "07700900777",
        "+44 7700 900777",
        "0044 7700 900777",
        "+44 (0)7700 900777",
        "(07700) 900777",
        "07700.900.777",
        "07700-900-777",
        "0 7 7 0 0 9 0 0 7 7 7",
        "555 0101",
    ],
)
async def test_written_text_hides_a_phone_number_in_any_spelling(wired: Wired, number: str) -> None:
    await wired.callback_ticket()
    masked = wired.call.mask_written(f"ring {number} please")
    assert masked == "ring [redacted:number] please"


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("On 2026-12-30 07700 900777 rang", "On 2026-12-30 [redacted:number] rang"),
        ("Ring 07700 900777 30/12/2026", "Ring [redacted:number] 30/12/2026"),
    ],
)
async def test_a_date_next_to_a_phone_number_stays(wired: Wired, text: str, kept: str) -> None:
    await wired.callback_ticket()
    assert wired.call.mask_written(text) == kept


async def test_an_emergency_ticket_keeps_the_room(wired: Wired) -> None:
    await wired.callback_ticket()
    wired.sent.clear()
    await wired.tool(
        "create_ticket", category="faq", issue="Smoke in room 1204", summary="Smoke, 1204."
    )
    assert any("Smoke in room 1204" in body for _, body, _ in wired.sent)


async def test_a_number_is_still_hidden_after_only_a_name_was_given(wired: Wired) -> None:
    await wired.callback_ticket()
    await wired.tool(PROPOSE, name=NAME)
    assert wired.call.mask_written(f"{NAME}: {NUMBER}") == "[redacted:code]: [redacted:number]"


# --- P-446, after review: the rule holds for as long as the window is open ------------------------


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("no, ring 07700 900888", "no, ring [redacted:number]"),
        (f"{NUMBER} or 07700 900888", "[redacted:code] or [redacted:number]"),
        (f"room 1204, ring {NUMBER}", "room 1204, ring [redacted:code]"),
        (f"{NUMBER} 1204", "[redacted:code] 1204"),
        (f"{NAME} {NUMBER} 2026-12-30", "[redacted:code] [redacted:code] 2026-12-30"),
    ],
)
async def test_another_number_is_hidden_once_one_is_known(
    wired: Wired, text: str, kept: str
) -> None:
    await wired.held()
    assert wired.call.window.is_open
    assert wired.call.mask_written(text) == kept


@pytest.mark.parametrize(
    "date", ["2026.12.30", "2026.12.30 14:30", "Arrives 2026.1.5.", "2026.12.30, 07:05"]
)
async def test_a_dotted_date_with_the_year_first_stays(wired: Wired, date: str) -> None:
    await wired.callback_ticket()
    assert wired.call.mask_written(date) == date


async def test_a_dotted_date_next_to_a_dotted_phone_number(wired: Wired) -> None:
    await wired.callback_ticket()
    masked = wired.call.mask_written("on 2026.12.30 ring 07700.900.888")
    assert masked == "on 2026.12.30 ring [redacted:number]"
