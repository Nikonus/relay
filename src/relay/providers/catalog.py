"""Allowlisted upstream endpoints for the first-party provider catalog.

No user-controlled URL is accepted here; this prevents SSRF through provider setup.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ProviderDefinition:
    id: str
    label: str
    base_url: str
    health_path: str = "models"


PROVIDERS: dict[str, ProviderDefinition] = {
    "groq": ProviderDefinition("groq", "Groq", "https://api.groq.com/openai/v1"),
    "openrouter": ProviderDefinition(
        "openrouter", "OpenRouter", "https://openrouter.ai/api/v1", "key"
    ),
    "openai": ProviderDefinition("openai", "OpenAI", "https://api.openai.com/v1"),
    "gemini": ProviderDefinition(
        "gemini", "Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai"
    ),
    "deepseek": ProviderDefinition("deepseek", "DeepSeek", "https://api.deepseek.com"),
    "xai": ProviderDefinition("xai", "xAI (Grok)", "https://api.x.ai/v1"),
    "mistral": ProviderDefinition("mistral", "Mistral AI", "https://api.mistral.ai/v1"),
    "together": ProviderDefinition("together", "Together AI", "https://api.together.ai/v1"),
    "fireworks": ProviderDefinition(
        "fireworks", "Fireworks AI", "https://api.fireworks.ai/inference/v1"
    ),
    "cerebras": ProviderDefinition("cerebras", "Cerebras", "https://api.cerebras.ai/v1"),
}


def provider_options() -> list[dict[str, str]]:
    return [{"id": p.id, "label": p.label} for p in PROVIDERS.values()]
