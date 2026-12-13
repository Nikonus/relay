"""Shared adapter for OpenAI-compatible chat-completion APIs (Groq, OpenRouter, ...)."""

from __future__ import annotations

import json
import math
import time
from collections.abc import AsyncIterator, Sequence
from typing import Any

import httpx
from pydantic import SecretStr, ValidationError

from relay.core.errors import ErrorClass, ProviderError
from relay.providers.base import ProviderAdapter
from relay.providers.types import (
    CompletionRequest,
    CompletionResponse,
    FinishReason,
    HealthState,
    HealthStatus,
    ModelInfo,
    StreamChunk,
    Usage,
)

MAX_RETRY_AFTER_S = 60.0
HEALTH_TIMEOUT_S = 5.0
_POLICY_TOKENS = ("content_filter", "content_policy", "policy_violation")
_FINISH_MAP = {
    "stop": FinishReason.STOP,
    "length": FinishReason.LENGTH,
    "content_filter": FinishReason.CONTENT_FILTER,
}


def parse_retry_after(value: str | None) -> float | None:
    """Seconds form only; HTTP-date form is ignored. Capped to bound waiting."""
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return min(seconds, MAX_RETRY_AFTER_S)


def _provider_code(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return None
    code = error.get("code") or error.get("type")
    return code[:64] if isinstance(code, str) else None


def classify_status(status: int, code: str | None) -> ErrorClass:
    if code and any(token in code for token in _POLICY_TOKENS):
        return ErrorClass.POLICY_REJECTION
    if status == 401:
        return ErrorClass.AUTHENTICATION
    if status == 403:
        return ErrorClass.PERMISSION
    if status == 408:
        return ErrorClass.TIMEOUT
    if status == 429:
        return ErrorClass.RATE_LIMIT
    if status in (400, 404, 413, 422):
        return ErrorClass.INVALID_REQUEST
    if status >= 500:
        return ErrorClass.UNAVAILABLE
    return ErrorClass.UNKNOWN


class OpenAICompatAdapter(ProviderAdapter):
    name = "openai-compatible"
    supports_streaming = True
    default_base_url: str = ""
    max_tokens_field = "max_tokens"
    health_path = "models"

    def __init__(
        self,
        api_key: SecretStr,
        *,
        allowed_models: Sequence[str],
        base_url: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key
        self._allowed_models = tuple(allowed_models)
        self._base_url = (base_url or self.default_base_url).rstrip("/")
        self._client = client or httpx.AsyncClient()

    async def aclose(self) -> None:
        await self._client.aclose()

    def models(self) -> list[ModelInfo]:
        return [ModelInfo(id=m, provider=self.name) for m in self._allowed_models]

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key.get_secret_value()}"}

    def _error_from_response(self, response: httpx.Response) -> ProviderError:
        code = _provider_code(response)
        return ProviderError(
            classify_status(response.status_code, code),
            self.name,
            status_code=response.status_code,
            retry_after_s=parse_retry_after(response.headers.get("retry-after")),
            provider_code=code,
        )

    async def _complete(
        self, request: CompletionRequest, *, request_id: str, timeout_s: float
    ) -> CompletionResponse:
        payload = self._payload(request, stream=False)

        try:
            response = await self._client.post(
                f"{self._base_url}/chat/completions",
                json=payload,
                headers=self._headers(),
                timeout=timeout_s,
            )
        except httpx.TimeoutException:
            raise ProviderError(ErrorClass.TIMEOUT, self.name) from None
        except httpx.TransportError:
            raise ProviderError(ErrorClass.UNAVAILABLE, self.name) from None

        if response.status_code != 200:
            raise self._error_from_response(response)
        return self._parse(response, request, request_id)

    def _payload(self, request: CompletionRequest, *, stream: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": request.model,
            "messages": [{"role": m.role.value, "content": m.content} for m in request.messages],
            "stream": stream,
        }
        if stream:
            payload["stream_options"] = {"include_usage": True}
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.max_tokens is not None:
            payload[self.max_tokens_field] = request.max_tokens
        return payload

    async def _stream(
        self, request: CompletionRequest, *, request_id: str, timeout_s: float
    ) -> AsyncIterator[StreamChunk]:
        finish: FinishReason | None = None
        usage: Usage | None = None
        done = False
        try:
            async with self._client.stream(
                "POST",
                f"{self._base_url}/chat/completions",
                json=self._payload(request, stream=True),
                headers=self._headers(),
                timeout=timeout_s,
            ) as response:
                if response.status_code != 200:
                    await response.aread()
                    raise self._error_from_response(response)
                async for line in response.aiter_lines():
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue  # comments, blank keep-alives, event names
                    data = line[5:].strip()
                    if data == "[DONE]":
                        done = True
                        break
                    try:
                        obj = json.loads(data)
                        if isinstance(obj, dict) and "error" in obj:
                            raise ProviderError(
                                ErrorClass.UNAVAILABLE, self.name, detail="provider stream error"
                            )
                        choices = obj.get("choices") or []
                        delta = ""
                        if choices:
                            delta = (choices[0].get("delta") or {}).get("content") or ""
                            raw_finish = choices[0].get("finish_reason")
                            if raw_finish:
                                finish = _FINISH_MAP.get(raw_finish, FinishReason.OTHER)
                        reported = obj.get("usage") or (obj.get("x_groq") or {}).get("usage")
                        if isinstance(reported, dict):
                            usage = Usage(
                                input_tokens=reported["prompt_tokens"],
                                output_tokens=reported["completion_tokens"],
                            )
                    except ProviderError:
                        raise
                    except (
                        KeyError,
                        IndexError,
                        TypeError,
                        ValueError,
                        AttributeError,
                        ValidationError,
                    ):
                        raise ProviderError(
                            ErrorClass.UNKNOWN, self.name, detail="malformed provider stream"
                        ) from None
                    if delta:
                        yield StreamChunk(delta=delta)
        except httpx.TimeoutException:
            raise ProviderError(ErrorClass.TIMEOUT, self.name) from None
        except httpx.TransportError:
            raise ProviderError(ErrorClass.UNAVAILABLE, self.name) from None
        if not done and finish is None:
            raise ProviderError(
                ErrorClass.UNAVAILABLE, self.name, detail="stream ended unexpectedly"
            )
        yield StreamChunk(finish_reason=finish or FinishReason.STOP, usage=usage)

    def _parse(
        self, response: httpx.Response, request: CompletionRequest, request_id: str
    ) -> CompletionResponse:
        try:
            data = response.json()
            choice = data["choices"][0]
            output = choice["message"]["content"] or ""
            usage = Usage(
                input_tokens=data["usage"]["prompt_tokens"],
                output_tokens=data["usage"]["completion_tokens"],
            )
            return CompletionResponse(
                request_id=request_id,
                provider=self.name,
                model=str(data.get("model") or request.model),
                output=output,
                finish_reason=_FINISH_MAP.get(choice.get("finish_reason"), FinishReason.OTHER),
                usage=usage,
            )
        except (KeyError, IndexError, TypeError, ValueError, ValidationError):
            raise ProviderError(
                ErrorClass.UNKNOWN, self.name, detail="malformed provider response"
            ) from None

    async def health(self) -> HealthStatus:
        started = time.perf_counter()
        try:
            response = await self._client.get(
                f"{self._base_url}/{self.health_path}",
                headers=self._headers(),
                timeout=HEALTH_TIMEOUT_S,
            )
        except httpx.TimeoutException:
            return HealthStatus(state=HealthState.UNHEALTHY, error_class=ErrorClass.TIMEOUT)
        except httpx.TransportError:
            return HealthStatus(state=HealthState.UNHEALTHY, error_class=ErrorClass.UNAVAILABLE)
        latency = (time.perf_counter() - started) * 1000
        if response.status_code == 200:
            return HealthStatus(state=HealthState.HEALTHY, latency_ms=latency)
        return HealthStatus(
            state=HealthState.UNHEALTHY,
            latency_ms=latency,
            error_class=classify_status(response.status_code, _provider_code(response)),
        )
