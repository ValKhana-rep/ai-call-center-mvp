"""S1-5: the recovery starter: seed, verification sentence, shutdown, content-free log."""

from __future__ import annotations

import logging
import re
from typing import Any, cast

import pytest
from livekit.agents import llm

from receptionist import recovery
from receptionist.callback_mask import HeldValues, mask_text
from receptionist.frappe_client import FrappeClient
from receptionist.guest_context import build_context_block
from receptionist.guest_contract import CHAT_FOOTER, CHAT_HEADER
from receptionist.model_session import ModelSession
from receptionist.recovery import (
    RECOVERY_PREAMBLE,
    VERIFICATION_SENTENCES,
    RecoveryContext,
    RecoveryStarter,
    VerificationStatus,
)
from receptionist.secrets import Secret

SEEDED_RE = re.compile(r"recovery\.seeded((?: [a-z_]+=[a-z0-9_]+)+)")
GOAL = "MARKER-goal-text"
EMAIL = "MARKER-guest@example.com"


class StubSession:
    """Stands in for a started ModelSession. It is never closed in these tests."""

    def __init__(self) -> None:
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


class StubFactory:
    def __init__(self, starter: list[RecoveryStarter], *, fail: bool = False) -> None:
        self._starter = starter
        self._fail = fail
        self.seeds: list[llm.ChatContext] = []
        self.pending_during: list[str] = []

    async def start(self, seed: llm.ChatContext | None = None) -> ModelSession:
        assert seed is not None
        self.seeds.append(seed)
        self.pending_during.append(self._starter[0].pending_instructions())
        if self._fail:
            raise RuntimeError("MARKER-provider")
        return cast(ModelSession, StubSession())


def _starter(
    factory: StubFactory,
    context: RecoveryContext,
    *,
    status: VerificationStatus = "lapsed",
    started: list[object] | None = None,
    monkeypatch: pytest.MonkeyPatch,
) -> RecoveryStarter:
    async def fixed_status(trusted: FrappeClient) -> VerificationStatus:
        return status

    monkeypatch.setattr(recovery, "read_verification", fixed_status)
    sink: list[object] = started if started is not None else []
    starter = RecoveryStarter(
        factory=cast(Any, factory),
        trusted=cast(FrappeClient, object()),
        context=context,
        reason_of=lambda: "unanswered",
        origin_of=lambda: "post",
        on_started=sink.append,
    )
    factory._starter = [starter]
    return starter


def _context() -> RecoveryContext:
    context = RecoveryContext(now_ms=lambda: 0, wren_block="")
    context.note_escalation("warm_transfer", GOAL, None)
    history = llm.ChatContext.empty()
    history.add_message(role="user", content=f"my email is {EMAIL}")
    history.add_message(role="assistant", content="thanks")
    context.capture(history)
    return context


async def test_start_passes_seed_and_registers_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[object] = []
    factory = StubFactory([])
    starter = _starter(factory, _context(), started=started, monkeypatch=monkeypatch)
    session = await starter.start()
    assert started == [session]
    assert len(factory.seeds) == 1
    items = factory.seeds[0].items
    assert len(items) == 1
    assert isinstance(items[0], llm.ChatMessage)
    assert items[0].role == "user"
    assert (items[0].text_content or "").startswith(RECOVERY_PREAMBLE)


async def test_pending_instructions_set_only_during_build(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = StubFactory([])
    starter = _starter(factory, _context(), status="lapsed", monkeypatch=monkeypatch)
    await starter.start()
    assert factory.pending_during == [VERIFICATION_SENTENCES["lapsed"]]
    assert starter.pending_instructions() == ""


async def test_pending_cleared_when_the_factory_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = StubFactory([], fail=True)
    starter = _starter(factory, _context(), monkeypatch=monkeypatch)
    with pytest.raises(RuntimeError):
        await starter.start()
    assert starter.pending_instructions() == ""


async def test_seeded_log_line_is_content_free(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.INFO)
    factory = StubFactory([])
    starter = _starter(factory, _context(), monkeypatch=monkeypatch)
    await starter.start()
    seeded = [r for r in caplog.records if "recovery.seeded" in r.getMessage()]
    assert len(seeded) == 1
    message = seeded[0].getMessage()
    match = SEEDED_RE.search(message)
    assert match is not None
    fields = dict(pair.split("=") for pair in match.group(1).split())
    assert fields["origin"] == "post"
    assert fields["reason"] == "unanswered"
    assert fields["goal"] == "1"
    assert fields["verification"] == "lapsed"
    assert fields["turns"] == "2"
    for record in caplog.records:
        assert GOAL not in record.getMessage()
        assert EMAIL not in record.getMessage()
        assert "my email is" not in record.getMessage()


async def test_factory_failure_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = StubFactory([], fail=True)
    starter = _starter(factory, _context(), monkeypatch=monkeypatch)
    with pytest.raises(RuntimeError, match="MARKER-provider"):
        await starter.start()


async def _seeded_chat(
    mask: Any, block: str, monkeypatch: pytest.MonkeyPatch, held: list[Secret] | None = None
) -> list[str]:
    """The chat block's lines as they stand in the seed. ``held`` gets a name only after the
    context exists: a value given later in the call."""
    context = RecoveryContext(now_ms=lambda: 0, wren_block=block)
    context.mask = mask
    if held is not None:
        held.append(Secret("Ada Quill"))
        held.append(Secret("Data"))
    factory = StubFactory([])
    await _starter(factory, context, monkeypatch=monkeypatch).start()
    item = factory.seeds[0].items[0]
    assert isinstance(item, llm.ChatMessage)
    lines = (item.text_content or "").split("\n")
    first = lines.index(RECOVERY_PREAMBLE.split("\n")[-1]) + 1
    return lines[first : lines.index(recovery.CALL_HEADER)]


def _chat() -> str:
    # The name is split over two lines of one turn: only a mask that sees both finds it.
    return build_context_block(
        [
            {"role": "guest", "text": "I am Ada\nQuill and I ask about data"},
            {"role": "wren", "text": "thank you Ada Quill"},
        ]
    )


async def test_the_seed_chat_is_masked_and_keeps_its_fence_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held: list[Secret] = []
    # "Data" is also a word of the header line, so the mask on the whole block changes that line.
    lines = await _seeded_chat(
        lambda text: mask_text(text, HeldValues(names=held)), _chat(), monkeypatch, held
    )
    assert lines[0] == CHAT_HEADER
    assert lines[-1] == CHAT_FOOTER
    body = "\n".join(lines[1:-1])
    assert "Ada" not in body and "Quill" not in body and "data" not in body
    assert body.count("[redacted:code]") >= 3


async def test_a_mask_that_leaves_the_fences_alone_sees_the_whole_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    def mask(text: str) -> str:
        seen.append(text)
        return text.replace("Quill", "[redacted:code]")

    block = _chat()
    lines = await _seeded_chat(mask, block, monkeypatch)
    assert block in seen
    assert "\n".join(lines) == block.replace("Quill", "[redacted:code]")


async def test_a_mask_that_drops_the_text_keeps_the_fence_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lines = await _seeded_chat(lambda _text: "[redacted:code]", _chat(), monkeypatch)
    assert lines == [CHAT_HEADER, "[redacted:code]", CHAT_FOOTER]


async def test_the_seed_chat_without_a_mask_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    block = _chat()
    assert "\n".join(await _seeded_chat(None, block, monkeypatch)) == block
