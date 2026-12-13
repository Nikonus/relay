"""Routing configuration and result types."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
from enum import StrEnum

from relay.core.errors import ErrorClass, ProviderError
from relay.providers.types import CompletionResponse, StreamChunk


@dataclass(frozen=True, slots=True)
class Target:
    provider: str
    model: str


@dataclass(frozen=True, slots=True)
class ModelAlias:
    """Public alias. `targets` is the priority-ordered fallback chain."""

    name: str
    targets: tuple[Target, ...]

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("alias name must not be empty")
        if not self.targets:
            raise ValueError(f"alias {self.name!r} needs at least one target")


@dataclass(frozen=True, slots=True)
class RoutingPolicy:
    max_attempts: int = 3
    max_retries_per_target: int = 1
    total_deadline_s: float = 30.0
    per_attempt_timeout_s: float = 10.0
    backoff_base_s: float = 0.2
    backoff_cap_s: float = 2.0
    # Provider auth/permission failures fall back only when explicitly allowed.
    fallback_on_auth_failure: bool = False

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.max_retries_per_target < 0:
            raise ValueError("max_retries_per_target must be >= 0")
        if self.total_deadline_s <= 0 or self.per_attempt_timeout_s <= 0:
            raise ValueError("deadlines must be positive")
        if self.backoff_base_s < 0 or self.backoff_cap_s < self.backoff_base_s:
            raise ValueError("invalid backoff bounds")


class AttemptStatus(StrEnum):
    SUCCESS = "success"
    ERROR = "error"
    SKIPPED_CIRCUIT_OPEN = "skipped_circuit_open"
    SKIPPED_CONCURRENCY = "skipped_concurrency"
    SKIPPED_CAPABILITY = "skipped_capability"


SKIPPED_STATUSES = frozenset(
    {
        AttemptStatus.SKIPPED_CIRCUIT_OPEN,
        AttemptStatus.SKIPPED_CONCURRENCY,
        AttemptStatus.SKIPPED_CAPABILITY,
    }
)


@dataclass(frozen=True, slots=True)
class Attempt:
    provider: str
    model: str
    retry_index: int
    status: AttemptStatus
    error_class: ErrorClass | None
    latency_ms: float
    backoff_s: float = 0.0


def fallback_used(attempts: tuple[Attempt, ...]) -> bool:
    """True when more than one distinct route was actually tried (skipped routes do not count)."""
    return len({(a.provider, a.model) for a in attempts if a.status not in SKIPPED_STATUSES}) > 1


@dataclass(frozen=True, slots=True)
class RoutingResult:
    response: CompletionResponse
    attempts: tuple[Attempt, ...]

    @property
    def fallback_used(self) -> bool:
        return fallback_used(self.attempts)


@dataclass(frozen=True, slots=True)
class StreamStart:
    """A stream whose first chunk has arrived. After this point fallback is no longer possible."""

    first: StreamChunk
    chunks: AsyncGenerator[StreamChunk, None]
    attempts: tuple[Attempt, ...]
    target: Target
    release: Callable[[], None]  # frees the provider concurrency slot; call exactly once
    record_failure: Callable[[ErrorClass], None]  # mid-stream failure feeds the circuit breaker


class AliasNotFoundError(LookupError):
    def __init__(self, alias: str) -> None:
        super().__init__("unknown model alias")
        self.alias = alias


class RoutingError(Exception):
    """Terminal routing failure with the full attempt trail for audit/usage."""

    def __init__(self, error: ProviderError, attempts: tuple[Attempt, ...]) -> None:
        super().__init__(str(error))
        self.error = error
        self.attempts = attempts
