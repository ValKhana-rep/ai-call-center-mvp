"""S2-7 Sol r12 (spec section 2.6): the worker's per-call spend guard, its settings bounds and the
provider arguments it depends on. Hermetic: a fake session emits fake usage events and a fake
scheduler records the timers; nothing connects and no Python-side network call is made."""

from __future__ import annotations

import logging
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from livekit.plugins import google

from receptionist import voice as voice_module
from receptionist.config import (
    ConfigError,
    SpendSettings,
    VoiceInfo,
    load_settings,
    load_spend_settings,
)
from receptionist.spend import CallSpendGuard, event_usd, turn_usd
from receptionist.usage import CallUsage, CallUsageLedger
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


class FakeRealtime:
    """The realtime model session: the plugin emits ``generation_created`` on it."""

    def __init__(self) -> None:
        self.handlers: dict[str, list[Callable[[Any], None]]] = {}

    def on(self, name: str, callback: Callable[[Any], None]) -> None:
        self.handlers.setdefault(name, []).append(callback)

    def emit(self, name: str, payload: Any) -> None:
        for callback in self.handlers.get(name, []):
            callback(payload)


class FakeSession:
    """Records handlers, and counts interrupts; emits events on demand."""

    def __init__(self) -> None:
        self.handlers: dict[str, list[Callable[[Any], None]]] = {}
        self.interrupts = 0
        self.rt = FakeRealtime()
        self.current_agent = SimpleNamespace(realtime_llm_session=self.rt)

    def on(self, name: str, callback: Callable[[Any], None]) -> None:
        self.handlers.setdefault(name, []).append(callback)

    def emit(self, name: str, payload: Any) -> None:
        for callback in self.handlers.get(name, []):
            callback(payload)

    def interrupt(self, *, force: bool = False) -> None:
        del force  # the guard forces the interrupt (S1-4c F1, review P3)
        self.interrupts += 1


class TimerHandle:
    def __init__(self) -> None:
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True


class Timers:
    """A fake scheduler: records (delay, callback) and runs callbacks when the test says so."""

    def __init__(self) -> None:
        self.calls: list[tuple[float, Callable[[], None]]] = []
        self.handles: list[TimerHandle] = []

    def __call__(self, delay: float, fn: Callable[[], None]) -> Any:
        self.calls.append((delay, fn))
        handle = TimerHandle()
        self.handles.append(handle)
        return handle

    def delays(self) -> list[float]:
        return [delay for delay, _ in self.calls]

    def run_last(self) -> None:
        self.calls.pop()[1]()


def make_unbound_guard() -> tuple[CallSpendGuard, FakeSession, list[str], Timers]:
    stops: list[str] = []
    timers = Timers()
    guard = CallSpendGuard(
        spend_settings(),
        "room-1",
        end_call=stops.append,
        clock=lambda: 0.0,
        schedule=timers,
    )
    session = FakeSession()
    session.current_agent = SimpleNamespace(realtime_llm_session=None)
    guard.attach(session)
    guard.call_connected()
    return guard, session, stops, timers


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
    guard.call_connected()
    guard.bind_current()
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
    """A Gemini generation start: the realtime model emits generation_created.

    A speech handle (``speech_created``) is announced by the activity for it as well; it never
    arms on its own (see the speech-handle tests).
    """
    session.rt.emit("generation_created", SimpleNamespace(user_initiated=False))
    session.emit("speech_created", SimpleNamespace(source=source, user_initiated=False))


def test_a_tool_only_generation_with_no_usage_ends_the_call_after_the_watchdog() -> None:
    # No assistant message is ever committed: the start of the generation arms the watchdog.
    _, session, stops, timers = make_guard()
    start_generation(session)
    assert timers.delays() == [630.0, 70.0]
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
    assert timers.delays() == [630.0, 70.0]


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
    assert timers.delays() == [630.0, 70.0, 70.0]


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
    session.emit("speech_created", SimpleNamespace(source="say", user_initiated=False))
    assert timers.delays() == [630.0]
    assert stops == []


def test_a_speech_handle_that_never_reaches_the_model_does_not_arm() -> None:
    # generate_reply interrupted before authorization (agent_activity.py:4366-4368): the handle
    # is announced, the model is never called, generation_created never fires.
    _, session, stops, timers = make_guard()
    session.emit("speech_created", SimpleNamespace(source="generate_reply", user_initiated=True))
    assert timers.delays() == [630.0]
    timers.run_last()
    assert stops == ["max-duration"]


def test_a_generation_created_arms_one_watchdog_per_generation() -> None:
    _, session, stops, timers = make_guard()
    session.rt.emit("generation_created", SimpleNamespace(user_initiated=True))
    assert timers.delays() == [630.0, 70.0]
    timers.run_last()
    assert stops == ["usage-missing"]


def test_a_long_turn_with_usage_before_the_watchdog_does_not_stop() -> None:
    _, session, stops, timers = make_guard()
    start_generation(session)
    session.emit("metrics_collected", usage_event(100, 10, request_id="r1"))
    timers.run_last()
    assert stops == []


def test_a_realtime_session_created_after_attach_is_bound_on_first_speech() -> None:
    guard, session, stops, timers = make_guard()
    late = FakeRealtime()
    session.current_agent = SimpleNamespace(realtime_llm_session=late)
    session.emit("speech_created", SimpleNamespace(source="generate_reply", user_initiated=False))
    assert timers.delays() == [630.0, 70.0]  # its first generation is armed once
    session.emit("speech_created", SimpleNamespace(source="generate_reply", user_initiated=False))
    assert timers.delays() == [630.0, 70.0]
    late.emit("generation_created", SimpleNamespace(user_initiated=False))
    assert timers.delays() == [630.0, 70.0, 70.0]
    assert guard.bind_current() is False
    assert stops == []


def test_a_late_usage_that_repeats_the_newer_response_id_still_clears_both() -> None:
    # The plugin stamps every usage with the current generation's id: G1's late usage carries
    # G2's id, then G2's own usage repeats it.
    guard, session, stops, timers = make_guard()
    start_generation(session)
    start_generation(session)
    session.emit("metrics_collected", usage_event(100, 10, request_id="G2"))
    session.emit("metrics_collected", usage_event(100, 10, request_id="G2"))
    timers.calls[1][1]()
    timers.calls[2][1]()
    assert stops == []
    assert guard.summary()["unmetered_generations"] == 0


def test_a_duplicate_usage_for_an_already_cleared_generation_does_not_clear_the_next() -> None:
    _, session, stops, timers = make_guard()
    start_generation(session)
    session.emit("metrics_collected", usage_event(100, 10, request_id="r1"))
    start_generation(session)
    session.emit("metrics_collected", usage_event(100, 10, request_id="r1"))  # duplicate
    timers.run_last()
    assert stops == ["usage-missing"]


def test_usage_with_no_open_generation_is_counted_as_unarmed() -> None:
    guard, session, stops, _ = make_guard()
    session.emit("metrics_collected", usage_event(100, 10, request_id="x"))
    assert stops == []
    assert guard.summary()["unarmed_usage"] == 1


def test_close_cancels_the_timers_and_no_stop_follows_the_final_line() -> None:
    guard, session, stops, timers = make_guard()
    start_generation(session)
    guard.close()
    assert all(handle.cancelled for handle in timers.handles)
    for _, fn in timers.calls:  # a timer that fires anyway is inert
        fn()
    session.emit("metrics_collected", usage_event(16385, 1, request_id="late"))
    start_generation(session)
    assert stops == []
    assert guard.closed


def test_close_charges_each_outstanding_generation_at_the_full_window_worst_case() -> None:
    guard, session, stops, _ = make_guard()
    session.emit("metrics_collected", usage_event(100, 10, request_id="a"))
    before = guard.summary()["cum_usd"]
    start_generation(session)
    start_generation(session)
    guard.close()
    worst = turn_usd(131072, 2048)
    summary = guard.summary()
    assert summary["unmetered_generations"] == 2
    assert summary["cum_usd"] == pytest.approx(before + 2 * worst, abs=1e-5)
    guard.close()  # idempotent: not charged twice
    assert guard.summary()["cum_usd"] == summary["cum_usd"]
    assert stops == []


def test_close_with_nothing_outstanding_charges_nothing() -> None:
    guard, session, _, _ = make_guard()
    start_generation(session)
    session.emit("metrics_collected", usage_event(100, 10, request_id="a"))
    before = guard.summary()["cum_usd"]
    guard.close()
    assert guard.summary()["cum_usd"] == before
    assert guard.summary()["unmetered_generations"] == 0


def test_the_final_usage_line_carries_the_unmetered_generations() -> None:
    guard, session, _, _ = make_guard()
    start_generation(session)
    guard.close()
    usage = CallUsage(
        VoiceInfo("gemini-live", "gemini-3.8-live"), clock=lambda: 0.0, room="room-1", guard=guard
    )
    fields = usage.fields(None)
    assert fields["unmetered_generations"] == "1"
    assert fields["unarmed_usage"] == "0"
    assert float(fields["guard_cum_usd"]) >= turn_usd(131072, 2048)


def test_usage_is_matched_to_the_outstanding_generation_by_a_new_request_id() -> None:
    guard, session, stops, _ = make_guard()
    start_generation(session)
    session.emit("metrics_collected", usage_event(100, 10, request_id="r1"))
    # A repeated usage event for the same response does not clear the next generation.
    start_generation(session)
    session.emit("metrics_collected", usage_event(100, 10, request_id="r1"))
    assert guard.summary()["unmetered_generations"] == 1
    start_generation(session)
    assert stops == []
    start_generation(session)  # a third outstanding generation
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
    line = next(r.getMessage() for r in caplog.records if "call usage:" in r.getMessage())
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

    monkeypatch.setattr(google.realtime, "RealtimeModel", recorder)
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


def test_the_greeting_in_production_order_is_armed_once_and_metered() -> None:
    # Production order (agent_activity.py:1897-1900): on_enter's generate_reply emits
    # speech_created(user_initiated=True) before the model is asked and before bind_current().
    guard, session, stops, timers = make_unbound_guard()
    late = FakeRealtime()
    session.current_agent = SimpleNamespace(realtime_llm_session=late)
    session.emit("speech_created", SimpleNamespace(source="generate_reply", user_initiated=True))
    assert timers.delays() == [630.0]  # bound, not armed
    assert guard.bound
    late.emit("generation_created", SimpleNamespace(user_initiated=True))
    assert timers.delays() == [630.0, 70.0]  # armed exactly once
    session.emit("metrics_collected", usage_event(100, 10, request_id="greeting"))
    for delay, fn in timers.calls:
        if delay == 630.0:  # the max-duration timer would end any call
            continue
        fn()
    assert stops == []
    guard.close()
    assert guard.summary()["unmetered_generations"] == 0


def test_a_tool_round_trip_opens_two_generations_each_matched_by_its_own_usage() -> None:
    # The plugin marks the generation done after a tool call and opens a new one for the reply
    # (realtime_api.py:1918-1934); each stamps its usage with its own response id.
    guard, session, stops, timers = make_guard()
    start_generation(session)  # the tool-call generation
    start_generation(session)  # the post-tool reply
    session.emit("metrics_collected", usage_event(100, 10, request_id="tool"))
    session.emit("metrics_collected", usage_event(100, 10, request_id="reply"))
    for delay, fn in timers.calls:
        if delay == 630.0:  # the max-duration timer would end any call
            continue
        fn()
    assert stops == []
    assert guard.summary()["unmetered_generations"] == 0


def test_a_tool_generation_without_usage_is_cleared_by_the_reply_id_repeat() -> None:
    # Gemini repeats usage_metadata on later messages of the turn, all stamped with the current
    # generation's id: the first reply usage retires the tool generation, the repeat the reply.
    guard, session, stops, timers = make_guard()
    start_generation(session)
    start_generation(session)
    session.emit("metrics_collected", usage_event(100, 10, request_id="reply"))
    session.emit("metrics_collected", usage_event(100, 10, request_id="reply"))
    for delay, fn in timers.calls:
        if delay == 630.0:  # the max-duration timer would end any call
            continue
        fn()
    assert stops == []
    assert guard.summary()["unmetered_generations"] == 0


def test_stop_is_a_no_op_after_close() -> None:
    guard, _, stops, _ = make_guard()
    guard.close()
    guard.stop("max-duration")
    assert stops == []


class VirtualLoop:
    """A scheduler with a clock: ``advance`` runs the due timers in order, like the event loop."""

    def __init__(self) -> None:
        self.now = 0.0
        self.pending: list[tuple[float, int, Callable[[], None], TimerHandle]] = []
        self._n = 0

    def clock(self) -> float:
        return self.now

    def __call__(self, delay: float, fn: Callable[[], None]) -> TimerHandle:
        self._n += 1
        handle = TimerHandle()
        self.pending.append((self.now + delay, self._n, fn, handle))
        return handle

    def advance(self, seconds: float, *, skip_max_duration: bool = True) -> None:
        end = self.now + seconds
        while True:
            due = sorted(
                (p for p in self.pending if p[0] <= end and not p[3].cancelled),
                key=lambda p: (p[0], p[1]),
            )
            if skip_max_duration:
                due = [p for p in due if p[0] != 630.0]  # the 630 s max-duration timer
            if not due:
                break
            item = due[0]
            self.pending.remove(item)
            self.now = item[0]
            item[2]()
        self.now = end


def make_timed_guard() -> tuple[CallSpendGuard, FakeSession, list[str], VirtualLoop]:
    stops: list[str] = []
    loop = VirtualLoop()
    guard = CallSpendGuard(
        spend_settings(), "room-1", end_call=stops.append, clock=loop.clock, schedule=loop
    )
    session = FakeSession()
    guard.attach(session)
    guard.call_connected()
    guard.bind_current()
    return guard, session, stops, loop


def agent_state(old: str, new: str) -> SimpleNamespace:
    return SimpleNamespace(old_state=old, new_state=new)


def test_a_long_reply_with_usage_at_turn_complete_does_not_stop_in_production_order() -> None:
    guard, session, stops, loop = make_timed_guard()
    session.rt.emit("generation_created", SimpleNamespace(user_initiated=False))  # guest speaking
    session.emit("agent_state_changed", agent_state("listening", "thinking"))
    session.emit("agent_state_changed", agent_state("thinking", "speaking"))
    loop.advance(15.0)  # 15 s from arming to the end of the reply: past the 10 s watchdog
    assert stops == []
    session.emit("agent_state_changed", agent_state("speaking", "listening"))
    loop.advance(9.0)
    session.emit("metrics_collected", usage_event(100, 10, request_id="r1"))
    loop.advance(30.0)
    assert stops == []
    assert guard.summary()["unmetered_generations"] == 0


def test_usage_that_never_arrives_after_the_reply_stops_after_the_watchdog() -> None:
    _, session, stops, loop = make_timed_guard()
    session.rt.emit("generation_created", SimpleNamespace(user_initiated=False))
    session.emit("agent_state_changed", agent_state("listening", "speaking"))
    loop.advance(15.0)
    session.emit("agent_state_changed", agent_state("speaking", "listening"))
    loop.advance(9.9)
    assert stops == []
    loop.advance(0.2)
    assert stops == ["usage-missing"]


def test_a_generation_that_never_speaks_hits_the_backstop() -> None:
    _, session, stops, loop = make_timed_guard()
    session.rt.emit("generation_created", SimpleNamespace(user_initiated=False))
    loop.advance(69.9)
    assert stops == []
    loop.advance(0.2)  # usage_watchdog_s 10 + the 60 s reply allowance
    assert stops == ["usage-missing"]


def test_a_state_change_that_is_not_a_finished_reply_does_not_restart_deadlines() -> None:
    _, session, stops, loop = make_timed_guard()
    session.rt.emit("generation_created", SimpleNamespace(user_initiated=False))
    session.emit("agent_state_changed", agent_state("initializing", "listening"))
    session.emit("agent_state_changed", agent_state("listening", "thinking"))
    loop.advance(69.9)
    session.emit("agent_state_changed", agent_state("listening", "listening"))
    loop.advance(0.2)
    assert stops == ["usage-missing"]  # still the backstop deadline from arming


def test_the_third_generation_still_stops_at_arm_time_with_the_deadlines_in_play() -> None:
    _, session, stops, loop = make_timed_guard()
    session.rt.emit("generation_created", SimpleNamespace(user_initiated=False))
    session.rt.emit("generation_created", SimpleNamespace(user_initiated=False))
    loop.advance(5.0)
    session.rt.emit("generation_created", SimpleNamespace(user_initiated=False))
    assert stops == ["usage-missing"]


def test_the_max_duration_timer_still_ends_the_call() -> None:
    _, session, stops, loop = make_timed_guard()
    session.rt.emit("generation_created", SimpleNamespace(user_initiated=False))
    session.emit("metrics_collected", usage_event(100, 10, request_id="r1"))
    loop.advance(631.0, skip_max_duration=False)
    assert stops == ["max-duration"]


def test_each_generation_logs_its_arm_and_its_retire_age_numerically(
    caplog: pytest.LogCaptureFixture,
) -> None:
    _, session, _, loop = make_timed_guard()
    with caplog.at_level(logging.INFO, logger=SPEND_LOGGER):
        loop.advance(3.0)
        session.rt.emit("generation_created", SimpleNamespace(user_initiated=False))
        loop.advance(12.5)
        session.emit("metrics_collected", usage_event(100, 10, request_id="r1"))
    messages = [r.getMessage() for r in caplog.records]
    assert "call generation: room=room-1 serial=1 t=3.0" in messages
    turn = next(m for m in messages if m.startswith("call usage turn:"))
    assert " serial=1 age_s=12.5 " in turn


def test_a_guest_who_talks_over_the_playback_tail_keeps_the_next_generation_backstop() -> None:
    # Opus r4: the next generation opens while the reply is still playing (input transcription),
    # so the finished reply must not cut that generation's deadline to the 10 s watchdog.
    guard, session, stops, loop = make_timed_guard()
    session.rt.emit("generation_created", SimpleNamespace(user_initiated=False))  # G1
    session.emit("agent_state_changed", agent_state("listening", "speaking"))
    loop.advance(12.0)
    session.emit("metrics_collected", usage_event(100, 10, request_id="r1"))  # G1 turn_complete
    session.rt.emit("generation_created", SimpleNamespace(user_initiated=False))  # G2, tail
    session.emit("agent_state_changed", agent_state("speaking", "listening"))
    loop.advance(15.0)  # G2's guest speech and Gemini latency: past a 10 s deadline
    assert stops == []
    session.emit("agent_state_changed", agent_state("listening", "speaking"))
    loop.advance(10.0)
    session.emit("agent_state_changed", agent_state("speaking", "listening"))
    loop.advance(5.0)
    session.emit("metrics_collected", usage_event(100, 10, request_id="r2"))
    loop.advance(30.0)
    assert stops == []
    assert guard.summary()["unmetered_generations"] == 0


def test_one_guard_meters_every_model_session_of_the_call(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # S1-4b: a recovery starts a new AgentSession; the call's one guard is attached to it too.
    caplog.set_level(logging.INFO, logger=SPEND_LOGGER)
    guard, first, stops, timers = make_guard()
    first.emit("metrics_collected", usage_event(100, 10, request_id="r1"))
    second = FakeSession()
    guard.attach(second)
    assert timers.delays() == [630.0]  # no second max-duration timer
    assert guard.bind_current() is True  # the new session's realtime model is bound
    start_generation(second)
    second.emit("metrics_collected", usage_event(200, 20, request_id="r2"))
    summary = guard.summary()
    assert summary["events"] == 2
    assert summary["generations"] == 2
    assert summary["unmetered_generations"] == 0
    # The budget line is per call: once, at the first attach.
    budget = [r.getMessage() for r in caplog.records if "call budget:" in r.getMessage()]
    assert len(budget) == 1
    # A stop interrupts the session the call is on now.
    guard.stop("spend-ceiling")
    assert stops == ["spend-ceiling"]
    assert (first.interrupts, second.interrupts) == (0, 1)


def test_a_generation_open_when_its_session_closes_is_charged_and_does_not_end_the_call() -> None:
    # S1-4b: the AI session closes when staff are admitted, mid-reply; the call goes on.
    guard, session, stops, loop = make_timed_guard()
    before = guard.summary()["cum_usd"]
    session.rt.emit("generation_created", SimpleNamespace(user_initiated=False))
    session.emit("agent_state_changed", agent_state("listening", "speaking"))
    guard.session_closed(session)
    loop.advance(200.0)  # past the 10 s watchdog and the 70 s backstop
    assert stops == []
    summary = guard.summary()
    assert summary["unmetered_generations"] == 1
    assert float(summary["cum_usd"]) > float(before)
    guard.close()  # nothing left to charge twice
    assert guard.summary()["unmetered_generations"] == 1
    assert guard.summary()["cum_usd"] == summary["cum_usd"]


def test_closing_a_session_that_is_not_the_current_one_changes_nothing() -> None:
    guard, first, stops, loop = make_timed_guard()
    second = FakeSession()
    guard.attach(second)
    guard.bind_current()
    second.rt.emit("generation_created", SimpleNamespace(user_initiated=False))
    guard.session_closed(first)  # a discarded earlier session
    assert guard.summary()["unmetered_generations"] == 1  # still open, still on its deadline
    loop.advance(70.1)
    assert stops == ["usage-missing"]


def test_a_discarded_late_session_closing_leaves_the_live_sessions_generation_alone() -> None:
    # P-55: factory.start attaches a late recovery before the supervisor discards it.
    guard, live, stops, loop = make_timed_guard()
    live.rt.emit("generation_created", SimpleNamespace(user_initiated=False))
    late = FakeSession()
    guard.attach(late)  # the newest attach is the session the guard binds and interrupts
    guard.bind_current()
    guard.session_closed(late)  # discarded: it started nothing
    assert guard.summary()["unmetered_generations"] == 1
    guard.session_closed(live)  # staff admitted: the live AI session closes mid-reply
    loop.advance(200.0)
    assert stops == []
    assert guard.summary()["unmetered_generations"] == 1


def test_max_duration_still_runs_after_a_session_closes() -> None:
    guard, session, stops, loop = make_timed_guard()
    guard.session_closed(session)  # nothing open: a no-op
    loop.advance(630.1, skip_max_duration=False)
    assert stops == ["max-duration"]


def test_the_ledger_closes_the_guard_and_writes_one_call_usage_line_over_all_sessions(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="receptionist.usage")
    guard, session, _, _ = make_guard()
    start_generation(session)  # never metered: charged at close, before the final line
    usage = CallUsage(
        VoiceInfo("gemini-live", "gemini-3.8-live"),
        clock=lambda: 0.0,
        room="room-1",
        guard=guard,
    )
    ledger = CallUsageLedger(usage)
    ledger.emit()
    ledger.emit()
    assert guard.closed
    finals = [r.getMessage() for r in caplog.records if r.getMessage().startswith("call usage:")]
    assert len(finals) == 1
    assert finals[0].startswith("call usage: room=room-1 ")
    assert "unmetered_generations=1" in finals[0]
    assert "unarmed_usage=0" in finals[0]


def make_live_then_late_closed() -> tuple[
    CallSpendGuard, FakeSession, FakeSession, list[str], VirtualLoop
]:
    guard, live, stops, loop = make_timed_guard()
    live.rt.emit("generation_created", SimpleNamespace(user_initiated=False))
    late = FakeSession()
    guard.attach(late)  # the slow recovery attaches after the live session went live
    guard.bind_current()  # and binds its own realtime model
    guard.session_closed(late)  # the supervisor discards it
    return guard, live, late, stops, loop


def test_generations_after_a_discarded_late_session_belong_to_the_live_session() -> None:
    guard, live, _late, stops, loop = make_live_then_late_closed()
    live.rt.emit("generation_created", SimpleNamespace(user_initiated=False))  # a new live turn
    guard.session_closed(live)  # staff admitted: both live generations are retired
    assert guard.summary()["unmetered_generations"] == 2
    loop.advance(200.0)  # past the 70 s backstop
    assert stops == []


def test_a_stop_after_a_discarded_late_session_interrupts_only_the_live_session() -> None:
    guard, live, late, stops, _loop = make_live_then_late_closed()
    guard.stop("spend-ceiling")
    assert stops == ["spend-ceiling"]
    assert (live.interrupts, late.interrupts) == (1, 0)


def test_a_realtime_model_bound_after_the_late_close_is_owned_by_the_live_session() -> None:
    guard, live, late, stops, loop = make_live_then_late_closed()
    rebuilt = FakeRealtime()  # the live agent swaps its realtime model (handoff)
    live.current_agent = SimpleNamespace(realtime_llm_session=rebuilt)
    live.emit("speech_created", SimpleNamespace(source="generate_reply", user_initiated=True))
    rebuilt.emit("generation_created", SimpleNamespace(user_initiated=False))
    guard.session_closed(live)
    assert guard.summary()["unmetered_generations"] == 2
    loop.advance(200.0)
    assert stops == []
    assert late.interrupts == 0


class Side:
    """One audio side of a session (input or output): records each switch, can fail it (P-330)."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.switches: list[bool] = []

    def set_audio_enabled(self, enabled: bool) -> None:
        self.switches.append(enabled)
        if self.fail:
            raise RuntimeError("MARKER-switch")


def _guard_with_staff() -> tuple[CallSpendGuard, FakeSession, list[str]]:
    stops: list[str] = []
    guard = CallSpendGuard(
        spend_settings(),
        "room-1",
        end_call=stops.append,
        clock=lambda: 0.0,
        schedule=Timers(),
        staff_call=lambda: True,
    )
    session = FakeSession()
    guard.attach(session)
    guard.call_connected()
    guard.bind_current()
    return guard, session, stops


def test_a_generation_opened_after_a_held_back_stop_is_interrupted_again() -> None:
    # P-330 (a): the stop is held back while staff have the call; a generation the model opens
    # afterwards is counted, and the session is interrupted again like at the hold-back.
    guard, session, stops = _guard_with_staff()
    guard.stop("spend-ceiling")
    assert session.interrupts == 1 and stops == []
    start_generation(session)
    assert session.interrupts == 2
    assert stops == []


def test_a_failed_input_switch_does_not_leave_the_output_on() -> None:
    # P-330 (b): the input and output switches are separate; one failing does not skip the other.
    guard, session, stops = _guard_with_staff()
    session.input = Side(fail=True)  # type: ignore[attr-defined]
    session.output = Side()  # type: ignore[attr-defined]
    guard.stop("spend-ceiling")
    assert session.output.switches == [False]  # type: ignore[attr-defined]
    assert stops == []


def test_the_max_duration_counts_from_the_connected_call() -> None:
    """Item 19: waiting for the guest costs none of the 630 s. Armed once, never after close."""
    stops: list[str] = []
    timers = Timers()
    guard = CallSpendGuard(spend_settings(), "room-1", end_call=stops.append, schedule=timers)
    guard.attach(FakeSession())
    assert timers.delays() == []  # before the connect, the connect timeout rules
    guard.call_connected()
    guard.call_connected()
    assert timers.delays() == [630.0]
    timers.calls[0][1]()
    assert stops == ["max-duration"]
    closed = CallSpendGuard(spend_settings(), "room-2", end_call=stops.append, schedule=timers)
    closed.close()
    closed.call_connected()
    assert timers.delays() == [630.0]
