"""The ``ai.say*`` effect handler: the AI's fixed lines (S1-5, W8b).

The state machine emits ``ai.say:<line>`` (``transition``, ``no_recipients``, ``recovery``,
``max_duration``), ``ai.say_if_floor:<line>`` (speak only while the AI holds the floor) and
``ai.say_cut`` (stop the line in progress) effects. The supervisor routes every ``ai.say*`` effect
to :class:`LineSpeaker`. ``call-state.md`` lists the effects; only ``transition`` emits
``ai.line_done``, which the state machine waits for before it holds the caller.

No pre-rendered audio exists yet (L-a in S1-5), so every line uses the agent's ``generate_reply``
fallback. ``audio_for`` is the hook for pre-rendered audio.

The handler never waits on playout: it runs inside the supervisor lock, and submitting
``ai.line_done`` takes that lock. Playout is awaited in a tracked background task.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterable, Awaitable, Callable, Coroutine
from typing import Any, Final

from livekit import rtc
from livekit.agents import AgentSession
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
RECOVERY_TAIL: Final = (
    " Then carry on from where the call left off, without asking again for anything they already "
    "told you."
)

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
    ) -> None:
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

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def __call__(self, effect: str) -> None:
        head, _, arg = effect.partition(":")
        if head == "ai.say_cut":
            self._generation += 1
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

    def _promises_callback(self, line: str) -> bool:
        """The lines that name a callback: the no-recipients line and the unanswered recovery."""
        if line == LINE_NO_RECIPIENTS:
            return True
        return line == LINE_RECOVERY and self._reason_of() == "unanswered"

    async def _say(self, line: str) -> None:
        self._generation += 1
        if self._promises_callback(line):
            # The choice waits for the callback record: it is made in the playout task, never here.
            self._spawn(self._choose_then_play(line, self._generation))
            return
        text = self._text_for(line, promised=False)
        if text is None:
            self._audit("say.unknown_line")
            return
        await self._play(line, text)

    async def _choose_then_play(self, line: str, generation: int) -> None:
        promised = False
        if self._promise is not None:
            try:
                promised = await self._promise()
            except Exception as exc:
                logger.warning("callback promise not decided (%s)", type(exc).__name__)
        # The record was awaited: say nothing if the floor moved (or the call ended, whose floor is
        # none) or another line was asked or cut meanwhile. Nothing is spoken over anyone.
        if not self._floor_is_ai():
            self._audit("say.skipped_floor")
            return
        if generation != self._generation:
            self._audit("say.cut")
            return
        if self._stopping is not None and self._stopping():
            self._audit("say.skipped_stopping")  # the call stopped while the record was awaited
            return
        text = self._text_for(line, promised=promised)
        if text is None:
            self._audit("say.unknown_line")
            return
        await self._play(line, text)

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

    async def _play(self, line: str, text: str) -> None:
        session = agent_session_of(self._current_ai())
        if session is None:
            self._audit("say.no_session")
            if line == LINE_TRANSITION:
                # Nobody can play the line: the hold must not wait for it.
                self._spawn(self._line_done())
            return
        self._cut = False
        handle: SpeechHandle | None = None
        frames = self._audio_for(line)
        if frames is not None:
            try:
                handle = session.say(
                    "", audio=frames, add_to_chat_ctx=False, allow_interruptions=False
                )
            except Exception as exc:
                logger.warning("line audio failed (%s)", type(exc).__name__)
        if handle is None:
            try:
                handle = session.generate_reply(instructions=text, allow_interruptions=False)
                self._audit("say.fallback")
            except Exception as exc:
                logger.warning("line reply failed (%s)", type(exc).__name__)
                self._audit("say.failed")
                if line == LINE_TRANSITION:
                    self._spawn(self._line_done())
                return
        self._handle = handle
        self._audit(f"say.played:{line}")
        self._spawn(self._after(line, handle))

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
