"""The ``ai.say*`` effect handler: the AI's fixed lines (S1-5, W8b).

The state machine emits ``ai.say:<line>`` (``transition``, ``no_recipients``, ``recovery``,
``max_duration``), ``ai.say_if_floor:<line>`` (speak only while the AI holds the floor) and
``ai.say_cut`` (stop the line in progress) effects. The supervisor routes every ``ai.say*`` effect
to :class:`LineSpeaker`. ``call-state.md`` lists the effects; only ``transition`` emits
``ai.line_done``, which the state machine waits for before it holds the caller.

No pre-rendered audio exists yet (L-a in S1-5), so a line uses the agent's ``generate_reply``
fallback, except a line asked for while the ``escalate`` tool call is open: with a realtime model it
travels in the tool result (:meth:`LineSpeaker.in_tool`). ``audio_for`` is the hook for pre-rendered
audio.

The handler never waits on playout: it runs inside the supervisor lock, and submitting
``ai.line_done`` takes that lock. Playout is awaited in a tracked background task.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterable, Awaitable, Callable, Coroutine
from typing import Any, Final, Protocol

from livekit import rtc
from livekit.agents import AgentSession
from livekit.agents.voice.events import SpeechCreatedEvent
from livekit.agents.voice.speech_handle import SpeechHandle

from receptionist.model_session import ModelSession

logger = logging.getLogger(__name__)

LINE_TRANSITION: Final = "transition"
LINE_NO_RECIPIENTS: Final = "no_recipients"
LINE_RECOVERY: Final = "recovery"
LINE_MAX_DURATION: Final = "max_duration"
# S1-4c PR B: the no-promise twins. They promise nothing and ask for no name or number.
LINE_NO_RECIPIENTS_TWIN: Final = (
    "Tell the guest in one or two short sentences that nobody from the front desk team can join "
    "right now. Do not promise a callback and do not ask for their name or number. Then ask if "
    "there is anything else you can help with."
)
RECOVERY_UNANSWERED_TWIN: Final = (
    "Tell the guest you are back with them: the front desk team could not join just now. Do not "
    "promise a callback and do not ask for their name or number."
)
LINE_INSTRUCTIONS: Final[dict[str, str]] = {
    LINE_TRANSITION: (
        "Tell the guest in one short sentence that you are connecting them with a member of the "
        "front desk team now, and ask them to stay on the line. Say nothing else."
    ),
    LINE_NO_RECIPIENTS: (
        "Tell the guest in one or two short sentences that nobody from the front desk team can "
        "join right now and that the team will call them back, then ask if there is anything else "
        "you can help with."
    ),
    LINE_MAX_DURATION: (
        "Tell the guest briefly that the call has reached its time limit and that the front desk "
        "team can help further, then say goodbye."
    ),
}
RECOVERY_INSTRUCTIONS: Final[dict[str, str]] = {  # keyed by recovery reason
    "unanswered": (
        "Tell the guest you are back with them: the front desk team could not join just now and "
        "will call them back."
    ),
    "staff_left": "Tell the guest you are back with them: the team member had to leave the call.",
    "hold_limit": "Tell the guest you are back with them and thank them for holding.",
    "returned_to_ai": (
        "Tell the guest you are back with them: the team member has handed the call back to you."
    ),
}
RECOVERY_DEFAULT: Final = "Tell the guest you are back with them."
# S1-4c G2: line 1b replaces the no-promise twin when the callback record can take a name.
OFFER_AFTER_RECOVERY: Final = "Tell the guest you are back with them, then say this: "
RECOVERY_TAIL: Final = (
    " Then carry on from where the call left off, without asking again for anything they already "
    "told you."
)

# The lines the machine asks for while the escalate tool call is still open (T10 and T11).
TOOL_LINES: Final = frozenset({LINE_TRANSITION, LINE_NO_RECIPIENTS})
# The tool result stays in the conversation, so the rule is for this one reply only.
TOOL_LINE_TAIL: Final = " Do not call any tool in this reply; afterwards carry on as normal."
ESCALATE_TOOL: Final = "escalate"  # the tool whose result carries the line

AudioSource = Callable[[str], AsyncIterable[rtc.AudioFrame] | None]


def no_audio_assets(line: str) -> AsyncIterable[rtc.AudioFrame] | None:
    """Production default: no pre-rendered line audio exists yet."""
    return None


def agent_session_of(ai: object) -> AgentSession[Any] | None:
    """The live ``AgentSession`` behind the current AI session, or None when there is none."""
    if isinstance(ai, ModelSession):
        return None if ai.closed else ai.session
    if isinstance(ai, AgentSession):
        return ai
    return None


def answers_tool_results(session: Any) -> bool:
    """Whether the session's model answers a tool result by itself (a realtime model such as
    Gemini Live). The text pipeline does not: its session has no realtime model."""
    try:
        capabilities = session.current_agent.realtime_llm_session.capabilities
        return bool(capabilities.auto_tool_reply_generation)
    except AttributeError, RuntimeError:
        return False


def escalate_results(session: Any, words: str) -> int:
    """How many ``escalate`` results that carry ``words`` the SDK has handed to the session's model
    plugin. The result of another escalation (a callback, a message) does not count. The SDK hands
    a result over when no speech is current or queued (livekit-agents 1.8.12,
    agent_activity.py:5044, update_chat_ctx); the plugin then queues it for Gemini."""
    items = session.current_agent.realtime_llm_session.chat_ctx.items
    return sum(
        1
        for item in items
        if item.type == "function_call_output"
        and item.name == ESCALATE_TOOL
        and words in item.output
    )


class CallbackOffer(Protocol):
    """Line 1b for a saved callback record (``callback_call.UnansweredOffer``)."""

    async def wait(self) -> None: ...

    def take(self) -> str | None:
        """The instruction that carries the line (the window is then open), or None."""
        ...

    def failed(self) -> None:
        """The model could not be asked to say it."""
        ...


class LineSpeaker:
    def __init__(
        self,
        *,
        current_ai: Callable[[], object | None],
        submit_line_done: Callable[[], Awaitable[object]],
        reason_of: Callable[[], str | None],
        floor_is_ai: Callable[[], bool],
        audit: Callable[[str], None],
        audio_for: AudioSource = no_audio_assets,
        promise: Callable[[], Awaitable[bool]] | None = None,
        stopping: Callable[[], bool] | None = None,
        offer: CallbackOffer | None = None,
    ) -> None:
        self._offer = offer
        self._current_ai = current_ai
        # True once the call is stopping (a spend stop or a provider error): a line that waits for
        # the callback record must not speak then (S1-4c F1, review P4).
        self._stopping = stopping
        # Whether a callback may be promised (a saved callback record). None: never promised.
        self._promise = promise
        self._submit = submit_line_done
        self._reason_of = reason_of
        self._floor_is_ai = floor_is_ai
        self._audit = audit
        self._audio_for = audio_for
        self._tasks: set[asyncio.Task[None]] = set()
        self._handle: SpeechHandle | None = None
        self._cut = False
        # Bumped by every line request and every cut: a line waiting on the callback record speaks
        # only if nothing newer has been asked or cut in the meantime.
        self._generation = 0
        # The escalate tool call that is open now (in_tool): the line it asked for, with its
        # generation, and the listener for the model's own reply to the tool result.
        self._in_tool = False
        self._tool_line: tuple[str, int] | None = None
        self._armed: Callable[[], object] | None = None

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def __call__(self, effect: str) -> None:
        head, _, arg = effect.partition(":")
        if head == "ai.say_cut":
            self._generation += 1
            self._disarm()
            handle = self._handle
            if handle is not None and not handle.done():
                handle.interrupt(force=True)
                self._cut = True
                self._audit("say.cut")
            return
        if head == "ai.say_if_floor":
            if not self._floor_is_ai():
                self._audit("say.skipped_floor")
                return
        elif head != "ai.say":
            return
        await self._say(arg)

    async def in_tool[T](self, work: Awaitable[T]) -> tuple[T, str | None]:
        """Run ``work`` (the machine's step for an escalation) while the ``escalate`` tool call is
        open. Returns its result and the words the tool result must carry, or ``None``.

        A reply asked for from inside an open tool call is never heard. Gemini answers nothing until
        it has the tool's result, and the SDK sends that result only when no speech is current or
        queued (livekit-agents 1.8.12, agent_activity.py:5044): the two wait for each other until
        the plugin gives up after 5 s (realtime_api.py:970). So a line asked for here (T10, T11) is
        put in the tool result, and the model's own reply to that result is the line. A recorded
        line, once there is one, plays at once instead; if it cannot, the tool result takes over.
        For ``transition`` the first reply after the result is followed and its end starts the hold;
        the machine's ``transition_line`` timer stays the backstop. A model that does not answer
        tool results by itself keeps the requested reply."""
        self._in_tool = True
        self._tool_line = None
        try:
            result = await work
            return result, await self._tool_words()
        finally:
            self._in_tool = False
            self._tool_line = None

    async def _tool_words(self) -> str | None:
        """The words for the tool result, chosen before the tool returns; ``None`` when no line
        was asked for, it is no longer wanted, or a recorded line plays instead."""
        asked = self._tool_line
        if asked is None:
            return None
        line, generation = asked
        names_callback = self._promises_callback(line)
        promised = await self._may_promise() if names_callback else False
        if names_callback and not promised:
            await self._wait_for_offer()
        if not self._still_wanted(generation):
            return None
        session = agent_session_of(self._current_ai())
        if session is None:
            return None
        offered = self._take_offer(line) if names_callback and not promised else None
        text = offered or self._text_for(line, promised=promised)
        if text is None:
            return None
        handle = None if offered else self._say_recorded(line, session)
        if handle is not None:
            self._follow(line, handle)  # local audio: it needs neither the model nor the result
            return None
        words = text + TOOL_LINE_TAIL
        if line == LINE_TRANSITION:
            self._follow_next_reply(session, words)
        self._audit(f"say.in_tool_result:{line}")
        return words

    def _follow_next_reply(self, session: AgentSession[Any], words: str) -> None:
        """Take the first reply the model starts by itself AFTER the SDK handed the tool result with
        ``words`` to the plugin as the transition line. Armed before the tool returns. A reply that
        starts earlier (the caller spoke while the tool call was open) is not the line and does not
        use up the listener; when no later reply starts, the ``transition_line`` timer starts the
        hold. A reply that arrives between the hand-over and Gemini reading the result is taken as
        the line (README L-83)."""
        try:
            given = escalate_results(session, words)
        except Exception as exc:  # the escalation is committed: its tool result must not fail
            logger.warning("line reply not followed (%s)", type(exc).__name__)
            self._audit("say.not_followed")
            return

        def on_speech(event: SpeechCreatedEvent) -> None:
            if event.user_initiated:
                return  # a reply somebody asked for: not the answer to the tool result
            if (
                agent_session_of(self._current_ai()) is not session
                or not self._floor_is_ai()
                or (self._stopping is not None and self._stopping())
            ):
                self._disarm()  # another session, a hold, an end or a stop: no longer wanted
                return
            if escalate_results(session, words) <= given:
                self._audit("say.reply_before_result")
                return
            self._disarm()
            self._cut = False
            self._handle = event.speech_handle
            self._audit(f"say.played:{LINE_TRANSITION}")
            self._spawn(self._after_own_reply(event.speech_handle))

        session.on("speech_created", on_speech)
        self._armed = lambda: session.off("speech_created", on_speech)

    def _disarm(self) -> None:
        armed, self._armed = self._armed, None
        if armed is not None:
            armed()

    async def _after_own_reply(self, handle: SpeechHandle) -> None:
        """The hold starts at once only when the caller heard the line. A reply without a word, or
        one the caller talked over, leaves the hold to the ``transition_line`` timer."""
        try:
            await handle.wait_for_playout()
        except Exception as exc:
            logger.warning("line playout wait failed (%s)", type(exc).__name__)
        if self._cut or self._handle is not handle:
            return
        words = any(getattr(item, "role", None) == "assistant" for item in handle.chat_items)
        if handle.interrupted or not words:
            self._audit(f"say.unspoken:{LINE_TRANSITION}")
            return
        await self._line_done()

    def _promises_callback(self, line: str) -> bool:
        """The lines that name a callback: the no-recipients line and the unanswered recovery."""
        if line == LINE_NO_RECIPIENTS:
            return True
        return line == LINE_RECOVERY and self._reason_of() == "unanswered"

    async def _say(self, line: str) -> None:
        self._generation += 1
        self._disarm()
        if self._in_tool and line in TOOL_LINES:
            session = agent_session_of(self._current_ai())
            if session is not None and answers_tool_results(session):
                self._tool_line = (line, self._generation)
                return
        if self._promises_callback(line):
            # The choice waits for the callback record: it is made in the playout task, never here.
            self._spawn(self._choose_then_play(line, self._generation))
            return
        text = self._text_for(line, promised=False)
        if text is None:
            self._audit("say.unknown_line")
            return
        await self._play(line, text)

    async def _may_promise(self) -> bool:
        """Whether the callback may be promised; a check that fails is no promise."""
        if self._promise is None:
            return False
        try:
            return await self._promise()
        except Exception as exc:
            logger.warning("callback promise not decided (%s)", type(exc).__name__)
            return False

    def _still_wanted(self, generation: int) -> bool:
        """Read after the callback record was awaited: say nothing if the floor moved (or the call
        ended, whose floor is none), another line was asked or cut meanwhile, or the call stopped.
        Nothing is spoken over anyone."""
        if not self._floor_is_ai():
            self._audit("say.skipped_floor")
            return False
        if generation != self._generation:
            self._audit("say.cut")
            return False
        if self._stopping is not None and self._stopping():
            self._audit("say.skipped_stopping")  # the call stopped while the record was awaited
            return False
        return True

    async def _wait_for_offer(self) -> None:
        if self._offer is None:
            return
        try:
            await self._offer.wait()
        except Exception as exc:
            logger.warning("callback offer not decided (%s)", type(exc).__name__)

    def _take_offer(self, line: str) -> str | None:
        if self._offer is None:
            return None
        try:
            words = self._offer.take()
        except Exception as exc:
            logger.warning("callback offer not made (%s)", type(exc).__name__)
            return None
        if words is None or line != LINE_RECOVERY:
            return words
        return OFFER_AFTER_RECOVERY + words

    async def _choose_then_play(self, line: str, generation: int) -> None:
        promised = await self._may_promise()
        if not promised:
            await self._wait_for_offer()
        if not self._still_wanted(generation):
            return
        offered = None
        if not promised and agent_session_of(self._current_ai()) is not None:
            offered = self._take_offer(line)
        text = offered or self._text_for(line, promised=promised)
        if text is None:
            self._audit("say.unknown_line")
            return
        await self._play(line, text, offered=offered is not None)

    def _text_for(self, line: str, *, promised: bool) -> str | None:
        if line == LINE_RECOVERY:
            reason = self._reason_of() or ""
            if reason == "unanswered" and not promised:
                text = RECOVERY_UNANSWERED_TWIN
            else:
                text = RECOVERY_INSTRUCTIONS.get(reason, RECOVERY_DEFAULT)
            return text + RECOVERY_TAIL
        if line == LINE_NO_RECIPIENTS and not promised:
            return LINE_NO_RECIPIENTS_TWIN
        return LINE_INSTRUCTIONS.get(line) or None

    def _say_recorded(self, line: str, session: AgentSession[Any]) -> SpeechHandle | None:
        """The recorded audio of ``line``, asked for once; ``None`` without one or when it fails."""
        frames = self._audio_for(line)
        if frames is None:
            return None
        try:
            return session.say("", audio=frames, add_to_chat_ctx=False, allow_interruptions=False)
        except Exception as exc:
            logger.warning("line audio failed (%s)", type(exc).__name__)
            return None

    def _follow(self, line: str, handle: SpeechHandle) -> None:
        self._cut = False
        self._handle = handle
        self._audit(f"say.played:{line}")
        self._spawn(self._after(line, handle))

    async def _play(self, line: str, text: str, *, offered: bool = False) -> None:
        session = agent_session_of(self._current_ai())
        if session is None:
            self._audit("say.no_session")
            if line == LINE_TRANSITION:
                # Nobody can play the line: the hold must not wait for it.
                self._spawn(self._line_done())
            return
        handle = None if offered else self._say_recorded(line, session)
        if handle is None:
            try:
                handle = session.generate_reply(instructions=text, allow_interruptions=False)
                self._audit("say.fallback")
            except Exception as exc:
                logger.warning("line reply failed (%s)", type(exc).__name__)
                self._audit("say.failed")
                if offered and self._offer is not None:
                    self._offer.failed()
                if line == LINE_TRANSITION:
                    self._spawn(self._line_done())
                return
        self._follow(line, handle)

    async def _after(self, line: str, handle: SpeechHandle) -> None:
        try:
            await handle.wait_for_playout()
        except Exception as exc:
            logger.warning("line playout wait failed (%s)", type(exc).__name__)
        if line == LINE_TRANSITION and not self._cut and self._handle is handle:
            await self._line_done()

    async def _line_done(self) -> None:
        try:
            await self._submit()
        except Exception as exc:
            logger.warning("line done not submitted (%s)", type(exc).__name__)
