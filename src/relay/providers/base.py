"""Provider adapter contract. The gateway core depends only on this module."""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, AsyncIterator
from typing import ClassVar

from relay.core.errors import ErrorClass, ProviderError
from relay.providers.types import (
    CompletionRequest,
    CompletionResponse,
    HealthStatus,
    ModelInfo,
    StreamChunk,
)


class ProviderAdapter(ABC):
    name: str
    supports_streaming: ClassVar[bool] = False

    @abstractmethod
    def models(self) -> list[ModelInfo]:
        """Models this adapter instance is configured to serve."""

    @abstractmethod
    async def health(self) -> HealthStatus:
        """Cheap liveness/credential check. Must never raise."""

    @abstractmethod
    async def _complete(
        self, request: CompletionRequest, *, request_id: str, timeout_s: float
    ) -> CompletionResponse:
        """Perform the provider call. Raise ProviderError for every failure."""

    def validate_request(self, request: CompletionRequest) -> None:
        if request.stream and not self.supports_streaming:
            raise ProviderError(
                ErrorClass.INVALID_REQUEST,
                self.name,
                provider_code="unsupported_parameter",
                detail="streaming is not supported",
            )
        if request.model not in {m.id for m in self.models()}:
            raise ProviderError(
                ErrorClass.INVALID_REQUEST,
                self.name,
                provider_code="model_not_enabled",
                detail="model is not enabled for this provider",
            )

    async def _stream(
        self, request: CompletionRequest, *, request_id: str, timeout_s: float
    ) -> AsyncIterator[StreamChunk]:
        """Yield chunks; raise ProviderError for every failure, including mid-stream ones."""
        raise ProviderError(
            ErrorClass.INVALID_REQUEST,
            self.name,
            provider_code="unsupported_parameter",
            detail="streaming is not supported",
        )
        yield StreamChunk()  # pragma: no cover - makes this an async generator

    async def stream(
        self, request: CompletionRequest, *, request_id: str, timeout_s: float
    ) -> AsyncGenerator[StreamChunk, None]:
        if timeout_s <= 0:
            raise ProviderError(ErrorClass.TIMEOUT, self.name, detail="deadline exhausted")
        self.validate_request(request)
        async for chunk in self._stream(request, request_id=request_id, timeout_s=timeout_s):
            yield chunk

    async def complete(
        self, request: CompletionRequest, *, request_id: str, timeout_s: float
    ) -> CompletionResponse:
        """Validate, call the provider and stamp measured latency."""
        if timeout_s <= 0:
            raise ProviderError(ErrorClass.TIMEOUT, self.name, detail="deadline exhausted")
        self.validate_request(request)
        if request.stream:
            raise ProviderError(
                ErrorClass.INVALID_REQUEST,
                self.name,
                provider_code="unsupported_parameter",
                detail="streaming requests must use stream()",
            )
        started = time.perf_counter()
        response = await self._complete(request, request_id=request_id, timeout_s=timeout_s)
        elapsed_ms = (time.perf_counter() - started) * 1000
        return response.model_copy(update={"latency_ms": elapsed_ms})
