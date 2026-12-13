"""OpenRouter adapter (OpenAI-compatible chat completions)."""

from __future__ import annotations

from relay.providers.openai_compat import OpenAICompatAdapter

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"


class OpenRouterAdapter(OpenAICompatAdapter):
    name = "openrouter"
    default_base_url = DEFAULT_BASE_URL
    max_tokens_field = "max_tokens"
    health_path = "key"  # validates the credential; /models is public (verify in a live smoke test)
