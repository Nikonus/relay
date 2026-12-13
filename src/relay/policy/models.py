"""Policy configuration types. Money is integer micro-USD (1e-6 USD) to avoid float drift."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from relay.routing.models import Target

TOKENS_PER_MILLION = 1_000_000


class EnforcementMode(StrEnum):
    HARD = "hard"  # reject when the ceiling would be exceeded
    SOFT = "soft"  # record usage, never reject


class BudgetPeriod(StrEnum):
    DAILY = "daily"
    MONTHLY = "monthly"


@dataclass(frozen=True, slots=True)
class RateLimitPolicy:
    requests: int
    window_s: int

    def __post_init__(self) -> None:
        if self.requests < 1 or self.window_s < 1:
            raise ValueError("rate limit values must be >= 1")


@dataclass(frozen=True, slots=True)
class TokenLimits:
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None

    def __post_init__(self) -> None:
        for value in (self.max_input_tokens, self.max_output_tokens):
            if value is not None and value < 1:
                raise ValueError("token limits must be >= 1")


@dataclass(frozen=True, slots=True)
class BudgetPolicy:
    ceiling_micros: int
    period: BudgetPeriod = BudgetPeriod.MONTHLY
    mode: EnforcementMode = EnforcementMode.HARD

    def __post_init__(self) -> None:
        if self.ceiling_micros < 0:
            raise ValueError("budget ceiling must be >= 0")


@dataclass(frozen=True, slots=True)
class KeyPolicy:
    """Effective policy for one gateway API key. Always loaded server-side."""

    key_id: str
    workspace_id: str
    allowed_aliases: frozenset[str] | None = None  # None = every alias
    rate_limit: RateLimitPolicy | None = None
    token_limits: TokenLimits = field(default_factory=TokenLimits)
    budget: BudgetPolicy | None = None


@dataclass(frozen=True, slots=True)
class ModelPrice:
    input_micros_per_mtok: int
    output_micros_per_mtok: int
    entry_id: str | None = None  # catalog provenance
    version: int | None = None
    source_url: str | None = None


@dataclass(frozen=True, slots=True)
class PriceTable:
    """Operator-supplied prices keyed by "provider/model". Costs are ESTIMATES."""

    prices: Mapping[str, ModelPrice] = field(default_factory=dict)

    def find(self, target: Target) -> ModelPrice | None:
        return self.prices.get(f"{target.provider}/{target.model}")

    def cost_micros(self, target: Target, input_tokens: int, output_tokens: int) -> int:
        price = self.prices.get(f"{target.provider}/{target.model}")
        if price is None:
            return 0
        raw = (
            input_tokens * price.input_micros_per_mtok
            + output_tokens * price.output_micros_per_mtok
        )
        return math.ceil(raw / TOKENS_PER_MILLION)

    def worst_case_micros(
        self, targets: tuple[Target, ...] | list[Target], input_tokens: int, output_tokens: int
    ) -> int:
        return max((self.cost_micros(t, input_tokens, output_tokens) for t in targets), default=0)
