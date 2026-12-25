"""R1 (c), (e): variable names only in .env.example; configuration-only LLM provider."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from livekit.plugins import openai

from receptionist.config import (
    DEFAULT_LIVEKIT_INFERENCE_MODEL,
    ConfigError,
    load_llm_settings,
    load_settings,
)
from receptionist.llm_provider import build_llm

ENV_EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"
REQUIRED_NAMES = {
    "LIVEKIT_URL",
    "LIVEKIT_API_KEY",
    "LIVEKIT_API_SECRET",
    "FRAPPE_BASE_URL",
    "FRAPPE_RECEPTIONIST_API_KEY",
    "FRAPPE_RECEPTIONIST_API_SECRET",
    "FRAPPE_TRUSTED_RUNTIME_API_KEY",
    "FRAPPE_TRUSTED_RUNTIME_API_SECRET",
    "AGENT_LLM_PROVIDER",
    "AGENT_LLM_MODEL",
    "OPENROUTER_API_KEY",
}
FULL_ENV = {
    "FRAPPE_BASE_URL": "https://frappe.invalid/",
    "FRAPPE_RECEPTIONIST_API_KEY": "rk",
    "FRAPPE_RECEPTIONIST_API_SECRET": "rs",
    "FRAPPE_TRUSTED_RUNTIME_API_KEY": "tk",
    "FRAPPE_TRUSTED_RUNTIME_API_SECRET": "ts",
    "GOOGLE_API_KEY": "synthetic-not-a-key",  # the default voice provider (gemini-live)
}


def test_env_example_lists_names_only() -> None:
    names: set[str] = set()
    for line in ENV_EXAMPLE.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r"([A-Z][A-Z0-9_]*)=", line)
        assert match, f"value or malformed line in .env.example: {line.split('=')[0]}"
        names.add(match.group(1))
    assert names >= REQUIRED_NAMES


def test_two_separate_frappe_principals() -> None:
    settings = load_settings(FULL_ENV)
    assert settings.frappe_base_url == "https://frappe.invalid"
    assert settings.receptionist.principal == "ai-receptionist"
    assert settings.trusted_runtime.principal == "ai-trusted-runtime"
    assert settings.receptionist.authorization() == "token rk:rs"
    assert settings.trusted_runtime.authorization() == "token tk:ts"
    assert settings.frappe_timeout_seconds == 5.0


@pytest.mark.parametrize("missing", sorted(FULL_ENV))
def test_missing_settings_name_the_variable_not_a_value(missing: str) -> None:
    env = {k: v for k, v in FULL_ENV.items() if k != missing}
    with pytest.raises(ConfigError, match=missing):
        load_settings(env)


def test_default_provider_is_livekit_inference_without_any_key() -> None:
    settings = load_llm_settings({})
    assert (settings.provider, settings.model) == (
        "livekit-inference",
        DEFAULT_LIVEKIT_INFERENCE_MODEL,
    )
    assert settings.openrouter_api_key is None


def test_openrouter_requires_model_and_key() -> None:
    with pytest.raises(ConfigError, match="AGENT_LLM_MODEL"):
        load_llm_settings({"AGENT_LLM_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "k"})
    with pytest.raises(ConfigError, match="OPENROUTER_API_KEY"):
        load_llm_settings({"AGENT_LLM_PROVIDER": "openrouter", "AGENT_LLM_MODEL": "m:free"})
    with pytest.raises(ConfigError, match="AGENT_LLM_PROVIDER"):
        load_llm_settings({"AGENT_LLM_PROVIDER": "paid-provider"})


def test_openrouter_is_selectable_by_env_without_network() -> None:
    settings = load_llm_settings(
        {
            "AGENT_LLM_PROVIDER": "openrouter",
            "AGENT_LLM_MODEL": "synthetic/model:free",
            "OPENROUTER_API_KEY": "not-a-real-key",
        }
    )
    model = build_llm(settings)  # construction only; the no-network guard is active
    assert isinstance(model, openai.LLM)
    assert model.model == "synthetic/model:free"


def test_identical_keys_for_the_two_principals_are_refused_without_naming_a_value() -> None:
    env = {**FULL_ENV, "FRAPPE_TRUSTED_RUNTIME_API_KEY": FULL_ENV["FRAPPE_RECEPTIONIST_API_KEY"]}
    with pytest.raises(ConfigError, match="must be different") as raised:
        load_settings(env)
    assert FULL_ENV["FRAPPE_RECEPTIONIST_API_KEY"] not in str(raised.value)


def test_a_copied_env_example_starts_with_the_default_provider() -> None:
    # `.env.example` ships `AGENT_LLM_PROVIDER=` and `AGENT_LLM_MODEL=` empty.
    settings = load_llm_settings({"AGENT_LLM_PROVIDER": "", "AGENT_LLM_MODEL": ""})
    assert (settings.provider, settings.model) == (
        "livekit-inference",
        DEFAULT_LIVEKIT_INFERENCE_MODEL,
    )
    copied: dict[str, str] = {}
    for line in ENV_EXAMPLE.read_text().splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            name, _, value = line.partition("=")
            copied[name] = value
    copied.update(FULL_ENV)
    assert load_settings(copied).llm.provider == "livekit-inference"


def test_env_example_names_the_guest_origin_setting_the_code_reads() -> None:
    text = ENV_EXAMPLE.read_text()
    names = {m.group(1) for m in re.finditer(r"^([A-Z][A-Z0-9_]*)=", text, re.MULTILINE)}
    assert "ACC_CALL_ALLOWED_ORIGINS" in names
    assert "GUEST_TOKEN_ORIGIN" not in text, "the code does not read GUEST_TOKEN_ORIGIN"


def test_env_example_explains_the_gateway_address_for_trusted_proxies() -> None:
    lines = ENV_EXAMPLE.read_text().splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith("# GUEST_TRUSTED_PROXIES:")]
    assert len(starts) == 1
    block = " ".join(lines[starts[0] : starts[0] + 3])
    assert "gateway" in block and "/32" in block
