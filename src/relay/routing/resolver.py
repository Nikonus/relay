"""Per-workspace routing built from database configuration.

Provider secrets are resolved from server environment variables named by each
config's `secret_ref` (restricted by the database to RELAY_PROVIDER_SECRET_*), so a
workspace admin can reference a secret the operator provisioned but can never read
or exfiltrate arbitrary environment variables."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping
from typing import Any

import httpx
from pydantic import SecretStr

from relay.policy.concurrency import ConcurrencyLimiter
from relay.providers.base import ProviderAdapter
from relay.providers.catalog import PROVIDERS
from relay.providers.compatible import CatalogCompatAdapter
from relay.providers.credentials import CredentialEncryptionError, decrypt_credential
from relay.providers.groq import GroqAdapter
from relay.providers.mock import MockAdapter
from relay.providers.openrouter import OpenRouterAdapter
from relay.routing.breaker import BreakerRegistry
from relay.routing.engine import RoutingEngine
from relay.routing.models import ModelAlias, RoutingPolicy, Target
from relay.routing.store import ProviderConfig, RoutingStore

DEFAULT_TTL_S = 10.0


def build_adapter(
    config: ProviderConfig,
    secret_lookup: Callable[[str], str | None],
    http: httpx.AsyncClient | None,
    encryption_key: str | None = None,
) -> ProviderAdapter | None:
    """None when the adapter cannot be built (disabled, or its secret is not provisioned)."""
    if config.status != "active":
        return None
    if config.provider == "mock":
        return MockAdapter(models=config.allowed_models, name="mock")
    if config.encrypted_api_key is not None:
        try:
            secret = decrypt_credential(config.encrypted_api_key, encryption_key)
        except CredentialEncryptionError:
            return None
        if config.provider in PROVIDERS:
            return CatalogCompatAdapter(
                config.provider,
                SecretStr(secret),
                allowed_models=config.allowed_models,
                client=http,
            )
        return None
    kinds = {"groq": GroqAdapter, "openrouter": OpenRouterAdapter}
    if config.provider in kinds and config.secret_ref:
        legacy_secret = secret_lookup(config.secret_ref)
        if not legacy_secret:
            return None
        return kinds[config.provider](
            SecretStr(legacy_secret), allowed_models=config.allowed_models, client=http
        )
    return None


class DbRoutingResolver:
    def __init__(
        self,
        store: RoutingStore,
        *,
        static_adapters: Mapping[str, ProviderAdapter] | None = None,
        static_aliases: Mapping[str, ModelAlias] | None = None,
        static_policy: RoutingPolicy | None = None,
        breakers: BreakerRegistry | None = None,
        http: httpx.AsyncClient | None = None,
        secret_lookup: Callable[[str], str | None] = os.environ.get,
        encryption_key: str | None = None,
        ttl_s: float = DEFAULT_TTL_S,
        clock: Callable[[], float] = time.monotonic,
        limiter: ConcurrencyLimiter | None = None,
        provider_max_concurrency: int | None = None,
    ) -> None:
        self._limiter = limiter
        self._provider_limit = provider_max_concurrency
        self._store = store
        self._static_adapters = dict(static_adapters or {})
        self._static_aliases = dict(static_aliases or {})
        self._static_policy = static_policy or RoutingPolicy()
        self._breakers = breakers or BreakerRegistry()
        self._http = http
        self._secret_lookup = secret_lookup
        self._encryption_key = encryption_key
        self._ttl_s = ttl_s
        self._clock = clock
        self._cache: dict[str, tuple[float, RoutingEngine]] = {}

    def secret_present(self, ref: str) -> bool:
        return bool(self._secret_lookup(ref))

    def invalidate(self, workspace_id: str) -> None:
        self._cache.pop(workspace_id, None)

    async def for_workspace(self, workspace_id: str) -> RoutingEngine:
        cached = self._cache.get(workspace_id)
        if cached and self._clock() - cached[0] < self._ttl_s:
            return cached[1]
        engine = await self._build(workspace_id)
        self._cache[workspace_id] = (self._clock(), engine)
        return engine

    async def _build(self, workspace_id: str) -> RoutingEngine:
        configs = {c.id: c for c in await self._store.list_providers(workspace_id)}
        policies = await self._store.active_policies(workspace_id)

        adapters: dict[str, ProviderAdapter] = dict(self._static_adapters)
        for config in configs.values():
            adapter = build_adapter(config, self._secret_lookup, self._http, self._encryption_key)
            if adapter is not None:
                adapters[config.id] = adapter

        aliases: dict[str, ModelAlias] = dict(self._static_aliases)
        alias_policies: dict[str, RoutingPolicy] = {}
        versions: dict[str, int] = {}
        for stored in policies:
            targets = tuple(
                Target(route.provider_config_id, route.model)
                for route in stored.routes
                if route.provider_config_id in adapters
                and route.model in {m.id for m in adapters[route.provider_config_id].models()}
            )
            if not targets:
                aliases.pop(stored.alias, None)  # no usable route: do not serve a stale built-in
                continue
            aliases[stored.alias] = ModelAlias(stored.alias, targets)
            alias_policies[stored.alias] = stored.policy
            versions[stored.alias] = stored.version
        return RoutingEngine(
            adapters,
            aliases,
            self._static_policy,
            self._breakers,
            alias_policies=alias_policies,
            alias_versions=versions,
            limiter=self._limiter,
            provider_max_concurrency=self._provider_limit,
        )

    async def provider_status(self, workspace_id: str) -> dict[str, dict[str, Any]]:
        """config id -> redacted runtime status (health, circuit)."""
        engine = await self.for_workspace(workspace_id)
        return {s["name"]: s for s in await engine.provider_status()}

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
