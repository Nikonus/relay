"""Routing + fallback engine.

Rules (see build guide section 4):
- invalid requests, policy rejections and unknown errors are never retried or
  routed around;
- provider auth/permission failures fall back only if the policy allows it, and
  the same bad credential is never retried;
- rate limit / timeout / unavailable get bounded jittered retry, then fallback;
- every call is bounded by attempt count and one total deadline.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from typing import Any, Protocol

from relay.core.errors import RETRYABLE_CLASSES, ErrorClass, ProviderError
from relay.policy.concurrency import ConcurrencyLimiter
from relay.providers.base import ProviderAdapter
from relay.providers.types import CompletionRequest, CompletionResponse, StreamChunk
from relay.routing.breaker import BreakerRegistry
from relay.routing.models import (
    AliasNotFoundError,
    Attempt,
    AttemptStatus,
    ModelAlias,
    RoutingError,
    RoutingPolicy,
    RoutingResult,
    StreamStart,
)


class RoutingSource(Protocol):
    """Anything that yields the routing engine for a workspace."""

    async def for_workspace(self, workspace_id: str) -> RoutingEngine: ...


_AUTH_CLASSES = frozenset({ErrorClass.AUTHENTICATION, ErrorClass.PERMISSION})
GATEWAY = "gateway"


class RoutingEngine:
    def __init__(
        self,
        adapters: Mapping[str, ProviderAdapter],
        aliases: Mapping[str, ModelAlias],
        policy: RoutingPolicy,
        breakers: BreakerRegistry | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
        alias_policies: Mapping[str, RoutingPolicy] | None = None,
        alias_versions: Mapping[str, int] | None = None,
        limiter: ConcurrencyLimiter | None = None,
        provider_max_concurrency: int | None = None,
    ) -> None:
        self._limiter = limiter
        self._provider_limit = provider_max_concurrency
        self._alias_policies = dict(alias_policies or {})
        self._alias_versions = dict(alias_versions or {})
        self._adapters = dict(adapters)
        self._aliases = dict(aliases)
        self._policy = policy
        self._breakers = breakers or BreakerRegistry(clock=clock)
        self._clock = clock
        self._sleep = sleep
        self._rng = rng or random.Random()  # noqa: S311 - jitter only, not security
        self._validate_config()

    def _validate_config(self) -> None:
        for alias in self._aliases.values():
            for target in alias.targets:
                adapter = self._adapters.get(target.provider)
                if adapter is None:
                    raise ValueError(f"alias {alias.name!r}: unknown provider {target.provider!r}")
                if target.model not in {m.id for m in adapter.models()}:
                    raise ValueError(
                        f"alias {alias.name!r}: model {target.model!r} not served by "
                        f"{target.provider!r}"
                    )

    async def for_workspace(self, workspace_id: str) -> RoutingEngine:
        """Static engines serve every workspace; resolvers override this per tenant."""
        return self

    def alias_version(self, name: str) -> int | None:
        return self._alias_versions.get(name)

    def adapter_name(self, adapter_key: str) -> str:
        """Provider kind (e.g. "groq") for an adapter key; used for price lookups."""
        return self._adapters[adapter_key].name

    def get_alias(self, name: str) -> ModelAlias | None:
        return self._aliases.get(name)

    async def provider_status(self) -> list[dict[str, Any]]:
        """Redacted provider metadata for the admin API: no secrets, no raw errors."""
        out: list[dict[str, Any]] = []
        for name, adapter in sorted(self._adapters.items()):
            health = await adapter.health()
            out.append(
                {
                    "name": name,
                    "models": sorted(m.id for m in adapter.models()),
                    "health": health.state.value,
                    "health_error_class": health.error_class.value if health.error_class else None,
                    "circuit": self._breakers.get(name).state.value,
                }
            )
        return out

    def alias_names(self) -> list[str]:
        return sorted(self._aliases)

    def _backoff(self, retry_index: int, retry_after_s: float | None, p: RoutingPolicy) -> float:
        ceiling = min(p.backoff_cap_s, p.backoff_base_s * (2**retry_index))
        jitter = self._rng.uniform(0.0, ceiling)  # full jitter
        return max(jitter, retry_after_s or 0.0)

    async def execute(self, request: CompletionRequest, *, request_id: str) -> RoutingResult:
        result = await self._run(request, request_id, stream=False)
        assert isinstance(result, RoutingResult)  # noqa: S101
        return result

    async def open_stream(self, request: CompletionRequest, *, request_id: str) -> StreamStart:
        """Select a route and wait for its first chunk.

        Retry and fallback apply only until that first chunk arrives; once any output can have
        reached the client the stream is committed and failures are reported, never replayed."""
        result = await self._run(request, request_id, stream=True)
        assert isinstance(result, StreamStart)  # noqa: S101
        return result

    async def _run(
        self, request: CompletionRequest, request_id: str, *, stream: bool
    ) -> RoutingResult | StreamStart:
        alias = self._aliases.get(request.model)
        if alias is None:
            raise AliasNotFoundError(request.model)
        if stream and not any(self._adapters[t.provider].supports_streaming for t in alias.targets):
            raise RoutingError(
                ProviderError(
                    ErrorClass.INVALID_REQUEST,
                    GATEWAY,
                    provider_code="unsupported_parameter",
                    detail="no route for this model supports streaming",
                ),
                (),
            )

        policy = self._alias_policies.get(alias.name, self._policy)
        deadline = self._clock() + policy.total_deadline_s
        attempts: list[Attempt] = []
        last_error: ProviderError | None = None
        made = 0

        def fail(error: ProviderError) -> RoutingError:
            return RoutingError(error, tuple(attempts))

        for target in alias.targets:
            adapter = self._adapters[target.provider]
            breaker = self._breakers.get(target.provider)
            target_request = request.model_copy(update={"model": target.model})
            retry = 0
            if stream and not adapter.supports_streaming:
                attempts.append(
                    Attempt(
                        target.provider,
                        target.model,
                        0,
                        AttemptStatus.SKIPPED_CAPABILITY,
                        None,
                        0.0,
                    )
                )
                continue
            while True:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise fail(
                        ProviderError(
                            ErrorClass.TIMEOUT, GATEWAY, detail="request deadline exceeded"
                        )
                    )
                if made >= policy.max_attempts:
                    raise fail(last_error or self._no_provider())
                slot = f"provider:{target.provider}"
                held = self._limiter is not None and self._provider_limit is not None
                if (
                    held
                    and self._limiter is not None
                    and self._provider_limit is not None
                    and not self._limiter.try_acquire(slot, self._provider_limit)
                ):
                    attempts.append(
                        Attempt(
                            target.provider,
                            target.model,
                            retry,
                            AttemptStatus.SKIPPED_CONCURRENCY,
                            ErrorClass.RATE_LIMIT,
                            0.0,
                        )
                    )
                    last_error = ProviderError(
                        ErrorClass.RATE_LIMIT, GATEWAY, detail="provider concurrency limit"
                    )
                    break
                if not breaker.allow():
                    self._release(slot if held else None)
                    attempts.append(
                        Attempt(
                            target.provider,
                            target.model,
                            retry,
                            AttemptStatus.SKIPPED_CIRCUIT_OPEN,
                            None,
                            0.0,
                        )
                    )
                    break

                made += 1
                started = self._clock()
                timeout = min(policy.per_attempt_timeout_s, remaining)
                try:
                    if stream:
                        response: Any = await self._open(
                            adapter, target_request, request_id, timeout, slot if held else None
                        )
                    else:
                        response = await self._guarded(
                            slot if held else None,
                            adapter.complete(
                                target_request, request_id=request_id, timeout_s=timeout
                            ),
                        )
                except ProviderError as exc:
                    error = exc
                except Exception:  # noqa: BLE001
                    error = ProviderError(
                        ErrorClass.UNKNOWN, target.provider, detail="adapter failure"
                    )
                else:
                    breaker.record_success()
                    attempts.append(
                        Attempt(
                            target.provider,
                            target.model,
                            retry,
                            AttemptStatus.SUCCESS,
                            None,
                            (self._clock() - started) * 1000,
                        )
                    )
                    if stream:
                        first, chunks = response
                        slot_key = slot if held else None
                        return StreamStart(
                            first=first,
                            chunks=chunks,
                            attempts=tuple(attempts),
                            target=target,
                            release=lambda s=slot_key: self._release(s),  # type: ignore[misc]
                            record_failure=breaker.record_failure,
                        )
                    return RoutingResult(response, tuple(attempts))

                last_error = error
                breaker.record_failure(error.error_class)
                latency_ms = (self._clock() - started) * 1000
                action, wait = self._decide(error, retry, deadline - self._clock(), policy)
                attempts.append(
                    Attempt(
                        target.provider,
                        target.model,
                        retry,
                        AttemptStatus.ERROR,
                        error.error_class,
                        latency_ms,
                        wait,
                    )
                )
                if action == "raise":
                    raise fail(error)
                if action == "next":
                    break
                await self._sleep(wait)
                retry += 1

        raise fail(last_error or self._no_provider())

    async def _open(
        self,
        adapter: ProviderAdapter,
        request: CompletionRequest,
        request_id: str,
        timeout_s: float,
        slot: str | None,
    ) -> tuple[StreamChunk, AsyncGenerator[StreamChunk, None]]:
        """Start a stream and fetch its first chunk. The provider slot stays held on success."""
        chunks = adapter.stream(request, request_id=request_id, timeout_s=timeout_s)
        try:
            first = await chunks.__anext__()
        except StopAsyncIteration:
            self._release(slot)
            raise ProviderError(
                ErrorClass.UNAVAILABLE, adapter.name, detail="empty stream"
            ) from None
        except BaseException:
            self._release(slot)
            await chunks.aclose()
            raise
        return first, chunks

    def _release(self, slot: str | None) -> None:
        if slot is not None and self._limiter is not None:
            self._limiter.release(slot)

    async def _guarded(
        self, slot: str | None, call: Awaitable[CompletionResponse]
    ) -> CompletionResponse:
        try:
            return await call
        finally:
            self._release(slot)

    def _decide(
        self, error: ProviderError, retry: int, remaining: float, policy: RoutingPolicy
    ) -> tuple[str, float]:
        """Return ("raise" | "next" | "retry", backoff_seconds)."""
        cls = error.error_class
        if cls in _AUTH_CLASSES:
            return ("next", 0.0) if policy.fallback_on_auth_failure else ("raise", 0.0)
        if cls not in RETRYABLE_CLASSES:
            return "raise", 0.0
        if retry >= policy.max_retries_per_target:
            return "next", 0.0
        wait = self._backoff(retry, error.retry_after_s, policy)
        if wait >= remaining:
            return "next", 0.0
        return "retry", wait

    @staticmethod
    def _no_provider() -> ProviderError:
        return ProviderError(ErrorClass.UNAVAILABLE, GATEWAY, detail="no provider available")
