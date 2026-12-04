"""Builds the conversational LLM from configuration. Constructing a client makes no network call."""

from __future__ import annotations

from typing import Any

from livekit.agents import inference, llm
from livekit.plugins import openai

from receptionist.config import ConfigError, LlmSettings


def build_llm(settings: LlmSettings) -> llm.LLM[Any]:
    if settings.provider == "livekit-inference":
        # Uses LIVEKIT_URL / LIVEKIT_API_KEY / LIVEKIT_API_SECRET from the environment (D4).
        return inference.LLM(model=settings.model)
    if settings.openrouter_api_key is None:
        raise ConfigError("missing required setting OPENROUTER_API_KEY")
    if settings.openrouter_base_url:
        return openai.LLM.with_openrouter(
            model=settings.model,
            api_key=settings.openrouter_api_key.reveal(),
            base_url=settings.openrouter_base_url,
        )
    return openai.LLM.with_openrouter(
        model=settings.model, api_key=settings.openrouter_api_key.reveal()
    )
