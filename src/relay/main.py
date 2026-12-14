"""Application factory: `uvicorn --factory relay.main:build_app`."""

from __future__ import annotations

from typing import Any

import httpx
from fastapi import FastAPI
from pydantic import SecretStr

from relay.admin.router import build_admin_router
from relay.admin.service import AdminAuth
from relay.admin.store import AdminStore
from relay.auth.keys import ApiKeyService
from relay.benchmark.runner import BenchmarkRunner
from relay.benchmark.store import BenchmarkStore
from relay.core.config import Settings
from relay.db.engine import Database
from relay.db.repos import SqlBudgetLedger, SqlKeyRepository, SqlUsageSink
from relay.gateway.app import create_app
from relay.gateway.chat import ChatService
from relay.observability.metrics import Metrics
from relay.policy.concurrency import ConcurrencyLimiter
from relay.policy.counters import CounterStore, InMemoryCounterStore, RedisCounterStore
from relay.policy.engine import PolicyEngine
from relay.policy.pricing import PricingCache, PricingStore
from relay.providers.base import ProviderAdapter
from relay.providers.mock import MockAdapter
from relay.routing.models import ModelAlias, Target
from relay.routing.resolver import DbRoutingResolver
from relay.routing.store import RoutingStore

MOCK_MODELS = ("mock-small", "mock-large")


def build_static_routing(
    settings: Settings,
) -> tuple[dict[str, ProviderAdapter], dict[str, ModelAlias]]:
    """Built-in demo aliases. Real providers are configured per workspace in the database."""
    if not settings.mock_enabled:
        return {}, {}
    adapters: dict[str, ProviderAdapter] = {"mock": MockAdapter(models=MOCK_MODELS)}
    aliases = {m: ModelAlias(m, (Target("mock", m),)) for m in MOCK_MODELS}
    return adapters, aliases


def _counters(redis_url: SecretStr | None) -> tuple[CounterStore, list[Any]]:
    if redis_url is None:
        return InMemoryCounterStore(), []
    from redis.asyncio import Redis

    client = Redis.from_url(redis_url.get_secret_value())
    return RedisCounterStore(client), [client]


def build_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    if settings.database_url is None:
        raise RuntimeError("RELAY_DATABASE_URL is required")
    db = Database(settings.database_url.get_secret_value())
    static_adapters, static_aliases = build_static_routing(settings)
    http = httpx.AsyncClient()
    limiter = ConcurrencyLimiter()
    metrics = Metrics()
    resolver = DbRoutingResolver(
        RoutingStore(db),
        static_adapters=static_adapters,
        static_aliases=static_aliases,
        http=http,
        encryption_key=(
            settings.encryption_key.get_secret_value() if settings.encryption_key else None
        ),
        limiter=limiter,
        provider_max_concurrency=settings.provider_max_concurrency,
    )
    counters, redis_clients = _counters(settings.redis_url)
    pricing_store = PricingStore(db)
    pricing_cache = PricingCache(pricing_store)

    async def close() -> None:
        await bench_runner.shutdown()
        await db.dispose()
        await resolver.aclose()
        for client in redis_clients:
            await client.aclose()

    keys = ApiKeyService(SqlKeyRepository(db), settings.key_pepper)
    store = AdminStore(db)
    auth = AdminAuth(
        store,
        counters,
        ttl_s=settings.session_ttl_s,
        ip_limit=settings.login_ip_limit,
        account_limit=settings.login_account_limit,
    )
    policy = PolicyEngine(counters, SqlBudgetLedger(db))
    usage = SqlUsageSink(db)
    chat = ChatService(
        routing=resolver,
        policy=policy,
        usage=usage,
        pricing=pricing_cache,
        limiter=limiter,
        workspace_max_concurrency=settings.workspace_max_concurrency,
        stream_max_s=settings.stream_max_s,
        metrics=metrics,
    )
    bench_store = BenchmarkStore(db)
    bench_runner = BenchmarkRunner(chat, keys, bench_store)
    admin_router = build_admin_router(
        settings=settings,
        store=store,
        auth=auth,
        keys=keys,
        routing_store=RoutingStore(db),
        resolver=resolver,
        pricing_store=pricing_store,
        pricing_cache=pricing_cache,
        chat=chat,
        bench_store=bench_store,
        bench_runner=bench_runner,
    )
    return create_app(
        admin_router=admin_router,
        settings=settings,
        keys=keys,
        routing=resolver,
        policy=policy,
        pricing=pricing_cache,
        usage=usage,
        chat=chat,
        metrics=metrics,
        readiness=[db.ping],
        on_shutdown=[close],
    )
