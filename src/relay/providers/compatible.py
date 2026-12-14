"""Adapter factory for the allowlisted OpenAI-compatible provider catalog."""
from __future__ import annotations

from pydantic import SecretStr

from relay.providers.catalog import PROVIDERS
from relay.providers.openai_compat import OpenAICompatAdapter


class CatalogCompatAdapter(OpenAICompatAdapter):
    """One tested transport implementation with a provider-specific identity and endpoint."""

    def __init__(self, provider: str, api_key: SecretStr, *, allowed_models, client=None) -> None:
        definition = PROVIDERS[provider]
        self.name = provider
        self.default_base_url = definition.base_url
        self.health_path = definition.health_path
        self.max_tokens_field = "max_completion_tokens" if provider == "groq" else "max_tokens"
        super().__init__(api_key, allowed_models=allowed_models, client=client)
