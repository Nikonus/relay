"""Deterministic mock adapter for tests and demo mode (no network, no cost)."""

from __future__ import annotations

from collections import deque
from collections.abc import AsyncIterator, Iterable, Sequence

from relay.core.errors import ErrorClass, ProviderError
from relay.providers.base import ProviderAdapter
from relay.providers.types import (
    CompletionRequest,
    CompletionResponse,
    FinishReason,
    HealthState,
    HealthStatus,
    ModelInfo,
    Role,
    StreamChunk,
    Usage,
)


class MockAdapter(ProviderAdapter):
    """Echoes the last user message. Failures are scripted per call.

    `script` is consumed one entry per call: a ProviderError is raised, None means
    succeed. Once the script is empty every call succeeds.
    """

    supports_streaming = True

    def __init__(
        self,
        models: Sequence[str] = ("mock-small", "mock-large"),
        script: Iterable[ProviderError | None] = (),
        name: str = "mock",
    ) -> None:
        self.name = name
        self._models = tuple(models)
        self._script: deque[ProviderError | None] = deque(script)
        self.calls: list[str] = []
        self.models_called: list[str] = []
        self.timeouts: list[float] = []
        self.healthy = True
        # streaming test hooks
        self.fail_stream_after: int | None = None  # raise after N chunks (mid-stream failure)
        self.fail_stream_error: ProviderError | None = None
        self.omit_stream_usage = False

    def enqueue(self, *outcomes: ProviderError | None) -> None:
        self._script.extend(outcomes)

    def models(self) -> list[ModelInfo]:
        return [ModelInfo(id=m, provider=self.name) for m in self._models]

    async def health(self) -> HealthStatus:
        if self.healthy:
            return HealthStatus(state=HealthState.HEALTHY, latency_ms=0.0)
        return HealthStatus(state=HealthState.UNHEALTHY)

    async def _stream(
        self, request: CompletionRequest, *, request_id: str, timeout_s: float
    ) -> AsyncIterator[StreamChunk]:
        self.calls.append(request_id)
        self.models_called.append(request.model)
        self.timeouts.append(timeout_s)
        if self._script:
            outcome = self._script.popleft()
            if outcome is not None:
                raise outcome
        last_user = next((m.content for m in reversed(request.messages) if m.role is Role.USER), "")
        words = f"mock:{last_user}".split()
        finish = FinishReason.STOP
        if request.max_tokens is not None and len(words) > request.max_tokens:
            words = words[: request.max_tokens]
            finish = FinishReason.LENGTH
        for i, word in enumerate(words):
            if self.fail_stream_after is not None and i >= self.fail_stream_after:
                raise self.fail_stream_error or ProviderError(ErrorClass.UNAVAILABLE, self.name)
            yield StreamChunk(delta=word if i == 0 else f" {word}")
        usage = (
            None
            if self.omit_stream_usage
            else Usage(
                input_tokens=sum(len(m.content.split()) for m in request.messages),
                output_tokens=len(words),
            )
        )
        yield StreamChunk(finish_reason=finish, usage=usage)

    async def _complete(
        self, request: CompletionRequest, *, request_id: str, timeout_s: float
    ) -> CompletionResponse:
        self.calls.append(request_id)
        self.models_called.append(request.model)
        self.timeouts.append(timeout_s)
        if self._script:
            outcome = self._script.popleft()
            if outcome is not None:
                raise outcome

        last_user = next((m.content for m in reversed(request.messages) if m.role is Role.USER), "")
        words = f"mock:{last_user}".split()
        finish = FinishReason.STOP
        if request.max_tokens is not None and len(words) > request.max_tokens:
            words = words[: request.max_tokens]
            finish = FinishReason.LENGTH

        usage = Usage(
            input_tokens=sum(len(m.content.split()) for m in request.messages),
            output_tokens=len(words),
        )
        return CompletionResponse(
            request_id=request_id,
            provider=self.name,
            model=request.model,
            output=" ".join(words),
            finish_reason=finish,
            usage=usage,
        )
