"""P-441: our own close of an AI session stops its Gemini reconnect, also while an open tool keeps
the SDK from closing the realtime session. Same stand-ins as test_gemini_reconnect."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from livekit.agents import Agent, llm

from receptionist import agent
from receptionist import call_contract as cc
from receptionist.model_session import ModelSession
from tests.contract_fake import FakeSite
from tests.test_gemini_reconnect import (
    CALL_END,
    SESSION_END,
    Gemini,
    GeminiRig,
    Hang,
    Talk,
    _paths,
)
from tests.test_gemini_reconnect import (
    make as base_make,
)
from tests.test_held_ai_floor import GUEST, _until

make = base_make  # the fixture


@pytest.mark.parametrize("tool", [False, True], ids=["no-tool", "tool-open"])
@pytest.mark.parametrize("during", ["pause", "try"])
async def test_a_close_in_the_gap_starts_no_further_try(
    monkeypatch: pytest.MonkeyPatch, during: str, tool: bool
) -> None:
    """``ModelSession.aclose``, the close of a transfer and of every ending of the call. With a
    tool still open the SDK waits for it before it closes the realtime session."""
    what: Any = OSError("synthetic") if during == "pause" else Hang(socket=True)
    gemini = Gemini(monkeypatch, "ok", what, what, what)
    talk = Talk()
    errors: list[Any] = []
    talk.session.on("error", errors.append)
    await talk.up(gemini)
    if tool:
        gemini.conn.call("book")
        await _until(lambda: talk.writes)
    gemini.conn.go_away()
    await _until(lambda: gemini.n == 2)
    model = ModelSession(talk.session, lambda *_: None, agent=talk.agent)
    closing = asyncio.ensure_future(model.aclose())
    await asyncio.sleep(10)
    assert gemini.n == 2, "a new try while the session was closing"
    assert not gemini.attempts[1].socket and errors == []
    talk.release.set()
    await asyncio.wait_for(closing, 10)
    assert talk.writes == (["write"] if tool else [])


@pytest.mark.parametrize("path", ["silence", "discard", "superseded", "old-close"])
async def test_a_session_given_up_connects_no_more_and_a_newer_one_does(
    make: Callable[..., GeminiRig], path: str
) -> None:
    rig = make()
    await rig.up()
    old = await rig.factory.start()
    await _until(lambda: rig.gemini.n == 2 and rig.gemini.attempts[1].entered)
    if path == "silence":
        old.silence()
    elif path == "discard":
        await rig.factory.discard(old)
    elif path == "superseded":  # its start has not returned when the next one begins
        rig.factory._starting[old.session] = old
    else:
        await old.aclose()
    newer = await rig.factory.start()
    await _until(lambda: rig.gemini.n == 3 and rig.gemini.attempts[2].entered)
    assert old.agent.llm.stopped.is_set() and not newer.agent.llm.stopped.is_set()
    rig.gemini.attempts[1].conn.go_away()
    await asyncio.sleep(1)
    assert rig.gemini.n == 3
    rig.gemini.attempts[2].conn.go_away()
    await _until(lambda: rig.gemini.n == 4 and rig.gemini.attempts[3].entered)
    await newer.aclose()
    await old.aclose()


async def test_a_pipeline_session_has_nothing_to_stop() -> None:
    plain: Any = SimpleNamespace()
    ModelSession(plain, lambda *_: None, agent=Agent(instructions="t")).stop_retrying()


@pytest.mark.parametrize("end", ["transferred", "hang-up"])
async def test_a_tool_open_at_a_transfer_or_hang_up_gets_no_further_try(
    make: Callable[..., GeminiRig], site: FakeSite, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    release = asyncio.Event()
    writes: list[str] = []

    class Tooled(agent.Receptionist):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)

        @llm.function_tool
        async def slow_write(self) -> str:
            """Write."""
            writes.append("write")
            await release.wait()
            return "committed"

    monkeypatch.setattr(agent, "Receptionist", Tooled)
    hang = Hang(socket=True)
    rig = make(hang, hang, hang)
    await rig.up()
    if end == "transferred":
        await rig.escalate("T32")
        await rig.staff_join()
        await rig.decided()
    rig.gemini.conn.call("slow_write")
    await _until(lambda: writes)
    rig.gemini.conn.go_away()
    await _until(lambda: rig.gemini.n == 2)
    if end == "transferred":
        done = asyncio.ensure_future(rig.sup.submit(rig.sup.event(cc.EVENT_ADMISSION_COMPLETED)))
    else:
        rig.leave(GUEST)
    await asyncio.sleep(6)
    assert rig.gemini.n == 2 and not rig.gemini.attempts[1].socket
    release.set()
    if end == "transferred":
        await done
        await asyncio.sleep(1)
        assert rig.state == cc.STATE_TRANSFERRED and rig.sup.machine.ctx.end_reason is None
    else:
        await rig.job.finished()
        assert rig.sup.machine.ctx.end_reason == "guest_hangup"
        assert _paths(site, CALL_END) == 1 and _paths(site, SESSION_END) == 1
    assert writes == ["write"] and rig.gemini.n == 2
