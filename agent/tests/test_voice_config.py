"""INF-01: voice provider selection and validation. Settings only; no provider is contacted."""

from __future__ import annotations

import re

import pytest

from receptionist.config import (
    DEFAULT_GEMINI_LIVE_MODEL,
    DEFAULT_GEMINI_VOICE,
    DEFAULT_VOICE_PROVIDER,
    GEMINI_LIVE_EXTENDED_THINKING_MODEL,
    GEMINI_LIVE_FALLBACK_MODEL,
    GEMINI_LIVE_FLASH_MODEL,
    VOICE_PROVIDERS,
    ConfigError,
    VoiceInfo,
    load_llm_settings,
    load_settings,
    load_voice_settings,
    voice_info,
)
from tests.test_config import ENV_EXAMPLE, FULL_ENV

KEY_VALUE = "synthetic-google-key-value-0123"
GEMINI = {"GOOGLE_API_KEY": KEY_VALUE}
PIPELINE = {"AGENT_VOICE_PROVIDER": "livekit-inference"}


def test_default_provider_is_gemini_live_with_the_primary_model() -> None:
    voice = load_voice_settings(GEMINI)
    assert DEFAULT_VOICE_PROVIDER == "gemini-live" and VOICE_PROVIDERS[0] == "gemini-live"
    assert (voice.provider, voice.model, voice.voice_name) == (
        "gemini-live",
        "gemini-3.8-live",
        DEFAULT_GEMINI_VOICE,
    )
    assert voice.thinking_level is None  # the provider's default; reasoning is never disabled
    assert voice.google_api_key is not None and voice.google_api_key.reveal() == KEY_VALUE


def test_the_default_needs_no_other_voice_variable() -> None:
    settings = load_settings({**FULL_ENV})
    assert settings.voice.provider == "gemini-live"
    assert settings.llm.provider == "livekit-inference"  # untouched, and unused on this path


def test_missing_google_api_key_names_the_variable_and_nothing_else() -> None:
    env = {k: v for k, v in FULL_ENV.items() if k != "GOOGLE_API_KEY"}
    with pytest.raises(ConfigError) as caught:
        load_settings(env)
    assert str(caught.value) == "missing required setting GOOGLE_API_KEY"
    with pytest.raises(ConfigError, match="GOOGLE_API_KEY"):
        load_voice_settings({"GOOGLE_API_KEY": "   "})


def test_the_google_key_is_only_required_for_gemini_live() -> None:
    env = {k: v for k, v in FULL_ENV.items() if k != "GOOGLE_API_KEY"}
    settings = load_settings({**env, **PIPELINE})
    assert settings.voice.provider == "livekit-inference"
    assert settings.voice.google_api_key is None and settings.voice.model is None


def test_the_key_value_never_appears_in_repr_or_messages() -> None:
    voice = load_voice_settings(GEMINI)
    assert KEY_VALUE not in repr(voice) and KEY_VALUE not in str(voice)
    assert KEY_VALUE not in repr(load_settings({**FULL_ENV, "GOOGLE_API_KEY": KEY_VALUE}))
    bad = {**GEMINI, "AGENT_VOICE_THINKING_LEVEL": "extreme", "AGENT_VOICE_MODEL": "BAD MODEL!"}
    with pytest.raises(ConfigError) as caught:
        load_voice_settings(bad)
    assert KEY_VALUE not in str(caught.value)


@pytest.mark.parametrize(
    ("model", "role"),
    [
        (DEFAULT_GEMINI_LIVE_MODEL, "primary"),
        (GEMINI_LIVE_EXTENDED_THINKING_MODEL, "alternative: reasoning"),
        (GEMINI_LIVE_FLASH_MODEL, "alternative: receptionist"),
        (GEMINI_LIVE_FALLBACK_MODEL, "fallback"),
    ],
)
def test_the_four_owner_table_models_are_selected_by_the_model_variable_only(
    model: str, role: str
) -> None:
    voice = load_voice_settings(
        {**GEMINI, "AGENT_VOICE_MODEL": model, "AGENT_VOICE_TOOL_BEHAVIOR": "non-blocking"}
    )
    assert (voice.provider, voice.model) == ("gemini-live", model), role
    assert voice_info(voice, load_llm_settings({})) == VoiceInfo("gemini-live", model)


def test_the_owner_table_identifiers_are_the_documented_strings() -> None:
    assert DEFAULT_GEMINI_LIVE_MODEL == "gemini-3.8-live"
    assert GEMINI_LIVE_EXTENDED_THINKING_MODEL == "gemini-3.8-live-extended-thinking"
    assert GEMINI_LIVE_FLASH_MODEL == "gemini-3.1-flash-live-preview"
    assert GEMINI_LIVE_FALLBACK_MODEL == "gemini-2.5-flash-native-audio-preview-12-2025"


def test_an_unknown_model_identifier_is_passed_through_for_the_provider_to_judge() -> None:
    voice = load_voice_settings({**GEMINI, "AGENT_VOICE_MODEL": "gemini-9.9-live"})
    assert voice.model == "gemini-9.9-live"


@pytest.mark.parametrize(
    "model", ["google/gemini-3.8-live", "Gemini 3.8 Live", "x", "models/../x", "a" * 120]
)
def test_malformed_model_identifiers_are_refused_by_variable_name(model: str) -> None:
    with pytest.raises(ConfigError, match="AGENT_VOICE_MODEL"):
        load_voice_settings({**GEMINI, "AGENT_VOICE_MODEL": model})


def test_blank_values_count_as_unset_like_in_env_example() -> None:
    env = {
        **GEMINI,
        "AGENT_VOICE_PROVIDER": "",
        "AGENT_VOICE_MODEL": " ",
        "AGENT_VOICE_NAME": "",
        "AGENT_VOICE_THINKING_LEVEL": "",
        "AGENT_LLM_PROVIDER": "",
        "AGENT_LLM_MODEL": "",
    }
    voice = load_voice_settings(env)
    assert (voice.provider, voice.model, voice.thinking_level) == (
        "gemini-live",
        DEFAULT_GEMINI_LIVE_MODEL,
        None,
    )


def test_api_version_defaults_to_v1beta_and_can_be_overridden() -> None:
    assert load_voice_settings(GEMINI).api_version == "v1beta"
    assert load_voice_settings({**GEMINI, "AGENT_VOICE_API_VERSION": "v1alpha"}).api_version == (
        "v1alpha"
    )
    assert load_voice_settings({**GEMINI, "AGENT_VOICE_API_VERSION": " "}).api_version == "v1beta"


@pytest.mark.parametrize("value", ["1beta", "beta", "v1/../x", "https://x.example", "v1 beta"])
def test_api_version_must_look_like_a_version(value: str) -> None:
    with pytest.raises(ConfigError, match="AGENT_VOICE_API_VERSION"):
        load_voice_settings({**GEMINI, "AGENT_VOICE_API_VERSION": value})


def test_unknown_provider_is_refused() -> None:
    with pytest.raises(ConfigError, match="AGENT_VOICE_PROVIDER"):
        load_voice_settings({**GEMINI, "AGENT_VOICE_PROVIDER": "openai-realtime"})


# --- contradictory combinations -----------------------------------------------------------------


@pytest.mark.parametrize("name", ["AGENT_LLM_PROVIDER", "AGENT_LLM_MODEL"])
def test_pipeline_llm_settings_are_refused_with_gemini_live(name: str) -> None:
    value = "openrouter" if name == "AGENT_LLM_PROVIDER" else "synthetic/model:free"
    with pytest.raises(ConfigError, match=rf"{name} applies only to AGENT_VOICE_PROVIDER=livekit"):
        load_voice_settings({**GEMINI, name: value})
    # ... and the same variables are fine with the pipeline provider.
    assert load_voice_settings({**PIPELINE, name: value}).provider == "livekit-inference"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("AGENT_VOICE_MODEL", "gemini-3.8-live"),
        ("AGENT_VOICE_NAME", "Kore"),
        ("AGENT_VOICE_THINKING_LEVEL", "low"),
        ("AGENT_VOICE_API_VERSION", "v1beta"),
    ],
)
def test_gemini_settings_are_refused_with_the_pipeline_provider(name: str, value: str) -> None:
    with pytest.raises(ConfigError, match=rf"{name} applies only to AGENT_VOICE_PROVIDER=gemini"):
        load_voice_settings({**PIPELINE, name: value})


# --- reasoning effort ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "level", "accepted"),
    [
        (DEFAULT_GEMINI_LIVE_MODEL, "low", False),  # thinking_level not supported on 3.8 Live
        (DEFAULT_GEMINI_LIVE_MODEL, "high", False),
        (GEMINI_LIVE_EXTENDED_THINKING_MODEL, "minimal", False),
        (GEMINI_LIVE_EXTENDED_THINKING_MODEL, "low", True),
        (GEMINI_LIVE_EXTENDED_THINKING_MODEL, "medium", True),
        (GEMINI_LIVE_EXTENDED_THINKING_MODEL, "HIGH", True),
        (GEMINI_LIVE_FLASH_MODEL, "minimal", True),
        (GEMINI_LIVE_FLASH_MODEL, "high", True),
        (GEMINI_LIVE_FALLBACK_MODEL, "low", False),  # 2.5 takes thinking_budget, not exposed
        ("gemini-9.9-live", "medium", True),  # unknown model: the provider decides
    ],
)
def test_thinking_level_follows_what_each_model_documents(
    model: str, level: str, accepted: bool
) -> None:
    env = {
        **GEMINI,
        "AGENT_VOICE_MODEL": model,
        "AGENT_VOICE_THINKING_LEVEL": level,
        "AGENT_VOICE_TOOL_BEHAVIOR": "non-blocking",  # extended thinking refuses blocking
    }
    if accepted:
        assert load_voice_settings(env).thinking_level == level.lower()
    else:
        with pytest.raises(ConfigError, match="AGENT_VOICE_THINKING_LEVEL"):
            load_voice_settings(env)


# --- tool behaviour -----------------------------------------------------------------------------


def test_tool_behavior_defaults_to_blocking_and_can_be_made_non_blocking() -> None:
    assert load_voice_settings(GEMINI).tool_behavior == "blocking"
    assert load_voice_settings({**GEMINI, "AGENT_VOICE_TOOL_BEHAVIOR": " "}).tool_behavior == (
        "blocking"
    )
    env = {**GEMINI, "AGENT_VOICE_TOOL_BEHAVIOR": "Non-Blocking"}
    assert load_voice_settings(env).tool_behavior == "non-blocking"


@pytest.mark.parametrize("value", ["async", "BLOCKING_", "none", "0"])
def test_tool_behavior_vocabulary_is_closed(value: str) -> None:
    with pytest.raises(ConfigError, match="AGENT_VOICE_TOOL_BEHAVIOR"):
        load_voice_settings({**GEMINI, "AGENT_VOICE_TOOL_BEHAVIOR": value})


def test_extended_thinking_refuses_blocking_tools_unless_non_blocking_is_chosen() -> None:
    env = {**GEMINI, "AGENT_VOICE_MODEL": GEMINI_LIVE_EXTENDED_THINKING_MODEL}
    with pytest.raises(ConfigError, match="non-blocking"):
        load_voice_settings(env)
    assert (
        load_voice_settings({**env, "AGENT_VOICE_TOOL_BEHAVIOR": "non-blocking"}).tool_behavior
        == "non-blocking"
    )


def test_tool_behavior_is_refused_with_the_pipeline_provider() -> None:
    with pytest.raises(ConfigError, match="AGENT_VOICE_TOOL_BEHAVIOR"):
        load_voice_settings({**PIPELINE, "AGENT_VOICE_TOOL_BEHAVIOR": "blocking"})


def test_thinking_level_vocabulary_is_closed() -> None:
    for level in ("off", "none", "0", "disabled"):
        with pytest.raises(ConfigError, match="AGENT_VOICE_THINKING_LEVEL must be one of"):
            load_voice_settings(
                {
                    **GEMINI,
                    "AGENT_VOICE_MODEL": GEMINI_LIVE_FLASH_MODEL,
                    "AGENT_VOICE_THINKING_LEVEL": level,
                }
            )


# --- the example file and the recorded provider/model ---------------------------------------------


def test_env_example_lists_the_new_names_without_values() -> None:
    names = set(re.findall(r"^([A-Z][A-Z0-9_]*)=$", ENV_EXAMPLE.read_text(), flags=re.M))
    assert {
        "AGENT_VOICE_PROVIDER",
        "AGENT_VOICE_MODEL",
        "AGENT_VOICE_NAME",
        "AGENT_VOICE_THINKING_LEVEL",
        "AGENT_VOICE_API_VERSION",
        "GOOGLE_API_KEY",
    } <= names


def test_voice_info_records_provider_and_model_or_llm_for_the_pipeline() -> None:
    llm = load_llm_settings({})
    assert voice_info(load_voice_settings(GEMINI), llm) == VoiceInfo(
        "gemini-live", "gemini-3.8-live"
    )
    pipeline = voice_info(load_voice_settings(PIPELINE), llm)
    assert pipeline.provider == "livekit-inference" and pipeline.model.startswith("pipeline:")
    assert VoiceInfo("gemini-live", "has space\nnewline").model == "unrecorded"
