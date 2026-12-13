"""Groq adapter (OpenAI-compatible chat completions)."""

from __future__ import annotations

from relay.providers.openai_compat import (
    MAX_RETRY_AFTER_S,
    OpenAICompatAdapter,
    classify_status,
    parse_retry_after,
)

DEFAULT_BASE_URL = "https://api.groq.com/openai/v1"

__all__ = [
    "DEFAULT_BASE_URL",
    "MAX_RETRY_AFTER_S",
    "GroqAdapter",
    "classify_status",
    "parse_retry_after",
]


class GroqAdapter(OpenAICompatAdapter):
    name = "groq"
    default_base_url = DEFAULT_BASE_URL
    max_tokens_field = "max_completion_tokens"
    health_path = "models"
