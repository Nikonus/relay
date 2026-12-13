"""Concurrency limits, Prometheus metrics and the OpenRouter adapter (no database needed)."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from relay.auth.keys import SCOPE_CHAT, ApiKeyService, InMemoryKeyRepository
from relay.core.config import Settings
from relay.core.errors import ErrorClass
from relay.gateway.app import create_app
from relay.observability.metrics import Metrics
from relay.policy.concurrency import ConcurrencyExceededError, ConcurrencyLimiter
from relay.policy.counters import InMemoryCounterStore
from relay.policy.engine import PolicyEngine
from relay.policy.ledger import InMemoryBudgetLedger
from relay.providers.mock import MockAdapter
from relay.providers.openrouter import DEFAULT_BASE_URL, OpenRouterAdapter
from relay.providers.types import CompletionRequest, CompletionResponse
from relay.routing.engine import RoutingEngine
from relay.routing.models import AttemptStatus, ModelAlias, RoutingPolicy, Target
from relay.usage.events import InMemoryUsageSink, UsageStatus

PEPPER = SecretStr("c" * 40)
BODY = {"model": "slow", "messages": [{"role": "user", "content": "hello"}]}


class SlowAdapter(MockAdapter):
    """Blocks inside the provider call until `gate` is set."""

    def __init__(self, name: str = "slow") -> None:
        super().__init__(models=("m",), name=name)
        self.gate = asyncio.Event()
        self.entered = asyncio.Event()
        self.started = 0

    async def _complete(
        self, request: CompletionRequest, *, request_id: str, timeout_s: float
    ) -> CompletionResponse:
        self.started += 1
        self.entered.set()
        await self.gate.wait()
        return await super()._complete(request, request_id=request_id, timeout_s=timeout_s)


# ---- limiter unit ---------------------------------------------------------------


async def test_limiter_acquire_release_and_all_or_nothing() -> None:
    lim = ConcurrencyLimiter()
    assert lim.try_acquire("a", 2) and lim.try_acquire("a", 2)
    assert not lim.try_acquire("a", 2)
    lim.release("a")
    assert lim.try_acquire("a", 2)
    lim.release("a")
    lim.release("a")
    assert lim.active("a") == 0

    async with lim.slots([("k", 1), ("w", 5), ("none", None)]):
        assert (lim.active("k"), lim.active("w"), lim.active("none")) == (1, 1, 0)
        with pytest.raises(ConcurrencyExceededError):
            async with lim.slots([("w", 5), ("k", 1)]):
                pass
        assert lim.active("w") == 1  # the partial acquisition was rolled back
    assert (lim.active("k"), lim.active("w")) == (0, 0)


async def test_limiter_releases_on_exception_and_cancellation() -> None:
    lim = ConcurrencyLimiter()
    with pytest.raises(RuntimeError):
        async with lim.slots([("k", 1)]):
            raise RuntimeError("boom")
    assert lim.active("k") == 0

    started = asyncio.Event()

    async def hold() -> None:
        async with lim.slots([("k", 1)]):
            started.set()
            await asyncio.sleep(10)

    task = asyncio.create_task(hold())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert lim.active("k") == 0


# ---- gateway integration -----------------------------------------------------------


class Stack:
    def __init__(
        self, app: Any, keys: ApiKeyService, adapter: SlowAdapter, usage: InMemoryUsageSink
    ) -> None:
        self.app, self.keys, self.adapter, self.usage = app, keys, adapter, usage
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")

    async def key(self, ws: str = "w1", **kw: Any) -> str:
        return (
            await self.keys.create_key(workspace_id=ws, scopes=frozenset({SCOPE_CHAT}), **kw)
        ).plaintext

    def post(self, key: str) -> Any:
        return self.client.post(
            "/v1/chat/completions", json=BODY, headers={"Authorization": f"Bearer {key}"}
        )


@pytest.fixture
async def stack() -> AsyncIterator[Stack]:
    adapter = SlowAdapter()
    settings = Settings(
        key_pepper=PEPPER, workspace_max_concurrency=2, metrics_token=SecretStr("metrics-token-123")
    )
    keys = ApiKeyService(InMemoryKeyRepository(), PEPPER)
    routing = RoutingEngine(
        {"slow": adapter}, {"slow": ModelAlias("slow", (Target("slow", "m"),))}, RoutingPolicy()
    )
    usage = InMemoryUsageSink()
    app = create_app(
        settings=settings,
        keys=keys,
        routing=routing,
        policy=PolicyEngine(InMemoryCounterStore(), InMemoryBudgetLedger()),
        usage=usage,
        metrics=Metrics(),
    )
    s = Stack(app, keys, adapter, usage)
    yield s
    s.adapter.gate.set()
    await s.client.aclose()


async def test_key_concurrency_limit_rejects_then_recovers(stack: Stack) -> None:
    key = await stack.key(max_concurrency=1)
    first = asyncio.create_task(stack.post(key))
    await stack.adapter.entered.wait()
    second = await stack.post(key)
    assert (second.status_code, second.json()["error"]["code"]) == (
        429,
        "concurrency_limit_exceeded",
    )
    assert second.headers["retry-after"] == "1"
    assert stack.usage.events[-1].status is UsageStatus.REJECTED
    assert stack.adapter.started == 1  # the rejected request never reached the provider
    stack.adapter.gate.set()
    assert (await first).status_code == 200
    assert (await stack.post(key)).status_code == 200  # slot released


async def test_workspace_concurrency_limit_applies_across_keys(stack: Stack) -> None:
    keys = [await stack.key(), await stack.key(), await stack.key()]
    held = [asyncio.create_task(stack.post(k)) for k in keys[:2]]
    await asyncio.sleep(0.05)
    blocked = await stack.post(keys[2])
    assert (
        blocked.status_code == 429
        and blocked.json()["error"]["code"] == "concurrency_limit_exceeded"
    )
    other_ws = await stack.key(ws="w2")
    stack.adapter.gate.set()
    results = await asyncio.gather(*held)
    assert all(r.status_code == 200 for r in results)
    assert (await stack.post(other_ws)).status_code == 200


async def test_concurrency_rejection_releases_budget_reservation(stack: Stack) -> None:
    from relay.policy.models import BudgetPolicy

    key = await stack.key(max_concurrency=1, budget=BudgetPolicy(1000))
    first = asyncio.create_task(stack.post(key))
    await stack.adapter.entered.wait()
    assert (await stack.post(key)).status_code == 429
    stack.adapter.gate.set()
    assert (await first).status_code == 200


def test_invalid_key_concurrency_rejected() -> None:
    svc = ApiKeyService(InMemoryKeyRepository(), PEPPER)
    for bad in (0, 1001):
        with pytest.raises(ValueError):
            asyncio.run(
                svc.create_key(
                    workspace_id="w", scopes=frozenset({SCOPE_CHAT}), max_concurrency=bad
                )
            )


async def test_provider_concurrency_skips_saturated_route() -> None:
    limiter = ConcurrencyLimiter()
    primary, secondary = SlowAdapter("primary"), MockAdapter(models=("m",), name="secondary")
    engine = RoutingEngine(
        {"primary": primary, "secondary": secondary},
        {"a": ModelAlias("a", (Target("primary", "m"), Target("secondary", "m")))},
        RoutingPolicy(max_retries_per_target=0),
        limiter=limiter,
        provider_max_concurrency=1,
    )
    req = CompletionRequest.model_validate(
        {"model": "a", "messages": [{"role": "user", "content": "x"}]}
    )
    held = asyncio.create_task(engine.execute(req, request_id="r1"))
    await primary.entered.wait()
    result = await engine.execute(req, request_id="r2")
    assert result.response.provider == "secondary"
    assert [a.status for a in result.attempts] == [
        AttemptStatus.SKIPPED_CONCURRENCY,
        AttemptStatus.SUCCESS,
    ]
    assert result.attempts[0].error_class is ErrorClass.RATE_LIMIT
    assert primary.started == 1
    primary.gate.set()
    await held
    assert limiter.active("provider:primary") == 0


# ---- metrics --------------------------------------------------------------------


async def test_metrics_endpoint_requires_token_and_has_no_sensitive_labels(stack: Stack) -> None:
    key = await stack.key()
    stack.adapter.gate.set()
    assert (await stack.post(key)).status_code == 200
    assert (await stack.client.get("/metrics")).status_code == 401
    assert (
        await stack.client.get("/metrics", headers={"Authorization": "Bearer wrong"})
    ).status_code == 401
    r = await stack.client.get("/metrics", headers={"Authorization": "Bearer metrics-token-123"})
    assert r.status_code == 200
    text = r.text
    assert 'relay_requests_total{provider="slow",status="success"} 1.0' in text
    assert "relay_request_duration_seconds_count 1.0" in text
    assert "relay_gateway_overhead_seconds_bucket" in text
    for secret in (key, "w1", "hello", key.split("_")[1]):
        assert secret not in text


async def test_metrics_disabled_without_token() -> None:
    settings = Settings(key_pepper=PEPPER)
    app = create_app(
        settings=settings,
        keys=ApiKeyService(InMemoryKeyRepository(), PEPPER),
        routing=RoutingEngine({}, {}, RoutingPolicy()),
        policy=PolicyEngine(InMemoryCounterStore(), InMemoryBudgetLedger()),
        usage=InMemoryUsageSink(),
        metrics=Metrics(),
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.get("/metrics")).status_code == 404


def test_metrics_observe_counts_failures_and_fallbacks() -> None:
    m = Metrics()
    m.observe(
        status="error",
        provider=None,
        total_s=0.2,
        overhead_s=-0.01,
        error_code="unavailable",
        fallback_used=False,
        failed_attempt_classes=["unavailable", "timeout"],
    )
    m.observe(
        status="success",
        provider="groq",
        total_s=0.1,
        overhead_s=0.01,
        error_code=None,
        fallback_used=True,
        failed_attempt_classes=[],
    )
    out = m.render().decode()
    assert 'relay_request_errors_total{code="unavailable"} 1.0' in out
    assert 'relay_attempt_failures_total{error_class="timeout"} 1.0' in out
    assert "relay_fallbacks_total 1.0" in out
    assert 'relay_requests_total{provider="none",status="error"} 1.0' in out


# ---- OpenRouter adapter ------------------------------------------------------------


def or_adapter(handler: Any) -> OpenRouterAdapter:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OpenRouterAdapter(
        SecretStr("or-key-123"), allowed_models=["vendor/model:free"], client=client
    )


async def test_openrouter_request_shape_and_parsing() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "model": "vendor/model:free",
                "choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1},
            },
        )

    adapter = or_adapter(handler)
    req = CompletionRequest.model_validate(
        {
            "model": "vendor/model:free",
            "max_tokens": 9,
            "messages": [{"role": "user", "content": "x"}],
        }
    )
    res = await adapter.complete(req, request_id="r", timeout_s=5)
    assert res.provider == "openrouter" and res.output == "hi" and res.usage.total_tokens == 4
    assert str(seen[0].url) == f"{DEFAULT_BASE_URL}/chat/completions"
    payload = json.loads(seen[0].content)
    assert payload["max_tokens"] == 9 and "max_completion_tokens" not in payload
    assert seen[0].headers["authorization"] == "Bearer or-key-123"


async def test_openrouter_health_uses_credential_endpoint_and_maps_errors() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(401, json={"error": {"message": "bad key"}})

    adapter = or_adapter(handler)
    status = await adapter.health()
    assert paths == ["/api/v1/key"]
    assert status.state.value == "unhealthy" and status.error_class is ErrorClass.AUTHENTICATION
