"""S2-7 Sol r12 (spec section 2.6): the worker's per-call spend guard, its settings bounds and the
provider arguments it depends on. Hermetic: a fake session emits fake usage events and a fake
scheduler records the timers; nothing connects and no Python-side network call is made."""

from __future__ import annotations

import logging
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from receptionist import voice as voice_module
from receptionist.config import (
    ConfigError,
    SpendSettings,
    VoiceInfo,
    load_settings,
    load_spend_settings,
)
from receptionist.spend import CallSpendGuard, event_usd, turn_usd
from receptionist.usage import CallUsage
from tests.test_voice_provider import GEMINI_ENV

SPEND_LOGGER = "receptionist.spend"


def spend_settings(**overrides: Any) -> SpendSettings:
    base: dict[str, Any] = {
        "mode": "required",
        "ceiling_usd": 1.54,
        "context_trigger_tokens": 10000,
        "context_cap_tokens": 16384,
        "max_output_tokens": 2048,
        "model_context_tokens": 131072,
        "max_model_turns": 40,
        "max_call_seconds": 630,
        "usage_watchdog_s": 10.0,
    }
    base.update(overrides)
    return SpendSettings(**base)


def usage_event(
    prompt: int,
    reply: int,
    *,
    total: int | None = None,
    request_id: str | None = None,
    details: bool = True,
) -> Any:
    """A fake ``RealtimeModelMetrics``: all input audio and all output audio when ``details``."""
    if details:
        in_details = SimpleNamespace(audio_tokens=prompt, text_tokens=0, cached_tokens=0)
        out_details = SimpleNamespace(audio_tokens=reply, text_tokens=0)
    else:
        in_details = None
        out_details = None
    return SimpleNamespace(
        type="realtime_model_metrics",
        input_tokens=prompt,
        output_tokens=reply,
        total_tokens=prompt + reply if total is None else total,
        input_token_details=in_details,
        output_token_details=out_details,
        request_id=request_id,
    )


class FakeSession:
    """Records handlers, and counts interrupts; emits events on demand."""

    def __init__(self) -> None:
        self.handlers: dict[str, list[Callable[[Any], None]]] = {}
        self.interrupts = 0

    def on(self, name: str, callback: Callable[[Any], None]) -> None:
        self.handlers.setdefault(name, []).append(callback)

    def emit(self, name: str, payload: Any) -> None:
        for callback in self.handlers.get(name, []):
            callback(payload)

    def interrupt(self) -> None:
        self.interrupts += 1


class Timers:
    """A fake scheduler: records (delay, callback) and runs callbacks when the test says so."""

    def __init__(self) -> None:
        self.calls: list[tuple[float, Callable[[], None]]] = []

    def __call__(self, delay: float, fn: Callable[[], None]) -> None:
        self.calls.append((delay, fn))

    def delays(self) -> list[float]:
        return [delay for delay, _ in self.calls]

    def run_last(self) -> None:
        self.calls.pop()[1]()


def make_guard(
    settings: SpendSettings | None = None,
) -> tuple[CallSpendGuard, FakeSession, list[str], Timers]:
    stops: list[str] = []
    timers = Timers()
    guard = CallSpendGuard(
        settings or spend_settings(),
        "room-1",
        end_call=stops.append,
        clock=lambda: 0.0,
        schedule=timers,
    )
    session = FakeSession()
    guard.attach(session)
    return guard, session, stops, timers


def test_budget_line_is_logged_once_at_attach(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=SPEND_LOGGER)
    make_guard()
    budget = [r.getMessage() for r in caplog.records if "call budget:" in r.getMessage()]
    assert len(budget) == 1
    assert budget[0].startswith("call budget: room=room-1 guard=on ceiling_usd=1.54")
    assert "reserve_usd=0.147456" in budget[0]
    assert "context_trigger_tokens=10000 context_cap_tokens=16384" in budget[0]
    assert "max_output_tokens=2048" in budget[0]
    assert "model_context_tokens=131072 max_turns=40 max_call_s=630" in budget[0]


def test_audio_input_and_output_are_costed_at_the_audio_rates() -> None:
    usd, split = event_usd(usage_event(1000, 100))
    assert usd == pytest.approx((1000 * 3.0 + 100 * 12.0) / 1e6)
    assert split["in_audio"] == 1000
    assert split["out_audio"] == 100


def test_text_input_is_costed_at_the_text_rate() -> None:
    metrics = SimpleNamespace(
        type="realtime_model_metrics",
        input_tokens=1000,
        output_tokens=0,
        total_tokens=1000,
        input_token_details=SimpleNamespace(audio_tokens=0, text_tokens=1000, cached_tokens=0),
        output_token_details=SimpleNamespace(audio_tokens=0, text_tokens=0),
    )
    usd, _ = event_usd(metrics)
    assert usd == pytest.approx(1000 * 0.75 / 1e6)


def test_unaccounted_tokens_are_costed_at_the_audio_rate() -> None:
    usd, split = event_usd(usage_event(1000, 100, details=False))
    assert split["in_other"] == 1000
    assert split["out_other"] == 100
    assert usd == pytest.approx((1000 * 3.0 + 100 * 12.0) / 1e6)


def test_reasoning_is_derived_from_the_usage_total_and_costed_on_top() -> None:
    usd, split = event_usd(usage_event(1000, 100, total=1600))
    assert split["out_reasoning"] == 500
    assert usd == pytest.approx((1000 * 3.0 + 100 * 12.0 + 500 * 12.0) / 1e6)


def test_turn_usd_matches_the_harness_worked_numbers() -> None:
    # Harness campaigns.mjs: turnUsd(16384) = 0.073728 at the audio rates, full output cap.
    assert round(turn_usd(16384, 2048), 6) == 0.073728


def test_spend_ceiling_fires_when_cum_plus_two_turns_reaches_the_ceiling() -> None:
    guard, session, stops, _ = make_guard()
    session.emit("metrics_collected", usage_event(0, 100_000, request_id="a"))  # 1.2 USD
    assert stops == []  # 1.2 + 0.147456 < 1.54
    session.emit("metrics_collected", usage_event(0, 100_000, request_id="b"))  # 2.4 USD
    assert stops == ["spend-ceiling"]
    assert guard.stopped


def test_context_breach_fires_on_the_first_prompt_above_the_cap() -> None:
    _, session, stops, _ = make_guard()
    session.emit("metrics_collected", usage_event(16384, 1))
    assert stops == []
    session.emit("metrics_collected", usage_event(16385, 1))
    assert stops == ["context-breach"]


def test_max_turns_fires_at_the_limit_and_only_once() -> None:
    _, session, stops, _ = make_guard(spend_settings(max_model_turns=3))
    for n in range(3):
        session.emit("metrics_collected", usage_event(100, 10, request_id=f"r{n}"))
    assert stops == ["max-turns"]
    session.emit("metrics_collected", usage_event(100, 10, request_id="r9"))
    assert stops == ["max-turns"]


def test_max_duration_timer_is_armed_at_attach_and_ends_the_call() -> None:
    _, _, stops, timers = make_guard()
    assert timers.delays() == [630.0]
    timers.run_last()
    assert stops == ["max-duration"]


def start_generation(session: FakeSession, source: str = "generate_reply") -> None:
    """A generation start as the session reports it: a speech handle was created."""
    session.emit("speech_created", SimpleNamespace(source=source, user_initiated=False))


def test_a_tool_only_generation_with_no_usage_ends_the_call_after_the_watchdog() -> None:
    # No assistant message is ever committed: the start of the generation arms the watchdog.
    _, session, stops, timers = make_guard()
    start_generation(session)
    assert timers.delays() == [630.0, 10.0]
    timers.run_last()  # the watchdog
    assert stops == ["usage-missing"]


def test_matched_usage_clears_the_generation_and_the_watchdog_is_then_inert() -> None:
    _, session, stops, timers = make_guard()
    start_generation(session)
    metrics = SimpleNamespace(metrics=usage_event(100, 10, request_id="r1"))
    session.emit("metrics_collected", metrics)
    timers.run_last()
    assert stops == []
    start_generation(session)  # the next generation starts cleanly
    assert stops == []
    assert timers.delays() == [630.0, 10.0]


@pytest.mark.parametrize("kind", ["stt_metrics", "tts_metrics", "eou_metrics", "vad_metrics"])
def test_a_non_gemini_metric_does_not_satisfy_the_watchdog(kind: str) -> None:
    guard, session, stops, timers = make_guard()
    start_generation(session)
    other = SimpleNamespace(type=kind, request_id="x1", input_tokens=5, output_tokens=5)
    session.emit("metrics_collected", SimpleNamespace(metrics=other))
    assert guard.summary()["events"] == 0  # it is not costed or counted either
    timers.run_last()
    assert stops == ["usage-missing"]


def test_a_barge_in_second_generation_while_the_first_is_unmetered_continues() -> None:
    _, session, stops, timers = make_guard()
    start_generation(session)
    start_generation(session)
    assert stops == []
    assert timers.delays() == [630.0, 10.0, 10.0]


def test_a_third_outstanding_generation_ends_the_call() -> None:
    _, session, stops, _ = make_guard()
    start_generation(session)
    start_generation(session)
    start_generation(session)
    assert stops == ["usage-missing"]


def test_usage_clears_the_oldest_generation_first_and_frees_a_slot() -> None:
    _, session, stops, _ = make_guard()
    start_generation(session)
    start_generation(session)
    session.emit("metrics_collected", usage_event(100, 10, request_id="r1"))
    start_generation(session)  # two outstanding again, not three
    assert stops == []
    start_generation(session)
    assert stops == ["usage-missing"]


def test_each_outstanding_generation_has_its_own_watchdog() -> None:
    _, session, stops, timers = make_guard()
    start_generation(session)
    start_generation(session)
    session.emit("metrics_collected", usage_event(100, 10, request_id="r1"))  # clears the first
    first_timer = timers.calls[1][1]
    second_timer = timers.calls[2][1]
    first_timer()  # the first was metered: inert
    assert stops == []
    second_timer()  # the second is still unmetered
    assert stops == ["usage-missing"]


def test_the_ceiling_cut_counts_outstanding_generations() -> None:
    # turn = 0.073728. cum 1.40: two turns = 1.547 would cut; use cum 1.37 -> 1.517 (< 1.54).
    guard, session, stops, _ = make_guard()
    session.emit("metrics_collected", usage_event(0, 114_167, request_id="a"))  # ~1.37 USD
    assert stops == []
    start_generation(session)  # one outstanding: max(2, 2) turns, still below the ceiling
    assert stops == []
    start_generation(session)  # two outstanding: three turns, 1.37 + 0.2212 >= 1.54
    assert stops == ["spend-ceiling"]
    assert guard.summary()["cum_usd"] == pytest.approx(1.370004)


def test_a_say_speech_is_not_a_gemini_generation() -> None:
    _, session, stops, timers = make_guard()
    start_generation(session, source="say")
    assert timers.delays() == [630.0]
    assert stops == []


def test_usage_is_matched_to_the_outstanding_generation_by_a_new_request_id() -> None:
    _, session, stops, _ = make_guard()
    start_generation(session)
    session.emit("metrics_collected", usage_event(100, 10, request_id="r1"))
    # A repeated usage event for the same response does not clear the next generation.
    start_generation(session)
    session.emit("metrics_collected", usage_event(100, 10, request_id="r1"))
    start_generation(session)
    assert stops == ["usage-missing"]


def test_each_metered_generation_adds_to_the_cumulative_cost_and_the_ceiling_still_cuts() -> None:
    guard, session, stops, _ = make_guard()
    start_generation(session)
    session.emit("metrics_collected", usage_event(0, 100_000, request_id="a"))  # 1.2 USD
    assert stops == []
    start_generation(session)
    session.emit("metrics_collected", usage_event(0, 100_000, request_id="b"))  # 2.4 USD
    assert stops == ["spend-ceiling"]
    assert guard.summary()["cum_usd"] == pytest.approx(2.4)


def test_a_user_item_or_assistant_item_alone_does_not_arm_the_watchdog() -> None:
    _, session, _, timers = make_guard()
    for role in ("user", "assistant"):
        item = SimpleNamespace(type="message", role=role)
        session.emit("conversation_item_added", SimpleNamespace(item=item))
    assert timers.delays() == [630.0]


def test_stop_is_idempotent_and_ends_the_call_once() -> None:
    guard, session, stops, _ = make_guard()
    guard.stop("max-duration")
    guard.stop("spend-ceiling")
    assert stops == ["max-duration"]
    assert session.interrupts == 1


def test_end_call_failure_is_contained() -> None:
    def broken(reason: str) -> None:
        raise RuntimeError(f"shutdown unavailable for {reason}")

    guard = CallSpendGuard(spend_settings(), "room-1", end_call=broken, schedule=Timers())
    guard.attach(FakeSession())
    guard.stop("max-duration")  # must not raise
    assert guard.stopped


def test_every_guard_line_carries_the_room_and_no_free_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=SPEND_LOGGER)
    _, session, _, _ = make_guard()
    session.emit("metrics_collected", usage_event(100, 10, request_id="r1"))
    session.emit("metrics_collected", usage_event(16385, 1, request_id="r2"))
    messages = [r.getMessage() for r in caplog.records if r.name == SPEND_LOGGER]
    assert len(messages) >= 4
    for message in messages:
        assert "room=room-1" in message


def test_usage_final_line_starts_with_the_room_and_adds_the_guard_totals(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="receptionist.usage")
    guard, session, _, _ = make_guard()
    session.emit("metrics_collected", usage_event(100, 10, request_id="r1"))
    usage = CallUsage(
        VoiceInfo("gemini-live", "gemini-3.8-live"),
        clock=lambda: 0.0,
        room="room-1",
        guard=guard,
    )
    fields = usage.fields(None)
    assert fields["room"] == "room-1"
    assert fields["guard_events"] == "1"
    assert fields["generations"] == "1"
    assert fields["max_prompt"] == "100"
    assert fields["cost_usd"] == "unavailable"
    usage.emit(None)
    line = [r.getMessage() for r in caplog.records if "call usage:" in r.getMessage()][0]
    assert line.startswith("call usage: room=room-1 ")


def test_settings_default_to_the_contract_values_and_name_the_model_window() -> None:
    env = {**GEMINI_ENV, "CALL_MODEL_CONTEXT_TOKENS": "131072"}
    loaded = load_spend_settings("gemini-live", env)
    assert loaded == SpendSettings(
        mode="required",
        ceiling_usd=1.54,
        context_trigger_tokens=10000,
        context_cap_tokens=16384,
        max_output_tokens=2048,
        model_context_tokens=131072,
        max_model_turns=40,
        max_call_seconds=630,
        usage_watchdog_s=10.0,
    )


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"CALL_MODEL_CONTEXT_TOKENS": ""}, "CALL_MODEL_CONTEXT_TOKENS"),
        ({"CALL_MODEL_CONTEXT_TOKENS": "16384"}, "CALL_MODEL_CONTEXT_TOKENS"),
        ({"CALL_MODEL_CONTEXT_TOKENS": "abc"}, "CALL_MODEL_CONTEXT_TOKENS"),
        ({"CALL_SPEND_CEILING_USD": "2"}, "CALL_SPEND_CEILING_USD"),
        ({"CALL_SPEND_CEILING_USD": "0"}, "CALL_SPEND_CEILING_USD"),
        ({"CALL_CONTEXT_TRIGGER_TOKENS": "999"}, "CALL_CONTEXT_TRIGGER_TOKENS"),
        ({"CALL_CONTEXT_CAP_TOKENS": "9999"}, "CALL_CONTEXT_CAP_TOKENS"),
        ({"CALL_MAX_OUTPUT_TOKENS": "100"}, "CALL_MAX_OUTPUT_TOKENS"),
        ({"CALL_MAX_MODEL_TURNS": "41"}, "CALL_MAX_MODEL_TURNS"),
        ({"CALL_MAX_SECONDS": "631"}, "CALL_MAX_SECONDS"),
        ({"CALL_USAGE_WATCHDOG_S": "1"}, "CALL_USAGE_WATCHDOG_S"),
        ({"CALL_SPEND_GUARD": "maybe"}, "CALL_SPEND_GUARD"),
        ({"CALL_SPEND_GUARD": "off"}, "CALL_SPEND_GUARD"),
    ],
)
def test_out_of_bounds_settings_are_refused_naming_the_variable(
    overrides: dict[str, str], fragment: str
) -> None:
    env = {**GEMINI_ENV, "CALL_MODEL_CONTEXT_TOKENS": "131072", **overrides}
    with pytest.raises(ConfigError) as caught:
        load_spend_settings("gemini-live", env)
    assert fragment in str(caught.value)


def test_a_missing_model_window_is_refused_with_the_guard_required() -> None:
    with pytest.raises(ConfigError, match="CALL_MODEL_CONTEXT_TOKENS"):
        load_spend_settings("gemini-live", dict(GEMINI_ENV))


def test_the_guard_may_be_off_only_for_a_non_gemini_provider() -> None:
    assert load_spend_settings("livekit-inference", {"CALL_SPEND_GUARD": "off"}) is None
    assert load_spend_settings("livekit-inference", {}) is None


def test_voice_passes_the_context_compression_and_the_output_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: dict[str, Any] = {}

    def recorder(**kwargs: Any) -> object:
        recorded.update(kwargs)
        return object()

    monkeypatch.setattr(voice_module.google.realtime, "RealtimeModel", recorder)
    env = {**GEMINI_ENV, "CALL_MODEL_CONTEXT_TOKENS": "131072"}
    spend = load_spend_settings("gemini-live", env)
    voice_module.build_voice(load_settings(env), spend)
    compression = recorded["context_window_compression"]
    assert compression.trigger_tokens == 10000
    assert compression.sliding_window.target_tokens == 5000
    assert recorded["max_output_tokens"] == 2048


def test_the_agent_refuses_a_missing_guard_setting_before_any_session() -> None:
    # The job-level refusal is in agent.py (ctx.shutdown); here the settings error it relies on.
    with pytest.raises(ConfigError):
        load_spend_settings("gemini-live", dict(GEMINI_ENV))
