"""Normalized, provider-independent request/response models."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from relay.core.errors import ErrorClass


class Role(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"


class FinishReason(StrEnum):
    STOP = "stop"
    LENGTH = "length"
    CONTENT_FILTER = "content_filter"
    OTHER = "other"


class HealthState(StrEnum):
    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"


class _Strict(BaseModel):
    # extra="forbid": unsupported parameters are rejected, never silently dropped.
    model_config = ConfigDict(extra="forbid", frozen=True)


class Message(_Strict):
    role: Role
    content: str = Field(min_length=1, max_length=100_000)


class StreamOptions(_Strict):
    include_usage: bool = False


class CompletionRequest(_Strict):
    @model_validator(mode="after")
    def _stream_options_need_stream(self) -> CompletionRequest:
        return _check_stream_options(self)

    model: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:/-]+$")
    messages: list[Message] = Field(min_length=1, max_length=256)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1, le=32_768)
    stream: bool = False
    stream_options: StreamOptions | None = None


def _check_stream_options(request: CompletionRequest) -> CompletionRequest:
    if request.stream_options is not None and not request.stream:
        raise ValueError("stream_options requires stream=true")
    return request


class Usage(_Strict):
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class CompletionResponse(_Strict):
    request_id: str
    provider: str
    model: str
    output: str
    finish_reason: FinishReason
    usage: Usage
    latency_ms: float = Field(default=0.0, ge=0.0)


@dataclass(frozen=True, slots=True)
class StreamChunk:
    """One increment of a streamed completion. The final chunk carries finish_reason and, when the
    provider reports it, confirmed usage."""

    delta: str = ""
    finish_reason: FinishReason | None = None
    usage: Usage | None = None


class ModelInfo(_Strict):
    id: str
    provider: str


class HealthStatus(_Strict):
    state: HealthState
    latency_ms: float | None = None
    error_class: ErrorClass | None = None
