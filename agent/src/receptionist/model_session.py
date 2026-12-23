"""The fresh model-session factory for the receptionist (S1-4b, item b).

A handoff closes the AI's session (session 1) while the call goes on, and a later return to the AI
needs a new session (B-prime). A closed ``RealtimeSession`` is dead, and the Gemini client it owns
is closed with it; ``AgentSession.start`` also resets the usage collector. So every start builds a
new ``AgentSession`` and a new realtime model, and the closed session's usage is appended to the
call's usage sink before the next start can reset it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, Protocol

from livekit import rtc
from livekit.agents import Agent, AgentSession, llm
from livekit.agents.voice.events import CloseEvent

from receptionist.session_policy import start_session

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from livekit.agents.metrics.usage import AgentSessionUsage


class UsageSink(Protocol):
    """Receives each closed session's usage snapshot once (the call's usage ledger), with the
    ModelSession that produced it (the ledger's identity for it)."""

    def __call__(self, usage: AgentSessionUsage, token: object | None = None) -> None: ...


HistorySink = Callable[[llm.ChatContext], None]


class ModelSession:
    """One started AI session. ``aclose`` closes it and records its usage exactly once; a close
    that raises records none."""

    def __init__(
        self,
        session: AgentSession[None],
        usage_sink: UsageSink,
        history_sink: HistorySink | None = None,
    ) -> None:
        self._session = session
        self._usage_sink = usage_sink
        self._history_sink = history_sink
        self._closed = False

    @property
    def session(self) -> AgentSession[None]:
        return self._session

    @property
    def closed(self) -> bool:
        return self._closed

    def silence(self) -> None:
        """Input and output off (S1-4c F1, P-309): no audio goes in or out of this session. Used
        only when its close went past the limit; the close itself goes on. Both are switched off
        even if one fails; the first error is raised after both (review P5)."""
        first: BaseException | None = None
        for side in (self._session.input, self._session.output):
            try:
                side.set_audio_enabled(False)
            except Exception as exc:
                first = first or exc
        if first is not None:
            raise first

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._history_sink is not None:
            # Before the close, so the sink sees the session's own turns (S1-5 recovery seed).
            try:
                self._history_sink(self._session.history.copy())
            except Exception as exc:
                logger.warning("history sink failed (%s)", type(exc).__name__)
        # A close that raises, or a usage that cannot be read, hands over nothing: a partial
        # snapshot would read as measured (S1-4c F1, review round 4). The supervisor records the
        # session's usage as missing.
        await self._session.aclose()
        # After the close, before any later start can reset the collector.
        self._usage_sink(self._session.usage, self)


class ModelSessionFactory:
    """Starts a brand-new AI session each time: a new model, a new ``AgentSession``, a new agent.

    ``new_model`` returns a new realtime model (or LLM) per call. ``make_agent(model, seed)``
    builds the agent that carries the instructions, tools and, when given, the seed chat context.
    ``attach_usage`` is the call's usage listener, attached to every session. ``on_close`` is the
    call's close listener; it receives the closing AgentSession as its second argument, so the
    caller can tell which session closed (S1-4c F1).
    ``session_options`` are the ``AgentSession`` keyword arguments (empty for the realtime path).
    """

    def __init__(
        self,
        *,
        room: rtc.Room,
        guest_identity: str,
        new_model: Callable[[], Any],
        make_agent: Callable[[Any, llm.ChatContext | None], Agent],
        session_options: Mapping[str, Any],
        attach_usage: Callable[[AgentSession[Any]], None],
        on_close: Callable[[CloseEvent, AgentSession[Any]], None],
        usage_sink: UsageSink,
        history_sink: HistorySink | None = None,
    ) -> None:
        self._room = room
        self._guest_identity = guest_identity
        self._new_model = new_model
        self._make_agent = make_agent
        self._session_options = dict(session_options)
        self._attach_usage = attach_usage
        self._on_close = on_close
        self._usage_sink = usage_sink
        self._history_sink = history_sink
        self.starts = 0

    async def start(
        self,
        seed: llm.ChatContext | None = None,
        *,
        before_start: Callable[[AgentSession[None]], None] | None = None,
    ) -> ModelSession:
        model = self._new_model()
        session: AgentSession[None] = AgentSession(**self._session_options)
        self._attach_usage(session)
        session.on("close", lambda event, s=session: self._on_close(event, s))
        agent = self._make_agent(model, seed)
        if before_start is not None:
            before_start(session)  # no await from here to the SDK start
        # The room options (audio only, pinned guest identity, no delete on close) are applied by
        # the same policy function as the first session.
        await start_session(session, agent, self._room, guest_identity=self._guest_identity)
        self.starts += 1
        return ModelSession(session, self._usage_sink, self._history_sink)
