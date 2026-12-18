"""A-2: one usage aggregate per logical call, over every AgentSession, settled exactly once."""

from __future__ import annotations

import logging

import pytest
from livekit.agents.metrics import AgentSessionUsage, LLMModelUsage

from receptionist.call_binding import CallBinding
from receptionist.config import VoiceInfo
from receptionist.usage import CallUsage, CallUsageLedger, UsageAggregate

VOICE = VoiceInfo("gemini-live", "gemini-3.8-live")


def _llm(input_tokens: int, output_tokens: int) -> AgentSessionUsage:
    return AgentSessionUsage(
        model_usage=[
            LLMModelUsage(
                provider="Gemini",
                model="gemini-3.8-live",
                input_tokens=input_tokens,
                input_audio_tokens=0,
                input_text_tokens=input_tokens,
                output_tokens=output_tokens,
                output_audio_tokens=output_tokens,
                output_text_tokens=0,
                output_reasoning_tokens=0,
            )
        ]
    )


def _ledger() -> CallUsageLedger:
    return CallUsageLedger(CallUsage(VOICE, clock=lambda: 0.0))


class RecordingBinder:
    def __init__(self) -> None:
        self.settled: list[tuple[str, UsageAggregate]] = []

    async def bind(self, room_name: str, job_metadata: str) -> CallBinding | None:
        return None

    async def settle(self, reservation_id: str, aggregate: UsageAggregate) -> None:
        self.settled.append((reservation_id, aggregate))

    async def connected(self, reservation_id: str) -> None:
        return None


def test_the_aggregate_sums_every_session() -> None:
    ledger = _ledger()
    ledger.add(_llm(100, 40))
    ledger.add(_llm(250, 60))
    aggregate = ledger.aggregate()
    assert aggregate.model_sessions == 2
    assert aggregate.fields["llm_in"] == "350"
    assert aggregate.fields["llm_in_text"] == "350"
    assert aggregate.fields["llm_out"] == "100"
    assert ledger.model_sessions == 2


def test_an_empty_ledger_aggregates_to_zero_sessions() -> None:
    aggregate = _ledger().aggregate()
    assert aggregate.model_sessions == 0
    assert aggregate.fields["llm_in"] == "unavailable"
    assert aggregate.fields["replies"] == "0"
    assert aggregate.fields["errors"] == "none"


def test_the_collector_sums_a_list_and_still_takes_one_usage() -> None:
    collector = CallUsage(VOICE, clock=lambda: 0.0)
    first, second = _llm(100, 40), _llm(250, 60)
    assert collector.fields([first, second])["llm_in"] == "350"
    assert collector.fields(first)["llm_in"] == "100"
    # A session with no usage makes the whole call's counts unavailable, never a partial sum.
    assert collector.fields([None, first])["llm_in"] == "unavailable"
    assert collector.fields(None)["llm_in"] == "unavailable"
    # A session that reported no LLM usage (an empty usage object) is missing usage too.
    assert collector.fields([first, AgentSessionUsage(model_usage=[])])["llm_in"] == "unavailable"


def test_no_provider_usage_is_unavailable_not_zero() -> None:
    usage = CallUsage(VOICE, clock=lambda: 0.0)
    fields = usage.fields(None)
    for key in ("llm_in", "llm_in_audio", "llm_in_text", "llm_out", "llm_out_audio"):
        assert fields[key] == "unavailable"
    assert fields["llm_out_reasoning"] == "unavailable"
    stt_usage = CallUsage(VoiceInfo("livekit-inference", "pipeline:x"), clock=lambda: 0.0)
    stt_fields = stt_usage.fields(None)
    assert (stt_fields["stt_audio_s"], stt_fields["tts_audio_s"]) == ("unavailable", "unavailable")
    assert stt_fields["tts_chars"] == "unavailable"


async def test_a_call_with_no_provider_usage_settles_as_unavailable() -> None:
    ledger = _ledger()
    binder = RecordingBinder()
    assert await ledger.settle(binder, "res-2") is True
    (reservation_id, aggregate) = binder.settled[0]
    assert reservation_id == "res-2"
    assert aggregate.model_sessions == 0
    assert aggregate.fields["llm_in"] == "unavailable"
    assert aggregate.fields["llm_out_reasoning"] == "unavailable"
    assert "0" not in [
        aggregate.fields[key] for key in ("llm_in", "llm_in_audio", "llm_out", "llm_out_text")
    ]


async def test_settle_runs_once_with_the_aggregate_of_all_sessions(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="receptionist.usage")
    ledger = _ledger()
    ledger.add(_llm(100, 40))
    ledger.add(_llm(250, 60))
    binder = RecordingBinder()
    assert await ledger.settle(binder, "res-1") is True
    assert await ledger.settle(binder, "res-1") is False
    assert len(binder.settled) == 1
    reservation_id, aggregate = binder.settled[0]
    assert reservation_id == "res-1"
    assert aggregate.model_sessions == 2
    assert aggregate.fields["llm_in"] == "350"
    messages = [r.getMessage() for r in caplog.records if r.name == "receptionist.usage"]
    assert messages.count("ledger.settle_duplicate") == 1


def test_emit_writes_one_aggregate_line(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="receptionist.usage")
    ledger = _ledger()
    ledger.add(_llm(100, 40))
    ledger.add(_llm(250, 60))
    ledger.emit()
    ledger.emit()
    lines: list[str] = [
        r.getMessage()
        for r in caplog.records
        if r.name == "receptionist.usage" and r.getMessage().startswith("usage.aggregate:")
    ]
    assert len(lines) == 1
    assert "llm_in=350" in lines[0]
    assert lines[0].endswith("model_sessions=2")
