from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from relay.auth.keys import SCOPE_CHAT, SCOPE_MODELS, ApiKeyService, InMemoryKeyRepository
from relay.core.config import Settings
from relay.core.errors import ErrorClass, ProviderError
from relay.gateway.app import create_app
from relay.policy.counters import InMemoryCounterStore
from relay.policy.engine import PolicyEngine
from relay.policy.ledger import InMemoryBudgetLedger
from relay.policy.models import (
    BudgetPolicy,
    ModelPrice,
    PriceTable,
    RateLimitPolicy,
    TokenLimits,
)
from relay.providers.mock import MockAdapter
from relay.routing.engine import RoutingEngine
from relay.routing.models import ModelAlias, RoutingPolicy, Target
from relay.usage.events import InMemoryUsageSink, UsageStatus

PROMPT = "super secret prompt text zebra"


@dataclass
class Env:
    client: httpx.AsyncClient
    keys: ApiKeyService
    primary: MockAdapter
    secondary: MockAdapter
    usage: InMemoryUsageSink
    settings: Settings
    ledger: InMemoryBudgetLedger

    async def key(
        self, scopes: frozenset[str] = frozenset({SCOPE_CHAT, SCOPE_MODELS}), **kw: Any
    ) -> str:
        created = await self.keys.create_key(workspace_id="w1", scopes=scopes, **kw)
        return created.plaintext


def build(
    *,
    readiness: list[Any] | None = None,
    policy: PolicyEngine | None = None,
    **settings_kw: Any,
) -> tuple[Env, Any]:
    settings = Settings(key_pepper=SecretStr("k" * 40), **settings_kw)
    keys = ApiKeyService(InMemoryKeyRepository(), settings.key_pepper)
    primary = MockAdapter(name="primary")
    secondary = MockAdapter(name="secondary")
    routing = RoutingEngine(
        {"primary": primary, "secondary": secondary},
        {
            "smart": ModelAlias(
                "smart", (Target("primary", "mock-small"), Target("secondary", "mock-large"))
            ),
            "cheap": ModelAlias("cheap", (Target("primary", "mock-small"),)),
        },
        RoutingPolicy(backoff_base_s=0.0, backoff_cap_s=0.0),
    )
    ledger = InMemoryBudgetLedger()
    prices = PriceTable({"primary/mock-small": ModelPrice(1_000_000, 1_000_000)})
    engine = policy or PolicyEngine(InMemoryCounterStore(), ledger, prices)
    usage = InMemoryUsageSink()
    app = create_app(
        settings=settings,
        keys=keys,
        routing=routing,
        policy=engine,
        usage=usage,
        readiness=readiness or [],
    )
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t"
    )
    return Env(client, keys, primary, secondary, usage, settings, ledger), app


@pytest.fixture
async def env() -> AsyncIterator[Env]:
    e, _ = build()
    yield e
    await e.client.aclose()


def body(model: str = "smart", content: str = PROMPT, **kw: Any) -> dict[str, Any]:
    return {"model": model, "messages": [{"role": "user", "content": content}], **kw}


def auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


# ---- health & hardening -------------------------------------------------------


async def test_liveness(env: Env) -> None:
    r = await env.client.get("/health/live")
    assert (r.status_code, r.json()) == (200, {"status": "ok"})


async def test_readiness_ok_and_failure_discloses_nothing() -> None:
    async def bad() -> bool:
        raise RuntimeError("postgres://user:pw@internal-host/db")

    e, _ = build(readiness=[bad])
    r = await e.client.get("/health/ready")
    assert r.status_code == 503
    assert r.json() == {"status": "unavailable"}
    ok, _ = build()
    assert (await ok.client.get("/health/ready")).json() == {"status": "ready"}


async def test_security_headers_and_request_id(env: Env) -> None:
    r = await env.client.get("/health/live")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-request-id"].startswith("req_")
    assert "strict-transport-security" not in r.headers


async def test_hsts_only_when_enabled() -> None:
    e, _ = build(hsts=True)
    assert "strict-transport-security" in (await e.client.get("/health/live")).headers


async def test_client_supplied_request_id_is_ignored(env: Env) -> None:
    r = await env.client.get("/health/live", headers={"X-Request-ID": "evil"})
    assert r.headers["x-request-id"] != "evil"


async def test_docs_disabled_by_default(env: Env) -> None:
    for path in ("/docs", "/openapi.json", "/redoc"):
        assert (await env.client.get(path)).status_code == 404


async def test_cors_off_by_default_and_explicit_when_configured(env: Env) -> None:
    r = await env.client.get("/health/live", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers
    e, _ = build(cors_origins=["https://app.example.com"])
    good = await e.client.get("/health/live", headers={"Origin": "https://app.example.com"})
    bad = await e.client.get("/health/live", headers={"Origin": "https://evil.example"})
    assert good.headers["access-control-allow-origin"] == "https://app.example.com"
    assert "access-control-allow-origin" not in bad.headers
    assert "access-control-allow-credentials" not in good.headers


async def test_oversized_body_rejected() -> None:
    e, _ = build(max_body_bytes=100)
    key = await e.key()
    r = await e.client.post("/v1/chat/completions", json=body(content="x" * 500), headers=auth(key))
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "request_too_large"


async def test_unknown_route_is_generic_404(env: Env) -> None:
    r = await env.client.get("/admin/secrets")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"


# ---- authentication -----------------------------------------------------------


async def test_missing_key_401(env: Env) -> None:
    r = await env.client.post("/v1/chat/completions", json=body())
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert r.json()["error"]["code"] == "missing_api_key"
    assert env.primary.calls == []


async def test_auth_runs_before_body_validation(env: Env) -> None:
    r = await env.client.post("/v1/chat/completions", json={"garbage": True})
    assert r.status_code == 401


async def test_revoked_key_401(env: Env) -> None:
    created = await env.keys.create_key(workspace_id="w1", scopes=frozenset({SCOPE_CHAT}))
    await env.keys.revoke(created.record.id, "w1")
    r = await env.client.post("/v1/chat/completions", json=body(), headers=auth(created.plaintext))
    assert (r.status_code, r.json()["error"]["code"]) == (401, "api_key_revoked")


async def test_wrong_scope_403(env: Env) -> None:
    key = await env.key(scopes=frozenset({SCOPE_MODELS}))
    r = await env.client.post("/v1/chat/completions", json=body(), headers=auth(key))
    assert (r.status_code, r.json()["error"]["code"]) == (403, "insufficient_scope")


# ---- happy path ---------------------------------------------------------------


async def test_completion_is_openai_shaped(env: Env) -> None:
    key = await env.key()
    r = await env.client.post("/v1/chat/completions", json=body(), headers=auth(key))
    assert r.status_code == 200
    data = r.json()
    assert data["object"] == "chat.completion"
    assert data["id"] == f"chatcmpl-{r.headers['x-request-id']}"
    assert data["model"] == "smart"
    assert data["choices"][0]["message"] == {"role": "assistant", "content": f"mock:{PROMPT}"}
    assert data["choices"][0]["finish_reason"] == "stop"
    u = data["usage"]
    assert u["total_tokens"] == u["prompt_tokens"] + u["completion_tokens"]


async def test_usage_event_recorded_without_prompt_content(env: Env) -> None:
    key = await env.key()
    r = await env.client.post("/v1/chat/completions", json=body(), headers=auth(key))
    (event,) = env.usage.events
    assert event.status is UsageStatus.SUCCESS
    assert event.request_id == r.headers["x-request-id"]
    assert (event.provider, event.model, event.alias) == ("primary", "mock-small", "smart")
    assert event.input_tokens == 5
    assert event.cost_source == "estimate"
    assert "zebra" not in repr(event)


async def test_models_endpoint_respects_allow_list(env: Env) -> None:
    key = await env.key(allowed_aliases=frozenset({"cheap"}))
    r = await env.client.get("/v1/models", headers=auth(key))
    assert [m["id"] for m in r.json()["data"]] == ["cheap"]
    everything = await env.key()
    r = await env.client.get("/v1/models", headers=auth(everything))
    assert [m["id"] for m in r.json()["data"]] == ["cheap", "smart"]


# ---- validation ---------------------------------------------------------------


async def test_unknown_field_rejected_without_echoing_input(env: Env) -> None:
    key = await env.key()
    r = await env.client.post(
        "/v1/chat/completions", json=body(top_k=3, content=PROMPT), headers=auth(key)
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_request"
    assert "zebra" not in r.text
    assert env.primary.calls == []


async def test_stream_options_require_stream(env: Env) -> None:
    key = await env.key()
    r = await env.client.post(
        "/v1/chat/completions", json=body(stream_options={"include_usage": True}), headers=auth(key)
    )
    assert r.status_code == 400 and env.primary.calls == []


async def test_invalid_temperature_400(env: Env) -> None:
    key = await env.key()
    r = await env.client.post("/v1/chat/completions", json=body(temperature=9), headers=auth(key))
    assert r.status_code == 400
    assert r.json()["error"]["details"][0]["field"] == "temperature"


async def test_unknown_model_404(env: Env) -> None:
    key = await env.key()
    r = await env.client.post("/v1/chat/completions", json=body("nope"), headers=auth(key))
    assert (r.status_code, r.json()["error"]["code"]) == (404, "model_not_found")


async def test_model_not_allowed_403_and_recorded(env: Env) -> None:
    key = await env.key(allowed_aliases=frozenset({"cheap"}))
    r = await env.client.post("/v1/chat/completions", json=body("smart"), headers=auth(key))
    assert (r.status_code, r.json()["error"]["code"]) == (403, "model_not_allowed")
    assert env.usage.events[0].status is UsageStatus.REJECTED
    assert env.primary.calls == []


# ---- policy -------------------------------------------------------------------


async def test_rate_limit_429_with_retry_after_and_no_provider_call(env: Env) -> None:
    key = await env.key(rate_limit=RateLimitPolicy(requests=2, window_s=60))
    for _ in range(2):
        ok = await env.client.post("/v1/chat/completions", json=body(), headers=auth(key))
        assert ok.status_code == 200
    assert ok.headers["x-ratelimit-limit"] == "2"
    assert ok.headers["x-ratelimit-remaining"] == "0"
    r = await env.client.post("/v1/chat/completions", json=body(), headers=auth(key))
    assert r.status_code == 429
    assert 1 <= int(r.headers["retry-after"]) <= 60
    assert len(env.primary.calls) == 2


async def test_budget_exhaustion_402_no_provider_call(env: Env) -> None:
    key = await env.key(budget=BudgetPolicy(ceiling_micros=80))
    first = await env.client.post(
        "/v1/chat/completions", json=body(max_tokens=60), headers=auth(key)
    )
    assert first.status_code == 200
    r = await env.client.post("/v1/chat/completions", json=body(max_tokens=60), headers=auth(key))
    assert (r.status_code, r.json()["error"]["code"]) == (402, "budget_exhausted")
    assert len(env.primary.calls) == 1


async def test_budget_settles_to_actual_usage(env: Env) -> None:
    key = await env.key(budget=BudgetPolicy(ceiling_micros=10_000))
    await env.client.post("/v1/chat/completions", json=body("cheap", "a b c"), headers=auth(key))
    (event,) = env.usage.events
    assert event.cost_micros == event.input_tokens + event.output_tokens
    created = (await env.keys._repo.list_for_workspace("w1"))[0]  # noqa: SLF001
    spent = await env.ledger.spent(
        "w1",
        created.id,
        datetime.now(UTC).strftime("%Y-%m"),
    )
    assert spent == event.cost_micros


async def test_default_output_cap_applied_when_budgeted(env: Env) -> None:
    key = await env.key(token_limits=TokenLimits(max_output_tokens=2))
    r = await env.client.post(
        "/v1/chat/completions", json=body(content="a b c d e"), headers=auth(key)
    )
    assert r.json()["usage"]["completion_tokens"] == 2
    assert r.json()["choices"][0]["finish_reason"] == "length"


# ---- routing outcomes ---------------------------------------------------------


async def test_fallback_is_transparent_and_recorded(env: Env) -> None:
    env.primary.enqueue(*[ProviderError(ErrorClass.UNAVAILABLE, "primary")] * 2)
    key = await env.key()
    r = await env.client.post("/v1/chat/completions", json=body(), headers=auth(key))
    assert r.status_code == 200
    (event,) = env.usage.events
    assert event.fallback_used is True
    assert event.provider == "secondary"
    assert len(event.attempts) == 3


@pytest.mark.parametrize(
    ("error_class", "status", "code"),
    [
        (ErrorClass.INVALID_REQUEST, 400, "invalid_request"),
        (ErrorClass.POLICY_REJECTION, 422, "content_rejected"),
        (ErrorClass.AUTHENTICATION, 502, "provider_error"),
        (ErrorClass.UNKNOWN, 502, "provider_error"),
    ],
)
async def test_non_transient_errors_map_without_fallback(
    env: Env, error_class: ErrorClass, status: int, code: str
) -> None:
    env.primary.enqueue(ProviderError(error_class, "primary", detail="gsk_LEAKED_KEY"))
    key = await env.key()
    r = await env.client.post("/v1/chat/completions", json=body(), headers=auth(key))
    assert (r.status_code, r.json()["error"]["code"]) == (status, code)
    assert "gsk_LEAKED_KEY" not in r.text
    assert env.secondary.calls == []
    assert env.usage.events[0].status is UsageStatus.ERROR


async def test_all_providers_down_503(env: Env) -> None:
    env.primary.enqueue(*[ProviderError(ErrorClass.UNAVAILABLE, "primary")] * 2)
    env.secondary.enqueue(*[ProviderError(ErrorClass.UNAVAILABLE, "secondary")] * 2)
    key = await env.key()
    r = await env.client.post("/v1/chat/completions", json=body(), headers=auth(key))
    assert (r.status_code, r.json()["error"]["code"]) == (503, "provider_unavailable")


async def test_provider_timeout_504(env: Env) -> None:
    env.primary.enqueue(*[ProviderError(ErrorClass.TIMEOUT, "primary")] * 2)
    key = await env.key()
    r = await env.client.post("/v1/chat/completions", json=body("cheap"), headers=auth(key))
    assert (r.status_code, r.json()["error"]["code"]) == (504, "provider_timeout")


async def test_provider_rate_limit_surfaces_retry_after(env: Env) -> None:
    env.primary.enqueue(*[ProviderError(ErrorClass.RATE_LIMIT, "primary", retry_after_s=0.5)] * 2)
    key = await env.key()
    r = await env.client.post("/v1/chat/completions", json=body("cheap"), headers=auth(key))
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "provider_rate_limited"
    assert int(r.headers["retry-after"]) >= 1


async def test_failed_request_releases_budget_reservation(env: Env) -> None:
    env.primary.enqueue(ProviderError(ErrorClass.INVALID_REQUEST, "primary"))
    key = await env.key(budget=BudgetPolicy(ceiling_micros=100))
    await env.client.post(
        "/v1/chat/completions", json=body("cheap", max_tokens=40), headers=auth(key)
    )
    r = await env.client.post(
        "/v1/chat/completions", json=body("cheap", max_tokens=40), headers=auth(key)
    )
    assert r.status_code == 200  # first (failed) call did not consume the budget


async def test_unhandled_error_returns_safe_500() -> None:
    class Exploding(PolicyEngine):
        async def authorize(self, *a: Any, **k: Any) -> Any:
            raise RuntimeError("db password=hunter2")

    e, _ = build(policy=Exploding(InMemoryCounterStore(), InMemoryBudgetLedger()))
    key = await e.key()
    r = await e.client.post("/v1/chat/completions", json=body(), headers=auth(key))
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "internal_error"
    assert "hunter2" not in r.text and "Traceback" not in r.text
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-request-id"].startswith("req_")


async def test_usage_sink_failure_does_not_break_response(env: Env) -> None:
    async def boom(_: Any) -> None:
        raise RuntimeError("sink down")

    setattr(env.usage, "record", boom)  # noqa: B010
    key = await env.key()
    r = await env.client.post("/v1/chat/completions", json=body(), headers=auth(key))
    assert r.status_code == 200
