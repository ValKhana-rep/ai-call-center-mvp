"""P-441: a failed Gemini Live reconnect is tried again.

The pinned plugin's own RealtimeSession runs here, with its loop, history and message channel; only
the google-genai client is a fake: no network and no key."""

from __future__ import annotations

import asyncio
import contextlib
import gc
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import errors as genai_errors
from google.genai import types
from livekit import rtc
from livekit.agents import Agent, AgentSession, llm
from livekit.plugins.google.realtime import realtime_api
from websockets import exceptions as ws_errors
from websockets.datastructures import Headers
from websockets.frames import Close
from websockets.http11 import Response

from receptionist import agent, gemini_reconnect
from receptionist import call_contract as cc
from receptionist.config import ApiCredential
from receptionist.gemini_reconnect import ReconnectingRealtimeModel
from receptionist.handoff import ConversationHold
from tests.contract_fake import FakeSite
from tests.test_held_ai_floor import GUEST, Rig, _until
from tests.test_spend_guard import spend_settings
from tests.test_usage_aggregate import VOICE
from tests.virtual_time import event_loop_policy  # noqa: F401

CALL_END = "/api/method/ai_call_center.api.calls.end_call_log"
SESSION_END = "/api/method/ai_call_center.api.session.end_session"


def _close(code: int, reason: str = "synthetic") -> Exception:
    with pytest.raises(genai_errors.APIError) as raised:
        genai_errors.APIError.raise_error(code, reason, None)
    return raised.value


def _status(code: int) -> Exception:
    return ws_errors.InvalidStatus(Response(code, "synthetic", Headers()))


def _cut_handshake() -> Exception:
    exc = ws_errors.InvalidMessage("did not receive a valid HTTP response")
    exc.__cause__ = EOFError()
    return exc


def _reply(text: str) -> list[types.LiveServerMessage]:
    audio = types.Blob(data=b"\x00\x00" * 2400, mime_type="audio/pcm;rate=24000")
    return [
        types.LiveServerMessage(
            server_content=types.LiveServerContent(
                output_transcription=types.Transcription(text=text),
                model_turn=types.Content(role="model", parts=[types.Part(inline_data=audio)]),
            )
        ),
        types.LiveServerMessage(
            server_content=types.LiveServerContent(turn_complete=True),
            usage_metadata=types.UsageMetadata(
                prompt_token_count=1, response_token_count=1, total_token_count=2
            ),
        ),
    ]


class Conn:
    """A google-genai live session: records what it is sent, yields what the test pushes."""

    def __init__(self) -> None:
        self.inbox: asyncio.Queue[Any] = asyncio.Queue()
        self.turns: list[str] = []
        self.audio: list[bytes] = []
        self.tool_results: list[str] = []
        self.sent = 0

    def say(self, text: str = "synthetic words") -> None:
        for message in _reply(text):
            self.inbox.put_nowait(message)

    def go_away(self) -> None:
        left = types.LiveServerGoAway(time_left="10s")
        self.inbox.put_nowait(types.LiveServerMessage(go_away=left))

    def cut_short(self) -> None:
        """An answer that has not finished: no turn_complete and no usage."""
        self.inbox.put_nowait(_reply("synthetic cut")[0])

    def drop(self) -> None:
        self.inbox.put_nowait(_close(1006))

    def handle(self) -> None:
        update = types.LiveServerSessionResumptionUpdate(resumable=True, new_handle="h-synthetic")
        self.inbox.put_nowait(types.LiveServerMessage(session_resumption_update=update))

    def call(self, name: str, call_id: str = "call-1") -> None:
        call = types.FunctionCall(id=call_id, name=name, args={})
        self.inbox.put_nowait(
            types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=[call]))
        )

    async def send_client_content(self, *, turns: Any, turn_complete: bool = True) -> None:
        self.sent += 1
        texts = [p.text for t in turns or [] for p in t.parts or [] if p.text]
        self.turns += texts
        asked = not turns or (texts and texts[-1].startswith("<instructions>"))
        if turn_complete and asked:  # a requested reply
            self.say("synthetic reply")

    async def send_realtime_input(self, **kwargs: Any) -> None:
        self.sent += 1
        if kwargs.get("audio") is not None:
            self.audio.append(kwargs["audio"].data)

    async def send_context_update(self, **kwargs: Any) -> None:
        self.sent += 1

    async def send_tool_response(self, *, function_responses: Any) -> None:
        self.sent += 1
        self.tool_results += [r.id for r in function_responses]

    async def close(self) -> None:
        return None

    async def receive(self) -> Any:
        message = await self.inbox.get()
        if isinstance(message, Exception):
            raise message
        yield message


class Attempt:
    """One ``live.connect``. ``what``: "ok", an exception, or seconds until the socket is open and
    answered (None: never). ``answer``: the socket opens at once, only the first answer is late."""

    def __init__(self, gemini: Gemini, what: Any) -> None:
        self.gemini, self.what = gemini, what
        self.conn = Conn()
        self.at = asyncio.get_running_loop().time()
        self.entering = self.socket = self.entered = self.closed = self.closing = False
        self.over = 0.0

    async def __aenter__(self) -> Conn:
        gemini = self.gemini
        assert not [a for a in gemini.attempts if a.entering], "two connects at a time"
        self.entering = True
        try:
            what = self.what
            if isinstance(what, Exception):
                raise what
            if isinstance(what, Stubborn):
                self.socket = True
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.sleep(what.seconds)
                await asyncio.sleep(0.01)
            elif isinstance(what, Lingering):
                self.socket = True
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:  # no longer connecting: its socket is closing
                    self.entering, self.closing = False, True
                    await asyncio.sleep(what.seconds)
                    self.closing = False
                    raise
            elif callable(what):
                what()
            elif isinstance(what, Hang):
                self.socket = what.socket
                await asyncio.Event().wait()
            elif what != "ok":
                self.socket = True
                await asyncio.sleep(what)
            self.socket = self.entered = True
            return self.conn
        finally:
            self.entering = False
            self.over = asyncio.get_running_loop().time()
            if not self.entered:
                self.socket = False

    async def __aexit__(self, *_exc: Any) -> None:
        self.socket, self.closed = False, True


class Hang:
    def __init__(self, *, socket: bool) -> None:
        self.socket = socket


class Lingering:
    """Never answers, and once given up its closing handshake takes ``seconds``."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds


class Stubborn:
    """Ignores its cancel and connects all the same."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds


class Gemini:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *plan: Any) -> None:
        self.plan = list(plan)
        self.attempts: list[Attempt] = []

        async def aclose() -> None:
            return None

        def client(**_kw: Any) -> Any:  # each client its own, as google-genai makes them
            live = SimpleNamespace(connect=self.connect)
            return SimpleNamespace(aio=SimpleNamespace(live=live, aclose=aclose))

        monkeypatch.setattr(realtime_api, "GenAIClient", client)

    def connect(self, *, model: str, config: Any) -> Attempt:
        attempt = Attempt(self, self.plan.pop(0) if self.plan else "ok")
        self.attempts.append(attempt)
        return attempt

    @property
    def conn(self) -> Conn:
        return next(a.conn for a in reversed(self.attempts) if a.entered)

    @property
    def n(self) -> int:
        return len(self.attempts)


def _model() -> ReconnectingRealtimeModel:
    return ReconnectingRealtimeModel(
        api_key="synthetic", model="gemini-3.8-live", tool_behavior=types.Behavior.BLOCKING
    )


class Call:
    """One plugin session, past its first connect."""

    def __init__(self) -> None:
        self.session = _model().session()
        self.errors: list[tuple[float, bool, str]] = []
        self.session.on("error", self._error)

    def _error(self, event: Any) -> None:
        cause = type(event.error).__name__
        self.errors.append((asyncio.get_running_loop().time(), event.recoverable, cause))

    @property
    def fatal(self) -> list[tuple[float, bool, str]]:
        return [e for e in self.errors if not e[1]]


async def _call(gemini: Gemini) -> Call:
    call = Call()
    await _until(lambda: gemini.n and gemini.attempts[0].entered)
    return call


def _frame() -> rtc.AudioFrame:
    return rtc.AudioFrame(b"\x01\x00" * 1600, 16000, 1, 1600)


# --- the connect itself (virtual time) ------------------------------------------------------------


@pytest.mark.virtual_time
@pytest.mark.parametrize("how", ["go_away", "drop"])
async def test_a_failed_reconnect_is_tried_again(monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    gemini = Gemini(monkeypatch, "ok", OSError("synthetic"))
    call = await _call(gemini)
    began = asyncio.get_running_loop().time()
    getattr(gemini.conn, how)()
    await _until(lambda: gemini.n == 3 and gemini.attempts[2].entered, 30)
    assert call.fatal == [] and asyncio.get_running_loop().time() - began < 1.0
    call.session.push_audio(_frame())
    await _until(lambda: gemini.conn.audio)
    await call.session.aclose()


RETRIED = [
    OSError("synthetic"),
    TimeoutError(),
    _status(500),
    _status(503),
    _cut_handshake(),
    ws_errors.ConnectionClosedError(Close(1011, "synthetic"), None),
    ws_errors.ConnectionClosedError(None, None),
    _close(1006),
    _close(1011),
    _close(1012),
    _close(1013),
]
FINAL = [
    _status(400),
    _status(401),
    _status(403),
    _status(404),
    _status(429),
    _close(429),
    _close(1000),
    _close(1007),
    _close(1008),
    _close(1011, "You exceeded your current quota"),
    _close(1011, "Billing is disabled"),
    _close(1011, "API key not valid"),
    OSError("synthetic: API_KEY rejected"),
    ValueError("synthetic unknown"),
    ws_errors.InvalidStatus(Response(503, "synthetic", Headers(), b"Quota exceeded")),
]


@pytest.mark.virtual_time
@pytest.mark.parametrize("error", RETRIED, ids=repr)
async def test_a_passing_fault_gets_three_tries(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    gemini = Gemini(monkeypatch, "ok", error, error, error)
    call = await _call(gemini)
    gemini.conn.go_away()
    await _until(lambda: call.fatal, 30)
    await asyncio.sleep(30)
    assert gemini.n == 4 and len(call.fatal) == 1
    first, second, third = gemini.attempts[1:]
    assert (second.at - first.over, third.at - second.over) == pytest.approx((0.2, 0.8), abs=0.01)
    await call.session.aclose()


@pytest.mark.virtual_time
@pytest.mark.parametrize("error", FINAL, ids=repr)
async def test_a_refusal_ends_at_once(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    gemini = Gemini(monkeypatch, "ok", error)
    call = await _call(gemini)
    gemini.conn.go_away()
    await _until(lambda: call.fatal, 30)
    await asyncio.sleep(30)
    assert gemini.n == 2 and len(call.fatal) == 1
    await call.session.aclose()


@pytest.mark.virtual_time
async def test_the_first_connect_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    gemini = Gemini(monkeypatch, OSError("synthetic"))
    call = Call()
    await _until(lambda: call.fatal, 30)
    await asyncio.sleep(30)
    assert gemini.n == 1
    await call.session.aclose()


@pytest.mark.virtual_time
@pytest.mark.parametrize("socket", [False, True], ids=["opening", "first-answer"])
async def test_a_hanging_reconnect_is_over_within_nine_seconds(
    monkeypatch: pytest.MonkeyPatch, socket: bool
) -> None:
    hang = Hang(socket=socket)
    gemini = Gemini(monkeypatch, "ok", hang, hang, hang)
    call = await _call(gemini)
    began = asyncio.get_running_loop().time()
    gemini.conn.go_away()
    await _until(lambda: call.fatal, 60)
    await asyncio.sleep(30)
    # two whole tries of 4 s; the second pause would end at the 9 s deadline, so no third
    assert [round(a.over - a.at, 1) for a in gemini.attempts[1:]] == [4.0, 4.0]
    assert call.fatal[0][0] - began == pytest.approx(8.2, abs=0.05)
    assert not any(a.socket for a in gemini.attempts[1:])
    assert call.fatal[0][2] == "TimeoutError" and len(call.fatal) == 1
    await call.session.aclose()


@pytest.mark.virtual_time
async def test_a_slow_connect_works_at_the_first_try(monkeypatch: pytest.MonkeyPatch) -> None:
    gemini = Gemini(monkeypatch, "ok", 3.5)
    call = await _call(gemini)
    gemini.conn.go_away()
    await _until(lambda: gemini.n == 2 and gemini.attempts[1].entered, 30)
    await asyncio.sleep(30)
    assert gemini.n == 2 and call.errors == []
    await call.session.aclose()


@pytest.mark.virtual_time
async def test_a_try_that_connects_after_its_limit_is_closed_and_never_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gemini = Gemini(monkeypatch, "ok", Stubborn(60.0))
    call = await _call(gemini)
    gemini.conn.go_away()
    await _until(lambda: gemini.n == 3 and gemini.attempts[2].entered, 30)
    await _until(lambda: gemini.attempts[1].closed, 30)
    call.session.push_audio(_frame())
    await _until(lambda: gemini.conn.audio)
    assert gemini.attempts[1].conn.sent == 0 and call.fatal == []
    await call.session.aclose()


@pytest.mark.virtual_time
async def test_a_later_go_away_starts_with_fresh_tries(monkeypatch: pytest.MonkeyPatch) -> None:
    fault = OSError("synthetic")
    gemini = Gemini(monkeypatch, "ok", fault, fault, "ok", fault, fault, "ok")
    call = await _call(gemini)
    gemini.conn.go_away()
    await _until(lambda: gemini.n == 4 and gemini.attempts[3].entered, 30)
    await asyncio.sleep(60)
    gemini.conn.go_away()
    await _until(lambda: gemini.n == 7 and gemini.attempts[6].entered, 30)
    assert call.errors == []
    await call.session.aclose()


@pytest.mark.virtual_time
@pytest.mark.parametrize("during", ["pause", "try"])
async def test_a_close_ends_the_reconnect_at_once(
    monkeypatch: pytest.MonkeyPatch, during: str
) -> None:
    what: Any = OSError("synthetic") if during == "pause" else Hang(socket=True)
    gemini = Gemini(monkeypatch, "ok", what, what, what)
    call = await _call(gemini)
    gemini.conn.go_away()
    await _until(lambda: gemini.n == 2, 30)
    await asyncio.sleep(0.05)
    loop = asyncio.get_running_loop()
    began = loop.time()
    await call.session.aclose()
    assert loop.time() - began < 0.05
    await asyncio.sleep(30)
    assert gemini.n == 2 and not gemini.attempts[1].socket and call.fatal == []


@pytest.mark.virtual_time
async def test_an_error_inside_an_established_session_is_the_plugins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gemini = Gemini(monkeypatch, "ok")
    call = await _call(gemini)
    gemini.conn.go_away()
    await _until(lambda: gemini.n == 2 and gemini.attempts[1].entered, 30)
    gemini.conn.inbox.put_nowait(_close(1007))
    await _until(lambda: call.fatal, 30)
    await asyncio.sleep(30)
    assert gemini.n == 2 and gemini.attempts[1].closed
    await call.session.aclose()


async def test_the_pinned_private_names_are_still_there(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaced: ``RealtimeSession._client.aio.live.connect``. Overridden: ``RealtimeModel.
    session``, which keeps ``_sessions``. Used in tests: ``realtime_api.GenAIClient``."""
    model = _model()
    plain = realtime_api.RealtimeModel(api_key="synthetic")
    assert isinstance(plain._sessions, type(model._sessions))
    session = plain.session()
    assert callable(session._client.aio.live.connect) and session in plain._sessions
    ours = model.session()
    assert ours in model._sessions
    assert ours._client.aio.live.connect.__name__ == "retrying"
    assert gemini_reconnect.RECONNECT_DEADLINE_S == 9.0
    assert gemini_reconnect.TRY_LIMIT_S == 4.0 and gemini_reconnect.PAUSES_S == (0.2, 0.8)
    await session.aclose()
    await ours.aclose()


async def test_each_real_client_has_its_own_live_object() -> None:
    """The real google-genai client, never connected: what the wrapper relies on."""
    first, second = _model().session(), _model().session()
    for session in (first, second):
        session._main_atask.cancel()  # before its first step: no connect is made
    assert first._client.aio.live is first._client.aio.live
    assert first._client.aio.live is not second._client.aio.live
    assert first._client.aio.live.connect is not second._client.aio.live.connect
    await first.aclose()
    await second.aclose()


# --- under an AgentSession ------------------------------------------------------------------------


class _Agent(Agent):
    def __init__(self, writes: list[str], release: asyncio.Event) -> None:
        @llm.function_tool
        async def book() -> str:
            """Book."""
            writes.append("write")
            await release.wait()
            return "committed"

        super().__init__(instructions="test", llm=_model(), tools=[book])


class Talk:
    def __init__(self) -> None:
        self.writes: list[str] = []
        self.release = asyncio.Event()
        self.session: AgentSession[Any] = AgentSession()
        self.said: list[str] = []
        self.session.on("conversation_item_added", self._item)

    def _item(self, event: Any) -> None:
        if getattr(event.item, "role", None) == "assistant":
            self.said.append(event.item.text_content or "")

    async def up(self, gemini: Gemini) -> None:
        self.agent = _Agent(self.writes, self.release)
        await self.session.start(self.agent)
        await _until(lambda: gemini.n and gemini.attempts[0].entered)


@pytest.mark.parametrize("handle", [True, False], ids=["resumed", "replayed"])
async def test_a_tool_open_across_the_gap_writes_and_answers_once(
    monkeypatch: pytest.MonkeyPatch, handle: bool
) -> None:
    gemini = Gemini(monkeypatch, "ok", OSError("synthetic"))
    talk = Talk()
    await talk.up(gemini)
    first = gemini.conn
    if handle:
        first.handle()
    first.call("book")
    await _until(lambda: talk.writes)
    first.go_away()
    await _until(lambda: gemini.n == 2)
    talk.release.set()  # the write finishes in the gap
    await _until(lambda: gemini.n == 3 and gemini.conn.tool_results, 10)
    await asyncio.sleep(0.3)
    assert talk.writes == ["write"]
    assert [r for a in gemini.attempts for r in a.conn.tool_results] == ["call-1"]
    await talk.session.aclose()


@pytest.mark.parametrize("held", [True, False], ids=["hold", "live"])
async def test_a_reply_asked_for_in_the_gap_is_never_said_twice(
    monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    gemini = Gemini(monkeypatch, "ok", OSError("synthetic"))
    talk = Talk()
    await talk.up(gemini)
    hold = ConversationHold(talk.session)
    if held:
        hold.hold()
        await _until(lambda: hold.settled)
    gemini.conn.go_away()
    await _until(lambda: gemini.n == 2)
    speech = talk.session.generate_reply(instructions="synthetic line")
    await _until(lambda: gemini.n == 3 and gemini.attempts[2].entered, 10)
    await asyncio.wait_for(speech.wait_for_playout(), 10)
    await asyncio.sleep(0.3)
    print("said:", talk.said, "held:", held)
    assert len(talk.said) <= 1
    if held:
        assert hold.settled and talk.session.output.audio_enabled is False
        hold.release()
    await talk.session.aclose()


async def test_the_callers_words_in_the_gap_reach_gemini(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gemini = Gemini(monkeypatch, "ok", OSError("synthetic"))
    call = await _call(gemini)
    gemini.conn.go_away()
    await _until(lambda: gemini.n == 2)
    call.session.push_audio(_frame())
    await _until(lambda: gemini.n == 3 and gemini.conn.audio, 10)
    assert b"".join(gemini.conn.audio) == b"\x01\x00" * 1600
    await call.session.aclose()


# --- under the call's own entrypoint, supervisor and floor ----------------------------------------


class GeminiRig(Rig):
    """The held-AI rig with the real plugin session in place of the stand-in model."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        site: FakeSite,
        credential: ApiCredential,
        trusted_credential: ApiCredential,
        *plan: Any,
    ) -> None:
        super().__init__(monkeypatch, site, credential, trusted_credential)
        self.gemini = Gemini(monkeypatch, "ok", *plan)
        monkeypatch.setattr(
            agent,
            "build_voice",
            lambda settings, spend=None: SimpleNamespace(
                info=VOICE, new_model=_model, session_options={}, failure_hint="synthetic"
            ),
        )

    async def up(self) -> None:
        self.job.start()
        await _until(lambda: self.job.errors or (self.sup and self.sup.ai_session))
        assert not self.job.errors
        await _until(lambda: self.state == cc.STATE_AI_ACTIVE and self.tracks)
        await _until(lambda: self.gemini.n and self.gemini.attempts[0].entered)
        source: Any = self.output._audio_source
        self.frames = 0
        capture = source.capture_frame

        async def recorded(frame: Any) -> None:
            self.events.append("frame")
            await capture(frame)

        source.capture_frame = recorded
        # The opening reply has been asked for and is over: nothing a test sends can overtake it.
        await _until(lambda: self.gemini.conn.turns and self.quiet)

    async def speaks(self) -> None:
        before = self.events.count("frame")
        self.gemini.conn.say()
        await _until(lambda: self.events.count("frame") > before)

    def leave(self, identity: str) -> None:
        person = self.room.remote_participants.pop(identity)
        person.disconnect_reason = rtc.DisconnectReason.CLIENT_INITIATED
        self.room.emit("participant_disconnected", person)

    async def reconnected(self, attempts: int) -> None:
        self.gemini.conn.go_away()
        await _until(lambda: self.gemini.n == attempts and self.gemini.attempts[-1].entered, 10)


@pytest.fixture
def make(
    monkeypatch: pytest.MonkeyPatch,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> Callable[..., GeminiRig]:
    def build(*plan: Any) -> GeminiRig:
        return GeminiRig(monkeypatch, site, credential, trusted_credential, *plan)

    return build


def _paths(site: FakeSite, path: str) -> int:
    return sum(1 for request in site.requests if request.path == path)


async def test_the_call_goes_on_and_the_ai_answers(make: Callable[..., GeminiRig]) -> None:
    rig = make(OSError("synthetic"))
    await rig.up()
    await rig.speaks()
    await rig.reconnected(3)
    await rig.speaks()
    assert rig.state == cc.STATE_AI_ACTIVE and rig.sup.machine.ctx.end_reason is None
    await rig.close()


async def test_all_tries_failing_ends_the_call_once(
    make: Callable[..., GeminiRig], site: FakeSite
) -> None:
    fault = OSError("synthetic")
    rig = make(fault, fault, fault)
    await rig.up()
    rig.gemini.conn.go_away()
    await _until(lambda: rig.sup.machine.ended, 10)
    await rig.job.finished()
    assert rig.sup.machine.ctx.end_reason == "provider_error" and rig.gemini.n == 4
    assert _paths(site, CALL_END) == 1 and _paths(site, SESSION_END) == 1


@pytest.mark.parametrize("ending", ["hang-up", "spend-stop", "max-call"])
@pytest.mark.parametrize("during", ["pause", "try"])
async def test_an_end_during_the_reconnect_starts_no_further_try(
    make: Callable[..., GeminiRig], during: str, ending: str
) -> None:
    what: Any = OSError("synthetic") if during == "pause" else Hang(socket=True)
    rig = make(what, what, what)
    await rig.up()
    rig.gemini.conn.go_away()
    await _until(lambda: rig.gemini.n == 2)
    if ending == "hang-up":
        rig.leave(GUEST)
    elif ending == "spend-stop":
        await rig.sup.submit(rig.sup.event(cc.EVENT_SPEND_STOP))
    else:  # the call's clock jumps to its limit
        now = rig.sup._ports.now_ms
        rig.sup._ports.now_ms = lambda: now() + 3_600_000
        rig.sup.arm_timers()
    await _until(lambda: rig.sup.machine.ended, 3)
    await asyncio.sleep(1.5)
    assert rig.gemini.n == 2 and not rig.gemini.attempts[1].socket
    assert rig.sup.machine.ctx.end_reason != "provider_error"


async def test_a_reconnect_in_a_hold_is_silent_and_the_staff_are_still_granted(
    make: Callable[..., GeminiRig],
) -> None:
    rig = make(OSError("synthetic"))
    await rig.up()
    await rig.escalate("T32")
    before = rig.events.count("frame")
    await rig.reconnected(3)
    rig.gemini.conn.say()
    await asyncio.sleep(0.3)
    assert rig.events.count("frame") == before and rig.hold.settled
    await rig.staff_join()
    await rig.decided()
    assert rig.floor == cc.FLOOR_STAFF and rig.events.count("grant") == 1


async def test_a_reconnect_during_the_admission_still_grants_the_floor(
    make: Callable[..., GeminiRig],
) -> None:
    rig = make(OSError("synthetic"))
    await rig.up()
    await rig.escalate("T32")
    rig.gemini.conn.go_away()
    await _until(lambda: rig.gemini.n == 2)
    await rig.staff_join()
    await rig.decided()
    await _until(lambda: rig.gemini.n == 3 and rig.gemini.attempts[2].entered, 10)
    assert rig.floor == cc.FLOOR_STAFF and rig.events.count("grant") == 1
    assert rig.sup.machine.ctx.end_reason is None


async def test_transferred_then_return_to_ai(make: Callable[..., GeminiRig]) -> None:
    fault = OSError("synthetic")
    rig = make(fault, "ok", "ok", fault)
    await rig.up()
    await rig.escalate("T32")
    await rig.staff_join()
    await rig.decided()
    rig.gemini.conn.go_away()
    await _until(lambda: rig.gemini.n == 2)
    await rig.sup.submit(rig.sup.event(cc.EVENT_ADMISSION_COMPLETED))
    assert rig.state == cc.STATE_TRANSFERRED
    await asyncio.sleep(1.5)
    assert rig.gemini.n == 2 and rig.sup.ai_session is None
    rig.gemini.plan = []
    await rig.sup.capability(cc.EVENT_CAP_RETURN_TO_AI, rig.sup.machine.ctx.epoch)
    await _until(lambda: rig.sup.ai_session and rig.gemini.n == 3, 30)
    await _until(lambda: rig.gemini.attempts[2].entered)
    rig.gemini.plan = [fault]
    await rig.reconnected(5)
    assert rig.sup.machine.ctx.end_reason is None


async def test_a_failed_try_reports_no_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    fault = OSError("synthetic")
    gemini = Gemini(monkeypatch, "ok", fault, fault)
    call = await _call(gemini)
    metrics: list[Any] = []
    call.session.on("metrics_collected", metrics.append)
    gemini.conn.go_away()
    await _until(lambda: gemini.n == 4 and gemini.attempts[3].entered, 10)
    await asyncio.sleep(0.1)
    assert len(metrics) == 1  # the connect that worked
    await call.session.aclose()


async def _cut_answer(rig: GeminiRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A spend-guarded call; the answer has played all it has when the go-away cuts it."""
    monkeypatch.setattr(agent, "load_spend_settings", lambda provider: spend_settings())
    await rig.up()
    before = rig.events.count("frame")
    rig.gemini.conn.cut_short()
    await _until(lambda: rig.events.count("frame") > before)
    await asyncio.sleep(0.5)
    rig.gemini.conn.go_away()


@pytest.mark.parametrize("how", ["third-try", "hanging-first-try"])
async def test_a_cut_answer_and_a_late_reconnect_keep_the_call(
    make: Callable[..., GeminiRig], monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    fault = OSError("synthetic")
    plan = (fault, fault) if how == "third-try" else (Hang(socket=True),)
    rig = make(*plan)
    await _cut_answer(rig, monkeypatch)
    await _until(lambda: rig.gemini.n == 2 + len(plan) and rig.gemini.attempts[-1].entered, 10)
    await asyncio.sleep(11)  # past the guard's usage wait
    assert not rig.sup.machine.ended and rig.state == cc.STATE_AI_ACTIVE
    await rig.speaks()


async def test_a_cut_answer_and_hanging_tries_end_the_call_once(
    make: Callable[..., GeminiRig], monkeypatch: pytest.MonkeyPatch, site: FakeSite
) -> None:
    hang = Hang(socket=True)
    rig = make(hang, hang, hang)
    loop = asyncio.get_running_loop()
    await _cut_answer(rig, monkeypatch)
    began = loop.time()
    await _until(lambda: rig.sup.machine.ended, 15)
    print("cut answer, hanging tries: ended after", round(loop.time() - began, 2))
    await rig.job.finished()
    assert rig.sup.machine.ctx.end_reason == "provider_error"
    assert _paths(site, CALL_END) == 1 and _paths(site, SESSION_END) == 1


@pytest.mark.virtual_time
async def test_a_second_session_of_the_call_has_its_own_first_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recovery session: its first connect is not retried, a reconnect of it is."""
    fault = OSError("synthetic")
    gemini = Gemini(monkeypatch, "ok", fault)
    first = await _call(gemini)
    failed = Call()  # the second session, its first connect refused
    await _until(lambda: failed.fatal, 30)
    await asyncio.sleep(30)
    assert gemini.n == 2
    gemini.plan = ["ok", fault]
    second = Call()
    await _until(lambda: gemini.n == 3 and gemini.attempts[2].entered, 30)
    gemini.attempts[2].conn.go_away()
    await _until(lambda: gemini.n == 5 and gemini.attempts[4].entered, 30)
    assert second.errors == [] and first.errors == []
    for call in (first, failed, second):
        await call.session.aclose()


@pytest.mark.virtual_time
async def test_a_late_close_that_fails_logs_none_of_the_providers_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fails(*_exc: Any) -> None:
        raise OSError("synthetic provider text")

    gemini = Gemini(monkeypatch, "ok", Stubborn(60.0))
    call = await _call(gemini)
    loop = asyncio.get_running_loop()
    unretrieved: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _loop, context: unretrieved.append(context))
    gemini.conn.go_away()
    await _until(lambda: gemini.n == 2, 30)
    monkeypatch.setattr(Attempt, "__aexit__", fails)
    await _until(lambda: gemini.n == 3 and gemini.attempts[2].entered, 30)
    await asyncio.sleep(1)
    gc.collect()
    await asyncio.sleep(0)
    loop.set_exception_handler(None)
    monkeypatch.undo()  # the close below is an ordinary one again
    await call.session.aclose()
    assert unretrieved == [], [c["message"] for c in unretrieved]


@pytest.mark.virtual_time
async def test_a_dropped_try_still_closing_does_not_touch_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P-476: the old socket may still be in its closing handshake when the next try connects."""
    gemini = Gemini(monkeypatch, "ok", Lingering(10.0))
    call = await _call(gemini)
    gemini.conn.go_away()
    await _until(lambda: gemini.n == 3 and gemini.attempts[2].entered, 30)
    old = gemini.attempts[1]
    assert old.closing and old.socket  # the overlap happened
    call.session.push_audio(_frame())
    await _until(lambda: gemini.conn.audio)
    assert gemini.conn is gemini.attempts[2].conn
    await _until(lambda: not old.closing, 30)
    assert old.conn.sent == 0 and call.errors == []
    await call.session.aclose()
