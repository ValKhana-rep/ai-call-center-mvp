"""S1-4b (b): the fresh model-session factory (B-prime). Hermetic: ``AgentSession`` and
``start_session`` are replaced with fakes that record what the factory passes them."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, cast

import pytest
from livekit import rtc
from livekit.agents import Agent, llm

from receptionist import model_session
from receptionist.model_session import ModelSessionFactory

GUEST = "guest-test"


class FakeSession:
    """Stands in for ``AgentSession``: records options, listeners and the close."""

    created: list[FakeSession] = []  # noqa: RUF012 - reset by the fixture

    def __init__(self, **options: Any) -> None:
        self.options = options
        self.listeners: dict[str, list[Any]] = {}
        self.closed = False
        self.history = llm.ChatContext.empty()
        self.index = len(FakeSession.created)
        FakeSession.created.append(self)

    def on(self, event: str, handler: Any) -> None:
        self.listeners.setdefault(event, []).append(handler)

    async def aclose(self) -> None:
        self.closed = True

    @property
    def usage(self) -> str:
        return f"usage-{self.index}-{'closed' if self.closed else 'open'}"


class Recorder:
    def __init__(self) -> None:
        self.started: list[dict[str, Any]] = []
        self.usage: list[Any] = []  # the fake usage snapshots are strings
        self.models: list[object] = []  # what new_model returned, in order
        self.agent_models: list[object] = []  # the model each agent was built with
        self.seeds: list[object] = []
        self.attached: list[FakeSession] = []  # sessions the usage listener was attached to


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    FakeSession.created = []
    rec = Recorder()
    monkeypatch.setattr(model_session, "AgentSession", FakeSession)

    async def fake_start_session(
        session: FakeSession, agent: Agent, room: rtc.Room, *, guest_identity: str
    ) -> None:
        rec.started.append({"session": session, "agent": agent, "guest": guest_identity})

    monkeypatch.setattr(model_session, "start_session", fake_start_session)
    return rec


def factory(
    rec: Recorder,
    *,
    session_options: dict[str, Any] | None = None,
    history_sink: Callable[[llm.ChatContext], None] | None = None,
) -> ModelSessionFactory:
    def new_model() -> object:
        model = object()
        rec.models.append(model)
        return model

    def make_agent(model: Any, seed: Any) -> Agent:
        rec.agent_models.append(model)
        rec.seeds.append(seed)
        return Agent(instructions="test")

    def attach(session: Any) -> None:
        rec.attached.append(session)

    def on_close(event: Any, session: Any) -> None:
        return None

    def usage_sink(usage: Any, token: Any = None) -> None:
        del token
        rec.usage.append(usage)

    return ModelSessionFactory(
        room=cast(rtc.Room, object()),
        guest_identity=GUEST,
        new_model=new_model,
        make_agent=make_agent,
        session_options=session_options or {},
        attach_usage=attach,
        on_close=on_close,
        usage_sink=usage_sink,
        history_sink=history_sink,
    )


async def test_each_start_builds_a_new_model_and_a_new_session(recorder: Recorder) -> None:
    fac = factory(recorder)
    first = await fac.start()
    second = await fac.start()
    assert first.session is not second.session
    assert recorder.models[0] is not recorder.models[1]
    assert len(FakeSession.created) == 2 and fac.starts == 2
    agents = [entry["agent"] for entry in recorder.started]
    assert agents[0] is not agents[1]


async def test_each_agent_is_built_with_the_model_of_its_own_start(recorder: Recorder) -> None:
    fac = factory(recorder)
    await fac.start()
    await fac.start()
    assert recorder.agent_models == recorder.models


async def test_a_closed_session_is_never_reused(recorder: Recorder) -> None:
    fac = factory(recorder)
    first = await fac.start()
    await first.aclose()
    second = await fac.start()
    session_one, session_two = (entry["session"] for entry in recorder.started)
    assert session_one is not session_two
    assert session_one.closed is True and session_two.closed is False
    assert second.session is session_two


async def test_the_guest_identity_reaches_every_start(recorder: Recorder) -> None:
    fac = factory(recorder)
    await fac.start()
    await fac.start()
    assert [entry["guest"] for entry in recorder.started] == [GUEST, GUEST]


async def test_the_usage_is_recorded_once_after_the_close(recorder: Recorder) -> None:
    fac = factory(recorder)
    session = await fac.start()
    assert recorder.usage == []  # nothing is recorded while the session runs
    await session.aclose()
    await session.aclose()  # idempotent: a second close records nothing more
    assert recorder.usage == ["usage-0-closed"]
    assert session.closed is True


async def test_each_closed_session_adds_its_own_usage(recorder: Recorder) -> None:
    fac = factory(recorder)
    first = await fac.start()
    await first.aclose()
    second = await fac.start()
    await second.aclose()
    assert recorder.usage == ["usage-0-closed", "usage-1-closed"]


async def test_the_listeners_and_options_go_to_every_session(recorder: Recorder) -> None:
    fac = factory(recorder, session_options={"turn_handling": "fixed"})
    await fac.start()
    await fac.start()
    for session in FakeSession.created:
        assert session.options == {"turn_handling": "fixed"}
        assert len(session.listeners["close"]) == 1
    assert recorder.attached == FakeSession.created  # usage attached to each session


async def test_the_seed_context_reaches_the_new_agent(recorder: Recorder) -> None:
    fac = factory(recorder)
    seed = llm.ChatContext.empty()
    await fac.start(seed=seed)
    await fac.start()
    assert recorder.seeds[0] is seed
    assert recorder.seeds[1] is None  # a start without a seed carries no history


async def test_history_sink_called_once_before_close(recorder: Recorder) -> None:
    seen: list[dict[str, bool]] = []

    def sink(history: llm.ChatContext) -> None:
        # The session is still open when the sink runs; it sees the session's own history.
        seen.append({"closed": FakeSession.created[0].closed, "items": len(history.items) == 0})

    fac = factory(recorder, history_sink=sink)
    session = await fac.start()
    await session.aclose()
    await session.aclose()  # the sink is guarded by the same once-only close
    assert seen == [{"closed": False, "items": True}]
    assert recorder.usage == ["usage-0-closed"]


async def test_history_sink_failure_does_not_block_close_or_usage(recorder: Recorder) -> None:
    def sink(history: llm.ChatContext) -> None:
        raise RuntimeError("MARKER-sink")

    fac = factory(recorder, history_sink=sink)
    session = await fac.start()
    await session.aclose()
    assert session.closed is True
    assert FakeSession.created[0].closed is True
    assert recorder.usage == ["usage-0-closed"]


async def test_no_sink_default_unchanged(recorder: Recorder) -> None:
    fac = factory(recorder)
    session = await fac.start()
    await session.aclose()
    assert FakeSession.created[0].closed is True
    assert recorder.usage == ["usage-0-closed"]
