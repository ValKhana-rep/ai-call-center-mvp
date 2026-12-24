"""The fresh model-session factory for the receptionist (S1-4b, item b).

A handoff closes the AI's session (session 1) while the call goes on, and a later return to the AI
needs a new session (B-prime). A closed ``RealtimeSession`` is dead, and the Gemini client it owns
is closed with it; ``AgentSession.start`` also resets the usage collector. So every start builds a
new ``AgentSession`` and a new realtime model, and the closed session's usage is appended to the
call's usage sink before the next start can reset it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any, Final, Protocol, cast

from livekit import rtc
from livekit.agents import Agent, AgentSession, llm
from livekit.agents.voice.events import CloseEvent

from receptionist.booking import BookingRecord
from receptionist.session_policy import start_session

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from livekit.agents.metrics.usage import AgentSessionUsage

# The time the cleanup of a start that raised may take before the call goes on (S1-4c F1, round 6).
START_CLEANUP_LIMIT_S = 3.0
# The first start's limit (P-426): one attempt, where a later start has two. Not measured yet.
FIRST_START_LIMIT_S: Final = 20.0
# Cleanups that outlived their limit and are still running.
_cleanups: set[asyncio.Future[Any]] = set()


def _settled(task: asyncio.Future[Any]) -> None:
    _cleanups.discard(task)
    if not task.cancelled():
        task.exception()  # read here: a start given up has no caller to raise it


def silence_failed_start(session: AgentSession[Any]) -> bool:
    """Input and output of a start that raised off. True when both are."""
    silent = True
    for name in ("input", "output"):
        try:
            getattr(session, name).set_audio_enabled(False)
        except Exception as exc:
            logger.warning("failed start not silenced (%s)", type(exc).__name__)
            silent = False
    return silent


async def close_failed_start(session: AgentSession[Any]) -> bool:
    """Close what a start that raised left behind, or a session that started and may not run
    (:meth:`ModelSessionFactory.discard`, closed by the SDK's own ``aclose``). True when all of it
    is gone.

    With :func:`held_ai_silent` the one place that reads private names of the pinned
    livekit-agents 1.8.12 (a test fails when they change). ``AgentSession.start`` starts RoomIO,
    then the activity in its own task; when either raises it closes neither, and ``aclose()``
    returns at once because ``_started`` is false (agent_session.py:1346). So the RoomIO (room
    listeners, stream handlers, tasks), our published track and the activity (the realtime model
    session, its tasks) are closed here."""
    try:
        room_io: Any = session._room_io
        activities = [a for a in (session._activity, session._next_activity) if a is not None]
        forward: Any = session._forward_audio_atask
        audio_output: Any = room_io._audio_output if room_io is not None else None
    except AttributeError as exc:
        logger.warning("failed start not closed (%s)", type(exc).__name__)
        return False
    half = START_CLEANUP_LIMIT_S / 2
    close_main: Any = room_io.aclose if room_io is not None else None
    if getattr(session, "_started", False) is True:
        # The start finished: aclose() works, and closes the activity and RoomIO itself.
        close_main, activities, forward = session.aclose, [], None

    unpublished: set[str] = set()

    async def unpublish() -> None:
        # RoomIO's close never unpublishes.
        publication = audio_output._publication if audio_output is not None else None
        if publication is not None and publication.sid not in unpublished:
            unpublished.add(publication.sid)
            await room_io.room.local_participant.unpublish_track(publication.sid)

    async def close_room_io() -> None:
        # P-332: a slow close is not cancelled. Our track comes down without it after half the
        # limit, and again after it for a publication that appeared in between.
        closing = asyncio.ensure_future(close_main())
        try:
            await asyncio.wait({closing}, timeout=half)
            await unpublish()
        finally:
            await closing
            await unpublish()

    async def close_all() -> bool:
        parts = [activity.aclose() for activity in activities]
        if close_main is not None:
            parts.append(close_room_io())
        if forward is not None:
            forward.cancel()
        failed = [
            result
            for result in await asyncio.gather(*parts, return_exceptions=True)
            if isinstance(result, BaseException)
        ]
        for result in failed:
            logger.warning("failed start not closed (%s)", type(result).__name__)
        return not failed

    task = asyncio.create_task(close_all())
    _cleanups.add(task)
    task.add_done_callback(_cleanups.discard)
    await asyncio.wait({task}, timeout=START_CLEANUP_LIMIT_S)
    if not task.done():
        logger.warning("failed start still closing at the limit")
        return False
    return task.result()


def held_ai_silent(hold: Any, session: Any, published: Iterable[Any]) -> bool:
    """Whether the held AI, whose track stays published for T31, is silent (floor-control.md
    section 3). ``published`` is every local audio publication. All of it is read at one moment,
    with no await; whatever is missing, raises or is unknown is not silent.

    Output off is not enough: a generation takes its audio output when it starts
    (agent_activity.py:4534), so one from before the hold could still send frames. For the same
    reason a good answer stays good while the output is off: no later one has a way to the
    track."""
    try:
        output = session._room_io._audio_output  # voice/room_io/_output.py
        speech, flushing = session.current_speech, output._flush_task
        return (
            hold.settled is True
            and session.output.audio_enabled is False
            and all(pub.sid == output._publication.sid for pub in published)
            # An interrupted speech whose tool is still open is not done, but its last
            # generation is once its audio has ended (agent_activity.py:4938).
            and (
                speech is None
                or speech.done() is True
                or (speech.interrupted is True and speech._generations[-1].done() is True)
            )
            # The playout: no open segment, no frame waiting, in hand or half filled, and an
            # empty source (clear_buffer alone does not empty it).
            and output._pushed_duration == 0
            and output._audio_buf.empty() is True
            and output._audio_bstream.buffered_duration == 0
            and output._forwarding_idle.is_set() is True
            and (flushing is None or flushing.done() is True)
            and output._audio_source.queued_duration == 0
        )
    except Exception as exc:
        logger.debug("held ai not shown silent (%s)", type(exc).__name__)
        return False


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
        *,
        agent: Any = None,  # a Receptionist (booking_record, S1-4c F2)
    ) -> None:
        self._session = session
        self._usage_sink = usage_sink
        self._history_sink = history_sink
        self._agent: Any = agent
        self._closed = False
        self._close_done = False

    @property
    def session(self) -> AgentSession[None]:
        return self._session

    @property
    def agent(self) -> Any:
        return self._agent

    @property
    def closed(self) -> bool:
        return self._closed

    def booking_record(self) -> BookingRecord:
        """What this session's bookings may be (S1-4c F2). Until its close has succeeded the answer
        is "unsettled": a close that raised or was cancelled leaves the outcome open."""
        if not self._close_done:
            return "unsettled"
        if self._agent is None:
            return "none"
        return cast(BookingRecord, self._agent.booking_record())

    def stop_retrying(self) -> None:
        """This session is being closed or given up: its model connects no more (P-441)."""
        stop = getattr(getattr(self._agent, "llm", None), "stop_retrying", None)
        if stop is not None:  # the Gemini model only
            stop()

    def silence(self) -> None:
        """Input and output off (S1-4c F1, P-309): no audio goes in or out of this session. Used
        only when its close went past the limit; the close itself goes on. Both are switched off
        even if one fails; the first error is raised after both (review P5)."""
        self.stop_retrying()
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
        self.stop_retrying()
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
        self._close_done = True  # only a close that finished (not raised, not cancelled)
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
    Every started session is kept in ``started`` so the recovery seed can read their bookings.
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
        on_start_failed: Callable[[AgentSession[Any], bool], None] | None = None,
        on_start_gone: Callable[[AgentSession[Any]], None] | None = None,
    ) -> None:
        self._on_start_failed = on_start_failed
        self._on_start_gone = on_start_gone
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
        self.started: list[ModelSession] = []
        self._given_up: list[AgentSession[Any]] = []
        self._starting: dict[AgentSession[Any], ModelSession] = {}

    async def start(
        self,
        seed: llm.ChatContext | None = None,
        *,
        before_start: Callable[[AgentSession[None]], None] | None = None,
    ) -> ModelSession:
        for older in self._starting.values():  # superseded while its start still runs
            older.stop_retrying()
        model = self._new_model()
        session: AgentSession[None] = AgentSession(**self._session_options)
        self._attach_usage(session)
        session.on("close", lambda event, s=session: self._on_close(event, s))
        agent = self._make_agent(model, seed)
        if before_start is not None:
            before_start(session)  # no await from here to the SDK start
        # The room options (audio only, pinned guest identity, no delete on close) are applied by
        # the same policy function as the first session.
        model = ModelSession(session, self._usage_sink, self._history_sink, agent=agent)
        self._starting[session] = model
        try:
            await start_session(session, agent, self._room, guest_identity=self._guest_identity)
            if any(item is session for item in self._given_up):  # back after its limit
                raise TimeoutError("the first start came back after its limit")
        except BaseException:  # a raise, or the shutdown's cancel
            # S1-4c F2: an action it sent cannot be ruled out. Its close never finishes, so its
            # bookings read as "unsettled" for the rest of the call. F1's cleanup still runs.
            self.started.append(model)
            await self._discard(session)
            raise
        finally:
            self._starting.pop(session, None)
        self.starts += 1
        self.started.append(model)
        return model

    async def start_first(self, seed: llm.ChatContext | None = None) -> ModelSession:
        """The first start within FIRST_START_LIMIT_S; a start given up is never adopted."""
        began: list[AgentSession[Any]] = []
        task = asyncio.ensure_future(self.start(seed, before_start=began.append))
        _cleanups.add(task)
        task.add_done_callback(_settled)
        try:
            await asyncio.wait({task}, timeout=FIRST_START_LIMIT_S)
        except asyncio.CancelledError:
            await self._give_up(task, began)
            raise
        if task.done():
            return task.result()
        await self._give_up(task, began)
        raise TimeoutError("the first AI session did not start in time")

    async def _give_up(self, task: asyncio.Task[Any], began: list[Any]) -> None:
        if task.done():  # it came back while this call was cancelled: closed, never adopted
            if not task.cancelled() and task.exception() is None:
                await self.discard(task.result())
            return
        for session in began:  # none when the start never reached the SDK
            self._given_up.append(session)
            self._report_failed(session)  # missing and silent before anything settles the call
        task.cancel()
        await asyncio.wait({task}, timeout=START_CLEANUP_LIMIT_S)

    async def discard(self, model: ModelSession) -> None:
        """A session that started but may not run (its spend guard could not be bound): the same
        cleanup as a start that raised. Its usage is missing, and its bookings stay unsettled."""
        model.stop_retrying()
        await self._discard(model.session)

    def _report_failed(self, session: AgentSession[Any]) -> None:
        if session in self._starting:
            self._starting[session].stop_retrying()
        silent = silence_failed_start(session)
        if self._on_start_failed is not None:
            try:
                self._on_start_failed(session, silent)
            except Exception as exc:  # the cleanup still runs, and the start's error is kept
                logger.warning("failed start not recorded (%s)", type(exc).__name__)

    async def _discard(self, session: AgentSession[None]) -> None:
        """A start that raised (round 6): silenced and recorded at once, then closed. The session
        is reported gone only when the cleanup finished within its limit."""
        self._report_failed(session)
        if await close_failed_start(session) and self._on_start_gone is not None:
            self._on_start_gone(session)


def worst_booking_record(records: Iterable[BookingRecord]) -> BookingRecord:
    """The record of a call's sessions together: unsettled beats made beats none (S1-4c F2)."""
    seen = set(records)
    if "unsettled" in seen:
        return "unsettled"
    return "made" if "made" in seen else "none"
