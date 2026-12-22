"""S1-5: the ai.say* line handler against a fake agent session (no LiveKit room, no network).

The handler never waits on playout: it runs inside the supervisor lock. Playout is awaited in a
tracked background task, and only ``transition`` emits ``ai.line_done``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from livekit import rtc

from receptionist import say_lines
from receptionist.say_lines import (
    LINE_INSTRUCTIONS,
    LINE_NO_RECIPIENTS_TWIN,
    RECOVERY_DEFAULT,
    RECOVERY_INSTRUCTIONS,
    RECOVERY_TAIL,
    RECOVERY_UNANSWERED_TWIN,
    LineSpeaker,
)


async def _promised() -> bool:
    return True


async def _not_promised() -> bool:
    return False


class FakeHandle:
    def __init__(self) -> None:
        self.playout: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.interrupted: list[bool] = []

    async def wait_for_playout(self) -> None:
        await self.playout

    def interrupt(self, *, force: bool = False) -> None:
        self.interrupted.append(force)

    def done(self) -> bool:
        return self.playout.done()


class FakeAgentSession:
    def __init__(self, *, say_fails: bool = False) -> None:
        self.say_fails = say_fails
        self.says: list[dict[str, Any]] = []
        self.replies: list[dict[str, Any]] = []
        self.handles: list[FakeHandle] = []

    def say(self, text: str, **kwargs: Any) -> FakeHandle:
        if self.say_fails:
            raise RuntimeError("MARKER-say")
        self.says.append({"text": text, **kwargs})
        handle = FakeHandle()
        self.handles.append(handle)
        return handle

    def generate_reply(self, **kwargs: Any) -> FakeHandle:
        self.replies.append(kwargs)
        handle = FakeHandle()
        self.handles.append(handle)
        return handle


async def settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


class Harness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.session = FakeAgentSession()
        self.current: object | None = self.session
        self.reason: str | None = "unanswered"
        self.floor_ai = True
        self.submitted = 0
        self.audits: list[str] = []
        monkeypatch.setattr(say_lines, "agent_session_of", lambda ai: ai)

    async def submit(self) -> object:
        self.submitted += 1
        return None

    def speaker(
        self,
        audio_for: Callable[[str], AsyncIterator[rtc.AudioFrame] | None] | None = None,
        promise: Callable[[], Awaitable[bool]] | None = _promised,
    ) -> LineSpeaker:
        """The default speaker promises a callback (the saved-callback case); ``promise=None`` or
        ``_not_promised`` is the no-promise twin."""

        async def submit_line_done() -> object:
            return await self.submit()

        kwargs: dict[str, Any] = {}
        if audio_for is not None:
            kwargs["audio_for"] = audio_for
        return LineSpeaker(
            current_ai=lambda: self.current,
            submit_line_done=submit_line_done,
            reason_of=lambda: self.reason,
            floor_is_ai=lambda: self.floor_ai,
            audit=self.audits.append,
            promise=promise,
            **kwargs,
        )


async def test_transition_fallback_generate_reply_then_line_done_after_playout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = Harness(monkeypatch)
    speaker = harness.speaker()
    await speaker("ai.say:transition")
    assert harness.session.replies == [
        {"instructions": LINE_INSTRUCTIONS["transition"], "allow_interruptions": False}
    ]
    await settle()
    assert harness.submitted == 0  # nothing is submitted before the playout completes
    harness.session.handles[0].playout.set_result(None)
    await settle()
    assert harness.submitted == 1
    assert "say.fallback" in harness.audits
    assert "say.played:transition" in harness.audits


async def test_audio_asset_uses_say_without_chat_ctx_or_interruptions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = Harness(monkeypatch)

    async def frames() -> AsyncIterator[rtc.AudioFrame]:
        return
        yield  # pragma: no cover - makes this an async generator

    speaker = harness.speaker(audio_for=lambda line: frames())
    await speaker("ai.say:no_recipients")
    await settle()  # the callback choice is made in the playout task
    assert len(harness.session.says) == 1
    kwargs = harness.session.says[0]
    assert kwargs["add_to_chat_ctx"] is False
    assert kwargs["allow_interruptions"] is False
    assert harness.session.replies == []
    assert "say.fallback" not in harness.audits


async def test_say_failure_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = Harness(monkeypatch)
    harness.session.say_fails = True

    async def frames() -> AsyncIterator[rtc.AudioFrame]:
        return
        yield  # pragma: no cover

    speaker = harness.speaker(audio_for=lambda line: frames())
    await speaker("ai.say:max_duration")
    assert len(harness.session.replies) == 1
    assert "say.fallback" in harness.audits


async def test_cut_interrupts_with_force_and_suppresses_line_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = Harness(monkeypatch)
    speaker = harness.speaker()
    await speaker("ai.say:transition")
    await speaker("ai.say_cut")
    assert harness.session.handles[0].interrupted == [True]
    assert "say.cut" in harness.audits
    harness.session.handles[0].playout.set_result(None)
    await settle()
    assert harness.submitted == 0


async def test_say_if_floor_skipped_when_floor_not_ai(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = Harness(monkeypatch)
    harness.floor_ai = False
    speaker = harness.speaker()
    await speaker("ai.say_if_floor:max_duration")
    assert harness.session.replies == []
    assert "say.skipped_floor" in harness.audits


async def test_recovery_line_uses_reason_text_and_tail(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = Harness(monkeypatch)
    speaker = harness.speaker()
    for reason in [*RECOVERY_INSTRUCTIONS, "some_other_reason"]:
        harness.reason = reason
        harness.session.replies.clear()
        await speaker("ai.say:recovery")
        await settle()
        expected = RECOVERY_INSTRUCTIONS.get(reason, RECOVERY_DEFAULT) + RECOVERY_TAIL
        assert harness.session.replies[0]["instructions"] == expected


async def test_no_session_transition_submits_line_done_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = Harness(monkeypatch)
    harness.current = None
    speaker = harness.speaker()
    await speaker("ai.say:transition")
    await settle()
    assert harness.submitted == 1
    assert "say.no_session" in harness.audits


async def test_unknown_line_audited(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = Harness(monkeypatch)
    speaker = harness.speaker()
    await speaker("ai.say:not_a_line")
    assert "say.unknown_line" in harness.audits
    assert harness.session.replies == []


async def test_handler_returns_before_playout(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = Harness(monkeypatch)
    speaker = harness.speaker()
    call: Awaitable[None] = speaker("ai.say:transition")
    await asyncio.wait_for(call, timeout=1)  # completes while the playout is still pending
    assert not harness.session.handles[0].playout.done()
    assert harness.submitted == 0


# S1-4c PR B: the callback line is promised only with a saved callback record (decision 2).


async def test_no_recipients_line_is_the_no_promise_twin_without_a_saved_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = Harness(monkeypatch)
    speaker = harness.speaker(promise=_not_promised)
    await speaker("ai.say:no_recipients")
    await settle()
    assert harness.session.replies == [
        {"instructions": LINE_NO_RECIPIENTS_TWIN, "allow_interruptions": False}
    ]
    assert "call them back" not in LINE_NO_RECIPIENTS_TWIN
    assert "name or number" in LINE_NO_RECIPIENTS_TWIN


async def test_a_failed_promise_check_gives_the_twin_and_is_audited_by_name_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = Harness(monkeypatch)

    async def broken() -> bool:
        raise RuntimeError("MARKER-promise")

    speaker = harness.speaker(promise=broken)
    await speaker("ai.say:no_recipients")
    await settle()
    assert harness.session.replies[0]["instructions"] == LINE_NO_RECIPIENTS_TWIN
    assert "MARKER-promise" not in " ".join(harness.audits)


async def test_the_unanswered_recovery_line_is_the_twin_without_a_saved_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = Harness(monkeypatch)
    harness.reason = "unanswered"
    speaker = harness.speaker(promise=_not_promised)
    await speaker("ai.say:recovery")
    await settle()
    assert harness.session.replies == [
        {
            "instructions": RECOVERY_UNANSWERED_TWIN + RECOVERY_TAIL,
            "allow_interruptions": False,
        }
    ]
