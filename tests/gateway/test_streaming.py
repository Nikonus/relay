"""Streaming: SSE format, commit-after-first-chunk semantics, guaranteed settlement."""

import json
import math
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from relay.auth.keys import SCOPE_CHAT, ApiKeyRecord, ApiKeyService, InMemoryKeyRepository
from relay.core.config import Settings
from relay.core.errors import ErrorClass, ProviderError
from relay.gateway.app import create_app
from relay.gateway.chat import ChatService, StreamErrorEvent
from relay.observability.metrics import Metrics
from relay.policy.concurrency import ConcurrencyLimiter
from relay.policy.counters import InMemoryCounterStore
from relay.policy.engine import PolicyEngine, PolicyViolation
from relay.policy.ledger import InMemoryBudgetLedger
from relay.policy.models import BudgetPolicy, ModelPrice, PriceTable, RateLimitPolicy
from relay.providers.mock import MockAdapter
from relay.providers.types import CompletionRequest, StreamChunk
from relay.routing.breaker import BreakerRegistry
from relay.routing.engine import RoutingEngine
from relay.routing.models import AttemptStatus, ModelAlias, RoutingError, RoutingPolicy, Target
from relay.usage.events import InMemoryUsageSink, UsageStatus

PEPPER = SecretStr("s" * 40)
PRICES = PriceTable(
    {
        "primary/mock-small": ModelPrice(1_000_000, 1_000_000),
        "secondary/mock-large": ModelPrice(1_000_000, 1_000_000),
    }
)
BODY = {
    "model": "smart",
    "stream": True,
    "messages": [{"role": "user", "content": "hello big world"}],
}


class NoStream(MockAdapter):
    supports_streaming = False


class Stack:
    def __init__(self) -> None:
        self.primary = MockAdapter(name="primary", models=("mock-small",))
        self.secondary = MockAdapter(name="secondary", models=("mock-large",))
        self.nostream = NoStream(name="nostream", models=("m",))
        self.limiter = ConcurrencyLimiter()
        self.ledger = InMemoryBudgetLedger()
        self.usage = InMemoryUsageSink()
        self.metrics = Metrics()
        self.breakers = BreakerRegistry(failure_threshold=1)
        self.settings = Settings(key_pepper=PEPPER)
        self.keys = ApiKeyService(InMemoryKeyRepository(), PEPPER)
        self.engine = RoutingEngine(
            {"primary": self.primary, "secondary": self.secondary, "nostream": self.nostream},
            {
                "smart": ModelAlias(
                    "smart", (Target("primary", "mock-small"), Target("secondary", "mock-large"))
                ),
                "mixed": ModelAlias(
                    "mixed", (Target("nostream", "m"), Target("secondary", "mock-large"))
                ),
                "plain": ModelAlias("plain", (Target("nostream", "m"),)),
            },
            RoutingPolicy(max_retries_per_target=0, backoff_base_s=0, backoff_cap_s=0),
            self.breakers,
            limiter=self.limiter,
            provider_max_concurrency=5,
        )
        self.policy = PolicyEngine(InMemoryCounterStore(), self.ledger, PRICES)
        self.chat = ChatService(
            routing=self.engine,
            policy=self.policy,
            usage=self.usage,
            limiter=self.limiter,
            metrics=self.metrics,
        )
        self.app = create_app(
            settings=self.settings,
            keys=self.keys,
            routing=self.engine,
            policy=self.policy,
            usage=self.usage,
            chat=self.chat,
            metrics=self.metrics,
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://t"
        )

    async def key(self, **kw: Any) -> str:
        return (
            await self.keys.create_key(workspace_id="w1", scopes=frozenset({SCOPE_CHAT}), **kw)
        ).plaintext

    async def record(self, **kw: Any) -> ApiKeyRecord:
        return (
            await self.keys.create_key(workspace_id="w1", scopes=frozenset({SCOPE_CHAT}), **kw)
        ).record

    async def sse(self, key: str, body: dict[str, Any] = BODY) -> tuple[httpx.Response, list[Any]]:
        r = await self.client.post(
            "/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {key}"}
        )
        frames: list[Any] = []
        for block in r.text.split("\n\n"):
            if block.startswith("data: "):
                payload = block[6:]
                frames.append(payload if payload == "[DONE]" else json.loads(payload))
        return r, frames


def text_of(frames: list[Any]) -> str:
    return "".join(
        c["choices"][0]["delta"].get("content", "")
        for c in frames
        if isinstance(c, dict) and c.get("choices")
    )


@pytest.fixture
async def st() -> AsyncIterator[Stack]:
    s = Stack()
    yield s
    await s.client.aclose()


def req(model: str = "smart", **kw: Any) -> CompletionRequest:
    return CompletionRequest.model_validate(
        {
            "model": model,
            "stream": True,
            "messages": [{"role": "user", "content": "hello big world"}],
            **kw,
        }
    )


# ---- wire format -----------------------------------------------------------------


async def test_sse_format_and_usage_record(st: Stack) -> None:
    r, frames = await st.sse(await st.key())
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["cache-control"] == "no-store" and r.headers["x-accel-buffering"] == "no"
    assert frames[-1] == "[DONE]" and text_of(frames) == "mock:hello big world"
    first = frames[0]
    assert first["object"] == "chat.completion.chunk" and first["model"] == "smart"
    assert (
        first["choices"][0]["delta"]["role"] == "assistant"
        and "role" not in frames[1]["choices"][0]["delta"]
    )
    assert (
        frames[-2]["choices"][0]["finish_reason"] == "stop"
        and frames[-2]["choices"][0]["delta"] == {}
    )
    assert not any(isinstance(f, dict) and "usage" in f for f in frames)  # not requested
    (ev,) = st.usage.events
    assert ev.status is UsageStatus.SUCCESS and ev.usage_source == "provider"
    assert (ev.input_tokens, ev.output_tokens, ev.cost_micros, ev.cost_source) == (
        3,
        3,
        6,
        "estimate",
    )
    assert ev.provider == "primary" and ev.error_code is None


async def test_include_usage_adds_a_final_usage_chunk(st: Stack) -> None:
    _, frames = await st.sse(await st.key(), {**BODY, "stream_options": {"include_usage": True}})
    usage = frames[-2]
    assert usage["choices"] == [] and usage["usage"] == {
        "prompt_tokens": 3,
        "completion_tokens": 3,
        "total_tokens": 6,
    }
    assert frames[-1] == "[DONE]"


async def test_missing_provider_usage_is_estimated_and_labelled(st: Stack) -> None:
    st.primary.omit_stream_usage = True
    await st.sse(await st.key())
    (ev,) = st.usage.events
    text = "mock:hello big world"
    assert (
        ev.usage_source == "estimated"
        and ev.output_tokens == math.ceil(len(text) / 4)
        and ev.input_tokens > 0
    )


# ---- failures before and after the first chunk ---------------------------------------


async def test_failure_before_first_chunk_falls_back_transparently(st: Stack) -> None:
    st.primary.enqueue(ProviderError(ErrorClass.UNAVAILABLE, "primary"))
    r, frames = await st.sse(await st.key())
    assert r.status_code == 200 and text_of(frames) == "mock:hello big world"
    (ev,) = st.usage.events
    assert ev.fallback_used is True and ev.provider == "secondary"
    assert [a.status for a in ev.attempts] == [AttemptStatus.ERROR, AttemptStatus.SUCCESS]


async def test_all_routes_failing_before_output_is_a_normal_error_response(st: Stack) -> None:
    st.primary.enqueue(ProviderError(ErrorClass.UNAVAILABLE, "primary"))
    st.secondary.enqueue(ProviderError(ErrorClass.TIMEOUT, "secondary"))
    r = await st.client.post(
        "/v1/chat/completions", json=BODY, headers={"Authorization": f"Bearer {await st.key()}"}
    )
    assert r.status_code == 504 and r.headers["content-type"].startswith("application/json")
    assert st.usage.events[0].status is UsageStatus.ERROR


async def test_midstream_failure_is_reported_never_replayed_on_another_route(st: Stack) -> None:
    st.primary.fail_stream_after = 1
    r, frames = await st.sse(await st.key())
    assert r.status_code == 200
    assert frames[-1] == "[DONE]" and frames[-2]["error"]["code"] == "stream_interrupted"
    assert text_of(frames) == "mock:hello"  # partial output only; nothing replayed
    assert st.secondary.calls == []
    (ev,) = st.usage.events
    assert ev.status is UsageStatus.ERROR and ev.error_code == "stream_interrupted"
    assert (
        ev.attempts[-1].status is AttemptStatus.ERROR
        and ev.attempts[-1].error_class is ErrorClass.UNAVAILABLE
    )
    assert st.breakers.get("primary").allow() is False  # the failure counted against the circuit


async def test_midstream_failure_settles_budget_to_partial_usage(st: Stack) -> None:
    st.primary.fail_stream_after = 1
    key = await st.record(budget=BudgetPolicy(ceiling_micros=10_000))
    stream, reservation = await st.chat.run_stream(key, req(max_tokens=100), "req_1")
    events = [e async for e in stream]
    assert isinstance(events[-1], StreamErrorEvent)
    spent = await st.ledger.spent("w1", key.id, reservation.period_id or "")
    assert (
        0 < spent < reservation.reserved_micros
    )  # reservation replaced by what was actually produced


# ---- guaranteed finalization -----------------------------------------------------------


async def test_client_disconnect_still_settles_records_and_releases_everything(st: Stack) -> None:
    key = await st.record(budget=BudgetPolicy(ceiling_micros=10_000), max_concurrency=1)
    stream, reservation = await st.chat.run_stream(key, req(), "req_d")
    assert st.limiter.active(f"key:{key.id}") == 1 and st.limiter.active("provider:primary") == 1
    first = await stream.__anext__()
    assert isinstance(first, StreamChunk)
    await stream.aclose()  # the client went away
    await stream.aclose()  # idempotent
    (ev,) = st.usage.events
    assert ev.status is UsageStatus.SUCCESS and ev.error_code == "client_disconnected"
    assert st.limiter.active(f"key:{key.id}") == 0 and st.limiter.active("provider:primary") == 0
    assert await st.ledger.spent("w1", key.id, reservation.period_id or "") == ev.cost_micros


async def test_stream_that_is_never_iterated_is_still_finalized_once(st: Stack) -> None:
    key = await st.record(max_concurrency=1)
    stream, _ = await st.chat.run_stream(key, req(), "req_n")
    await stream.aclose()
    await stream.aclose()
    assert len(st.usage.events) == 1 and st.limiter.active(f"key:{key.id}") == 0
    st.primary.calls.clear()
    assert (await st.chat.run(key, req(stream=False), "req_after")).response.output.startswith(
        "mock:"
    )


async def test_streams_hold_key_concurrency_until_they_end(st: Stack) -> None:
    key = await st.record(max_concurrency=1)
    stream, _ = await st.chat.run_stream(key, req(), "req_a")
    with pytest.raises(PolicyViolation) as exc:
        await st.chat.run_stream(key, req(), "req_b")
    assert exc.value.code == "concurrency_limit_exceeded"
    _ = [e async for e in stream]
    again, _ = await st.chat.run_stream(key, req(), "req_c")
    await again.aclose()


async def test_stream_max_duration_cuts_a_long_stream(st: Stack) -> None:
    st.chat.stream_max_s = 0.0
    key = await st.record()
    stream, _ = await st.chat.run_stream(key, req(), "req_t")
    events = [e async for e in stream]
    assert (
        isinstance(events[-1], StreamErrorEvent) and st.usage.events[0].status is UsageStatus.ERROR
    )


# ---- capability, auth and policy ----------------------------------------------------------


async def test_routes_without_streaming_support_are_skipped(st: Stack) -> None:
    key = await st.key()
    r, frames = await st.sse(key, {**BODY, "model": "mixed"})
    assert r.status_code == 200 and text_of(frames) == "mock:hello big world"
    ev = st.usage.events[0]
    assert [a.status for a in ev.attempts] == [
        AttemptStatus.SKIPPED_CAPABILITY,
        AttemptStatus.SUCCESS,
    ]
    assert st.nostream.calls == []
    plain = await st.client.post(
        "/v1/chat/completions",
        json={**BODY, "model": "mixed", "stream": False},
        headers={"Authorization": f"Bearer {key}"},
    )
    assert (
        plain.status_code == 200 and st.nostream.calls
    )  # non-streaming still uses the first route


async def test_alias_with_no_streaming_route_is_rejected_clearly(st: Stack) -> None:
    r = await st.client.post(
        "/v1/chat/completions",
        json={**BODY, "model": "plain"},
        headers={"Authorization": f"Bearer {await st.key()}"},
    )
    assert (r.status_code, r.json()["error"]["code"]) == (400, "invalid_request")
    assert st.nostream.calls == []


async def test_auth_and_policy_failures_return_normal_errors_not_streams(st: Stack) -> None:
    assert (await st.client.post("/v1/chat/completions", json=BODY)).status_code == 401
    limited = await st.key(rate_limit=RateLimitPolicy(1, 60))
    ok, _ = await st.sse(limited)
    assert ok.status_code == 200
    r = await st.client.post(
        "/v1/chat/completions", json=BODY, headers={"Authorization": f"Bearer {limited}"}
    )
    assert (
        r.status_code == 429
        and "retry-after" in r.headers
        and r.headers["content-type"].startswith("application/json")
    )
    ok_headers = ok.headers
    assert ok_headers["x-ratelimit-limit"] == "1"
    broke = await st.key(budget=BudgetPolicy(ceiling_micros=0))
    b = await st.client.post(
        "/v1/chat/completions", json=BODY, headers={"Authorization": f"Bearer {broke}"}
    )
    assert (b.status_code, b.json()["error"]["code"]) == (402, "budget_exhausted")


async def test_streaming_metrics_are_recorded(st: Stack) -> None:
    st.primary.enqueue(ProviderError(ErrorClass.UNAVAILABLE, "primary"))
    await st.sse(await st.key())
    out = st.metrics.render().decode()
    assert 'relay_requests_total{provider="secondary",status="success"} 1.0' in out
    assert (
        "relay_fallbacks_total 1.0" in out
        and 'relay_attempt_failures_total{error_class="unavailable"} 1.0' in out
    )


async def test_engine_open_stream_raises_for_unknown_alias_and_no_capable_route(st: Stack) -> None:
    from relay.routing.models import AliasNotFoundError

    with pytest.raises(AliasNotFoundError):
        await st.engine.open_stream(req("nope"), request_id="r")
    with pytest.raises(RoutingError) as exc:
        await st.engine.open_stream(req("plain"), request_id="r")
    assert exc.value.error.error_class is ErrorClass.INVALID_REQUEST
