"""The inference path shared by /v1/chat/completions and the admin playground."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from relay.auth.keys import ApiKeyRecord
from relay.core.errors import ErrorClass, ProviderError
from relay.observability.metrics import Metrics
from relay.policy.concurrency import ConcurrencyExceededError, ConcurrencyLimiter
from relay.policy.engine import PolicyEngine, PolicyViolation, Reservation, estimate_input_tokens
from relay.policy.models import PriceTable
from relay.policy.pricing import PricingSource
from relay.providers.types import (
    CompletionRequest,
    CompletionResponse,
    FinishReason,
    StreamChunk,
    Usage,
)
from relay.routing.engine import RoutingEngine, RoutingSource
from relay.routing.models import (
    AliasNotFoundError,
    Attempt,
    AttemptStatus,
    RoutingError,
    RoutingResult,
    StreamStart,
    Target,
    fallback_used,
)
from relay.usage.events import UsageEvent, UsageSink, UsageStatus

logger = logging.getLogger("relay.gateway")

DEFAULT_STREAM_MAX_S = 300.0


@dataclass(frozen=True, slots=True)
class ChatOutcome:
    request_id: str
    response: CompletionResponse
    result: RoutingResult
    reservation: Reservation
    cost_micros: int
    cost_source: str
    pricing_entry_id: str | None
    policy_version: int | None
    total_ms: float
    overhead_ms: float
    trace: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class StreamErrorEvent:
    """Sent to the client after output has started and the provider failed."""

    code: str = "stream_interrupted"


@dataclass(slots=True)
class _Ctx:
    key: ApiKeyRecord
    body: CompletionRequest
    request_id: str
    engine: RoutingEngine
    version: int | None
    prices: PriceTable | None
    reservation: Reservation
    outgoing: CompletionRequest
    event: Callable[..., UsageEvent]


def _trace(engine: RoutingEngine, attempts: tuple[Attempt, ...]) -> tuple[dict[str, Any], ...]:
    return tuple(
        {
            "provider": engine.adapter_name(a.provider),
            "provider_config_id": a.provider,
            "model": a.model,
            "retry_index": a.retry_index,
            "status": a.status.value,
            "error_class": a.error_class.value if a.error_class else None,
            "latency_ms": round(a.latency_ms, 3),
            "backoff_s": round(a.backoff_s, 3),
        }
        for a in attempts
    )


class ChatStream:
    """Async iterator over a committed stream. Finalization (settlement, usage record, slot release)
    runs exactly once however the stream ends: completion, provider failure, or client disconnect.
    Fallback is impossible here by design: the first chunk has already been produced."""

    def __init__(
        self, service: ChatService, ctx: _Ctx, start: StreamStart, stack: AsyncExitStack
    ) -> None:
        self._svc, self._ctx, self._start, self._stack = service, ctx, start, stack
        self._pending: StreamChunk | None = start.first
        self._chars = 0
        self._usage: Usage | None = None
        self._finish_reason: FinishReason | None = None
        self._error: ProviderError | None = None
        self._pending_error: StreamErrorEvent | None = None
        self._done = False
        self._finished = False
        self._began = time.perf_counter()
        self.final_usage: Usage | None = None

    def __aiter__(self) -> ChatStream:
        return self

    async def __anext__(self) -> StreamChunk | StreamErrorEvent:
        if self._pending_error is not None:
            event, self._pending_error = self._pending_error, None
            self._done = True
            return event
        if self._done:
            raise StopAsyncIteration
        try:
            if self._pending is not None:
                chunk, self._pending = self._pending, None
            else:
                if time.perf_counter() - self._began > self._svc.stream_max_s:
                    raise ProviderError(ErrorClass.TIMEOUT, "gateway", detail="stream max duration")
                chunk = await self._start.chunks.__anext__()
        except StopAsyncIteration:
            self._done = True
            await self._finish(None, disconnected=False)
            raise
        except ProviderError as exc:
            await self._finish(exc, disconnected=False)
            self._done = True
            return StreamErrorEvent()
        except Exception:
            await self._finish(
                ProviderError(ErrorClass.UNKNOWN, "gateway", detail="stream failure"),
                disconnected=False,
            )
            self._done = True
            return StreamErrorEvent()
        except BaseException:  # cancellation or generator exit: the client went away
            await asyncio.shield(self._finish(None, disconnected=True))
            raise
        self._chars += len(chunk.delta)
        if chunk.usage is not None:
            self._usage = chunk.usage
        if chunk.finish_reason is not None:
            self._finish_reason = chunk.finish_reason
        return chunk

    async def aclose(self) -> None:
        """Idempotent. Safe to call even if iteration never started."""
        await asyncio.shield(self._finish(None, disconnected=not self._done))

    async def _finish(self, error: ProviderError | None, *, disconnected: bool) -> None:
        if self._finished:
            return
        self._finished = True
        ctx, start, svc = self._ctx, self._start, self._svc
        try:
            estimated = self._usage is None
            usage = self._usage or Usage(
                input_tokens=estimate_input_tokens(ctx.body),
                output_tokens=math.ceil(self._chars / 4),
            )
            self.final_usage = usage
            won = Target(ctx.engine.adapter_name(start.target.provider), start.target.model)
            if error is not None:
                start.record_failure(error.error_class)
            cost = await svc.policy.settle(ctx.reservation, usage, won, ctx.prices)
            price = svc.policy.price_for(won, ctx.prices)
            extra_ms = (time.perf_counter() - self._began) * 1000
            last = start.attempts[-1]
            closed = replace(
                last,
                latency_ms=last.latency_ms + extra_ms,
                status=AttemptStatus.ERROR if error else AttemptStatus.SUCCESS,
                error_class=error.error_class if error else None,
            )
            attempts = (*start.attempts[:-1], closed)
            code: str | None
            if error is not None:
                status, code = UsageStatus.ERROR, "stream_interrupted"
            else:
                status, code = (
                    UsageStatus.SUCCESS,
                    ("client_disconnected" if disconnected else None),
                )
            await svc.record(
                ctx.event(
                    status,
                    provider=won.provider,
                    model=start.target.model,
                    error_code=code,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    cost_micros=cost,
                    cost_source="estimate" if price else "unpriced",
                    pricing_entry_id=price.entry_id if price else None,
                    usage_source="estimated" if estimated else "provider",
                    fallback_used=fallback_used(attempts),
                    attempts=attempts,
                    routing_policy_version=ctx.version,
                ),
                ctx.key,
                ctx.body,
            )
        finally:
            start.release()
            await self._stack.aclose()
            await start.chunks.aclose()


class ChatService:
    def __init__(
        self,
        *,
        routing: RoutingSource,
        policy: PolicyEngine,
        usage: UsageSink,
        pricing: PricingSource | None = None,
        limiter: ConcurrencyLimiter | None = None,
        workspace_max_concurrency: int | None = None,
        metrics: Metrics | None = None,
        stream_max_s: float = DEFAULT_STREAM_MAX_S,
    ) -> None:
        self._routing = routing
        self.policy = policy
        self._usage = usage
        self._pricing = pricing
        self._limiter = limiter or ConcurrencyLimiter()
        self._workspace_limit = workspace_max_concurrency
        self._metrics = metrics
        self.stream_max_s = stream_max_s

    async def record(self, ev: UsageEvent, key: ApiKeyRecord, body: CompletionRequest) -> None:
        try:
            await self._usage.record(ev)
        except Exception:  # noqa: BLE001 - accounting must not break the response
            logger.error("usage_record_failed request_id=%s", ev.request_id)
        provider_ms = sum(a.latency_ms for a in ev.attempts)
        if self._metrics is not None:
            self._metrics.observe(
                status=ev.status.value,
                provider=ev.provider,
                total_s=ev.latency_ms / 1000,
                overhead_s=(ev.latency_ms - provider_ms) / 1000,
                error_code=ev.error_code,
                fallback_used=ev.fallback_used,
                failed_attempt_classes=[
                    a.error_class.value
                    for a in ev.attempts
                    if a.status is AttemptStatus.ERROR and a.error_class is not None
                ],
            )
        logger.info(
            "request request_id=%s key_id=%s alias=%s status=%s provider=%s",
            ev.request_id,
            key.id,
            body.model,
            ev.status.value,
            ev.provider,
        )

    async def _begin(
        self, key: ApiKeyRecord, body: CompletionRequest, request_id: str, started: float | None
    ) -> _Ctx:
        started = started if started is not None else time.perf_counter()
        key_policy = key.policy()

        def event(status: UsageStatus, **kw: Any) -> UsageEvent:
            return UsageEvent(
                request_id=request_id,
                workspace_id=key.workspace_id,
                key_id=key.id,
                alias=body.model,
                status=status,
                created_at=datetime.now(UTC),
                latency_ms=(time.perf_counter() - started) * 1000,
                **kw,
            )

        engine = await self._routing.for_workspace(key.workspace_id)
        alias = engine.get_alias(body.model)
        if alias is None:
            raise AliasNotFoundError(body.model)
        version = engine.alias_version(body.model)
        # price lookups use the provider kind (e.g. groq), not the per-workspace config id
        priced = [Target(engine.adapter_name(t.provider), t.model) for t in alias.targets]
        prices = await self._pricing.for_workspace(key.workspace_id) if self._pricing else None

        try:
            reservation = await self.policy.authorize(key_policy, body, priced, prices)
        except PolicyViolation as violation:
            await self.record(event(UsageStatus.REJECTED, error_code=violation.code), key, body)
            raise

        outgoing = body
        capped = key_policy.budget is not None or key_policy.token_limits.max_output_tokens
        if body.max_tokens is None and capped:
            outgoing = body.model_copy(update={"max_tokens": reservation.max_output_tokens})
        return _Ctx(key, body, request_id, engine, version, prices, reservation, outgoing, event)

    def _slots(self, key: ApiKeyRecord) -> Any:
        return self._limiter.slots(
            [
                (f"key:{key.id}", key.max_concurrency),
                (f"ws:{key.workspace_id}", self._workspace_limit),
            ]
        )

    async def run(
        self,
        key: ApiKeyRecord,
        body: CompletionRequest,
        request_id: str,
        started: float | None = None,
    ) -> ChatOutcome:
        # `started` is the request arrival time (perf_counter), so totals include authentication
        # and validation; it defaults to now for callers that have no earlier timestamp.
        ctx = await self._begin(key, body, request_id, started)
        try:
            async with self._slots(key):
                result = await ctx.engine.execute(ctx.outgoing, request_id=request_id)
        except ConcurrencyExceededError:
            await self.policy.settle(ctx.reservation, None, None)
            limited = PolicyViolation("concurrency_limit_exceeded", 429, retry_after_s=1)
            await self.record(ctx.event(UsageStatus.REJECTED, error_code=limited.code), key, body)
            raise limited from None
        except RoutingError as failure:
            await self.policy.settle(ctx.reservation, None, None)
            await self.record(
                ctx.event(
                    UsageStatus.ERROR,
                    error_code=failure.error.error_class.value,
                    attempts=failure.attempts,
                    routing_policy_version=ctx.version,
                ),
                key,
                body,
            )
            raise
        except BaseException:
            await self.policy.settle(ctx.reservation, None, None)
            raise

        winner = result.attempts[-1]
        won = Target(ctx.engine.adapter_name(winner.provider), winner.model)
        cost = await self.policy.settle(ctx.reservation, result.response.usage, won, ctx.prices)
        price = self.policy.price_for(won, ctx.prices)
        resp = result.response
        ev = ctx.event(
            UsageStatus.SUCCESS,
            provider=resp.provider,
            model=winner.model,
            input_tokens=resp.usage.input_tokens,
            output_tokens=resp.usage.output_tokens,
            cost_micros=cost,
            cost_source="estimate" if price else "unpriced",
            pricing_entry_id=price.entry_id if price else None,
            fallback_used=result.fallback_used,
            attempts=result.attempts,
            routing_policy_version=ctx.version,
        )
        await self.record(ev, key, body)
        return ChatOutcome(
            request_id,
            resp,
            result,
            ctx.reservation,
            cost,
            ev.cost_source,
            ev.pricing_entry_id,
            ctx.version,
            ev.latency_ms,
            max(0.0, ev.latency_ms - sum(a.latency_ms for a in result.attempts)),
            _trace(ctx.engine, result.attempts),
        )

    async def run_stream(
        self,
        key: ApiKeyRecord,
        body: CompletionRequest,
        request_id: str,
        started: float | None = None,
    ) -> tuple[ChatStream, Reservation]:
        """Everything that can fail before output starts raises here as a normal error (proper HTTP
        status, fallback applied). On success the returned stream is committed."""
        ctx = await self._begin(key, body, request_id, started)
        stack = AsyncExitStack()
        try:
            await stack.enter_async_context(self._slots(key))
            start = await ctx.engine.open_stream(ctx.outgoing, request_id=request_id)
        except ConcurrencyExceededError:
            await stack.aclose()
            await self.policy.settle(ctx.reservation, None, None)
            limited = PolicyViolation("concurrency_limit_exceeded", 429, retry_after_s=1)
            await self.record(ctx.event(UsageStatus.REJECTED, error_code=limited.code), key, body)
            raise limited from None
        except RoutingError as failure:
            await stack.aclose()
            await self.policy.settle(ctx.reservation, None, None)
            await self.record(
                ctx.event(
                    UsageStatus.ERROR,
                    error_code=failure.error.error_class.value,
                    attempts=failure.attempts,
                    routing_policy_version=ctx.version,
                ),
                key,
                body,
            )
            raise
        except BaseException:
            await stack.aclose()
            await self.policy.settle(ctx.reservation, None, None)
            raise
        return ChatStream(self, ctx, start, stack), ctx.reservation
