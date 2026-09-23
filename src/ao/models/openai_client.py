"""OpenAI and OpenRouter clients: interface stubs in M0.

They exist so provider choice is a config field from the start. They are
not exercised live until a condition uses them (M1+), and the context
builder has no OpenAI request renderer yet, so using them fails loudly.
"""

from __future__ import annotations

from typing import Any

from ao.models.base import ModelResult


class OpenAICompatibleClient:
    def __init__(self, provider: str, api_key: str | None = None, base_url: str | None = None):
        if provider not in ("openai", "openrouter"):
            raise ValueError(provider)
        self.provider, self.api_key, self.base_url = provider, api_key, base_url

    async def call(self, request: dict[str, Any]) -> ModelResult:
        raise NotImplementedError(f"{self.provider} client is a stub in milestone 0")
