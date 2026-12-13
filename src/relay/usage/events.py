"""Usage events. Metadata only: prompts and completions are never stored here."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from relay.routing.models import Attempt


class UsageStatus(StrEnum):
    SUCCESS = "success"
    ERROR = "error"
    REJECTED = "rejected"  # stopped by auth-after-key policy before any provider call


@dataclass(frozen=True, slots=True)
class UsageEvent:
    request_id: str
    workspace_id: str
    key_id: str
    alias: str
    status: UsageStatus
    created_at: datetime
    latency_ms: float
    provider: str | None = None
    model: str | None = None
    error_code: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cost_micros: int = 0
    cost_source: str = "estimate"  # costs are always estimates from operator-set prices
    fallback_used: bool = False
    attempts: tuple[Attempt, ...] = ()
    routing_policy_version: int | None = None
    pricing_entry_id: str | None = None
    usage_source: str = (
        "provider"  # "estimated" when a stream ended without provider-reported usage
    )


class UsageSink(Protocol):
    async def record(self, event: UsageEvent) -> None: ...


class InMemoryUsageSink:
    def __init__(self) -> None:
        self.events: list[UsageEvent] = []

    async def record(self, event: UsageEvent) -> None:
        self.events.append(event)
