"""I4: the measured AI operating metrics the agent reports at session end (``session.end_session``).

What the SDK measured, nothing more: numbers, fixed labels and the handoff evidence.
An unmeasured value is left out, never sent as zero. The usage object rides on ``end_session``;
a refusal of that object never costs the session its end. Hermetic: the contract fake stands
in for the server (its ``usage`` check mirrors ``ai_call_center.operating_metrics``).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from livekit.agents.metrics import AgentSessionUsage, LLMModelUsage, STTModelUsage, TTSModelUsage

from receptionist.config import ApiCredential, VoiceInfo
from receptionist.session_runtime import SessionEvidence
from receptionist.usage import CallUsage
from tests.contract_fake import FakeSite
from tests.session_support import END, open_call

PIPELINE = VoiceInfo(provider="livekit-inference", model="openai/gpt-4.1-mini")
REALTIME = VoiceInfo(provider="gemini-live", model="gemini-live-2.5-flash")


class FixedClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def assistant_reply(latency: float) -> SimpleNamespace:
    """A conversation item as the SDK emits it (only what CallUsage reads)."""
    return SimpleNamespace(type="message", role="assistant", metrics={"e2e_latency": latency})


def feed_replies(usage: CallUsage, *latencies: float) -> None:
    for latency in latencies:
        usage._on_item(cast(Any, SimpleNamespace(item=assistant_reply(latency))))


def raise_error(usage: CallUsage, error: BaseException) -> None:
    usage._on_error(cast(Any, SimpleNamespace(error=error)))


def model_usage() -> AgentSessionUsage:
    return AgentSessionUsage(
        model_usage=[
            LLMModelUsage(
                provider="openai",
                model="gpt-4.1-mini",
                input_tokens=1200,
                input_text_tokens=1000,
                input_audio_tokens=200,
                output_tokens=300,
                output_text_tokens=300,
            ),
            LLMModelUsage(
                provider="openai", model="gpt-4.1-mini", input_tokens=800, output_tokens=100
            ),
            STTModelUsage(provider="deepgram", model="nova", audio_duration=42.5),
            TTSModelUsage(
                provider="cartesia", model="sonic", audio_duration=18.25, characters_count=640
            ),
        ]
    )


class TestMeasured:
    def test_pipeline_numbers_are_summed_from_the_sdk_usage(self) -> None:
        usage = CallUsage(PIPELINE, clock=FixedClock())
        feed_replies(usage, 0.5, 1.5)
        out = usage.measured(model_usage())
        assert out["provider"] == "livekit-inference"
        assert out["model"] == "openai/gpt-4.1-mini"
        assert out["turns"] == 2
        assert out["llm_input_tokens"] == 2000
        assert out["llm_output_tokens"] == 400
        assert out["stt_audio_seconds"] == 42.5
        assert out["tts_audio_seconds"] == 18.25
        assert out["tts_characters"] == 640
        assert out["e2e_latency_mean_seconds"] == 1.0
        assert out["e2e_latency_max_seconds"] == 1.5
        assert out["error_count"] == 0
        assert out["rate_limit_count"] == 0
        assert out["auth_error_count"] == 0

    def test_realtime_reports_tokens_but_no_stt_or_tts_seconds(self) -> None:
        # Gemini Live: the SDK reports LLM tokens only; STT/TTS seconds are not measured there.
        usage = CallUsage(REALTIME, clock=FixedClock())
        out = usage.measured(
            AgentSessionUsage(
                model_usage=[
                    LLMModelUsage(provider="google", model="g", input_tokens=5, output_tokens=7)
                ]
            )
        )
        assert out["llm_input_tokens"] == 5
        assert out["llm_output_tokens"] == 7
        for key in ("stt_audio_seconds", "tts_audio_seconds", "tts_characters"):
            assert key not in out

    def test_latency_is_absent_until_a_reply_is_measured(self) -> None:
        out = CallUsage(REALTIME, clock=FixedClock()).measured(None)
        assert out["turns"] == 0
        assert "e2e_latency_mean_seconds" not in out
        assert "e2e_latency_max_seconds" not in out

    def test_no_sdk_usage_means_no_token_or_audio_keys(self) -> None:
        out = CallUsage(PIPELINE, clock=FixedClock()).measured(None)
        assert "llm_input_tokens" not in out
        assert "llm_output_tokens" not in out
        assert "stt_audio_seconds" not in out
        assert "tts_characters" not in out

    def test_errors_are_counted_by_class_fatal_or_not(self) -> None:
        usage = CallUsage(REALTIME, clock=FixedClock())
        raise_error(usage, Exception("429 RESOURCE_EXHAUSTED quota"))
        raise_error(usage, Exception("401 api key invalid"))
        raise_error(usage, _Recoverable("429 rate limit", recoverable=False))
        out = usage.measured(None)
        assert out["error_count"] == 3
        assert out["rate_limit_count"] == 2
        assert out["auth_error_count"] == 1

    def test_the_payload_holds_only_the_closed_vocabulary(self) -> None:
        usage = CallUsage(PIPELINE, clock=FixedClock())
        feed_replies(usage, 0.2)
        out = usage.measured(model_usage())
        assert set(out) <= {
            "provider",
            "model",
            "turns",
            "llm_input_tokens",
            "llm_output_tokens",
            "stt_audio_seconds",
            "tts_audio_seconds",
            "tts_characters",
            "e2e_latency_mean_seconds",
            "e2e_latency_max_seconds",
            "error_count",
            "rate_limit_count",
            "auth_error_count",
        }

    def test_the_log_line_is_unchanged(self) -> None:
        usage = CallUsage(PIPELINE, clock=FixedClock())
        fields = usage.fields(model_usage())
        assert fields["llm_in"] == "2000"
        assert fields["stt_audio_s"] == "42.50"
        assert fields["cost_usd"] == "unavailable"
        assert fields["errors"] == "none"


class _Recoverable(Exception):
    def __init__(self, message: str, *, recoverable: bool) -> None:
        super().__init__(message)
        self.recoverable = recoverable


class TestHandoffReport:
    def test_last_server_status_is_reported_and_unknown_status_is_none(self) -> None:
        evidence = SessionEvidence()
        assert evidence.handoff_report() == {"handoff_status": "none", "human_took_over": False}
        evidence.handoff_status = "transferred"
        evidence.human_took_over = True
        assert evidence.handoff_report() == {
            "handoff_status": "transferred",
            "human_took_over": True,
        }
        evidence.handoff_status = "something-else"
        assert evidence.handoff_report()["handoff_status"] == "none"


class TestEndSession:
    async def test_measured_usage_rides_on_end_session_with_the_handoff_evidence(
        self, site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
    ) -> None:
        async with open_call(site, credential, trusted_credential) as call:
            await call.runtime.close(
                usage={"provider": "livekit-inference", "model": "m-1", "turns": 2}
            )
            state = site.session_by_name(call.runtime.session_id or "")
            assert state is not None and state.state == "ended"
        ends = [r.params for r in site.requests if r.path == END]
        assert len(ends) == 1
        assert ends[0]["usage"] == {
            "provider": "livekit-inference",
            "model": "m-1",
            "turns": 2,
            "handoff_status": "none",
            "human_took_over": False,
        }
        assert state.usage == ends[0]["usage"]

    async def test_end_without_usage_sends_the_outcome_only(
        self, site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
    ) -> None:
        async with open_call(site, credential, trusted_credential) as call:
            await call.runtime.close()
            state = site.session_by_name(call.runtime.session_id or "")
        ends = [r.params for r in site.requests if r.path == END]
        assert len(ends) == 1 and set(ends[0]) == {"outcome"}
        assert state is not None and state.usage is None

    async def test_a_refused_usage_object_never_costs_the_session_its_end(
        self, site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
    ) -> None:
        bad: dict[str, Any] = {"model": "m-1", "not_a_metric": 1}  # an unknown key: refused whole
        async with open_call(site, credential, trusted_credential) as call:
            outcome = await call.runtime.close(usage=bad)
            state = site.session_by_name(call.runtime.session_id or "")
        ends = [r.params for r in site.requests if r.path == END]
        assert outcome
        assert len(ends) == 2  # refused with usage, then ended without it
        assert "usage" in ends[0] and "usage" not in ends[1]
        assert state is not None and state.state == "ended" and state.usage is None
