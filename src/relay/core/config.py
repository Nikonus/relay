"""Server settings. Secrets come from the environment only (RELAY_* variables)."""

from __future__ import annotations

from typing import Literal

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MIN_PEPPER_CHARS = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="RELAY_", extra="ignore")

    env: Literal["development", "production"] = "development"
    key_pepper: SecretStr
    encryption_key: SecretStr | None = None  # required only for user-supplied provider credentials
    cors_origins: list[str] = []
    docs_enabled: bool = False
    hsts: bool = False  # enable only once HTTPS is confirmed end to end
    max_body_bytes: int = 1_000_000
    session_ttl_s: int = 8 * 3600
    cookie_secure: bool = True  # only disable for local HTTP development
    login_ip_limit: int = 30  # attempts per 5 minutes per client IP
    login_account_limit: int = 5  # attempts per 5 minutes per account
    stream_max_s: float = 300.0  # hard cap on one streamed response's duration
    workspace_max_concurrency: int = 100  # in-flight requests per workspace, per process
    provider_max_concurrency: int = 50  # in-flight calls per provider config, per process
    metrics_token: SecretStr | None = None  # enables GET /metrics (bearer token)
    database_url: SecretStr | None = None  # app-role URL (postgresql+asyncpg://...)\n    google_client_id: str | None = None  # Google Identity Services web client ID
    redis_url: SecretStr | None = None  # absent: per-process counters (single instance only)
    mock_enabled: bool = True  # exposes deterministic mock aliases for demos and tests

    @field_validator("key_pepper")
    @classmethod
    def _pepper_strength(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value()) < MIN_PEPPER_CHARS:
            raise ValueError(f"key_pepper must be at least {MIN_PEPPER_CHARS} characters")
        return value

    @field_validator("cors_origins")
    @classmethod
    def _explicit_origins(cls, value: list[str]) -> list[str]:
        for origin in value:
            if origin == "*" or not origin.startswith(("http://", "https://")):
                raise ValueError("cors_origins must be explicit http(s) origins, never '*'")
        return value

    @field_validator("max_body_bytes")
    @classmethod
    def _positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("max_body_bytes must be positive")
        return value
