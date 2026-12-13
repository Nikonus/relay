"""Policy engine: allowed aliases, token limits, rate limits and budgets.

All inputs that decide a limit (KeyPolicy, prices) come from the server. Nothing
here trusts caller-supplied identity, plan or budget values.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from relay.policy.counters import CounterStore, CounterStoreError, InMemoryCounterStore
from relay.policy.ledger import BudgetLedger, LedgerError
from relay.policy.models import BudgetPeriod, EnforcementMode, KeyPolicy, ModelPrice, PriceTable
from relay.providers.types import CompletionRequest, Usage
from relay.routing.models import Target

DEFAULT_MAX_OUTPUT_TOKENS = 1024
_MESSAGE_OVERHEAD_TOKENS = 4


class PolicyViolation(Exception):
    """A request rejected before any provider is called. Maps to a documented HTTP error."""

    def __init__(self, code: str, http_status: int, *, retry_after_s: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status
        self.retry_after_s = retry_after_s


@dataclass(frozen=True, slots=True)
class Reservation:
    workspace_id: str
    key_id: str
    period_id: str | None
    reserved_micros: int
    max_output_tokens: int
    rate_limit: int | None = None
    rate_remaining: int | None = None
    rate_reset_s: int | None = None


def estimate_input_tokens(request: CompletionRequest) -> int:
    """Conservative ~4 chars/token estimate. Real usage is reconciled from the provider."""
    return sum(math.ceil(len(m.content) / 4) + _MESSAGE_OVERHEAD_TOKENS for m in request.messages)


def period_id(period: BudgetPeriod, now: datetime) -> str:
    return now.strftime("%Y-%m") if period is BudgetPeriod.MONTHLY else now.strftime("%Y-%m-%d")


class PolicyEngine:
    def __init__(
        self,
        counters: CounterStore,
        ledger: BudgetLedger,
        prices: PriceTable | None = None,
        *,
        fail_closed: bool = True,
        fallback_counters: CounterStore | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        default_max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
    ) -> None:
        self._counters = counters
        self._ledger = ledger
        self._prices = prices or PriceTable()
        self._fail_closed = fail_closed
        self._fallback = fallback_counters or InMemoryCounterStore()
        self._now = now
        self._default_max_output = default_max_output_tokens

    def price_for(self, target: Target, prices: PriceTable | None = None) -> ModelPrice | None:
        return (prices or self._prices).find(target)

    async def authorize(
        self,
        policy: KeyPolicy,
        request: CompletionRequest,
        targets: Sequence[Target],
        prices: PriceTable | None = None,
    ) -> Reservation:
        # 1. cheap local checks
        if policy.allowed_aliases is not None and request.model not in policy.allowed_aliases:
            raise PolicyViolation("model_not_allowed", 403)

        input_tokens = estimate_input_tokens(request)
        limits = policy.token_limits
        if limits.max_input_tokens is not None and input_tokens > limits.max_input_tokens:
            raise PolicyViolation("input_tokens_exceed_limit", 400)
        if (
            limits.max_output_tokens is not None
            and request.max_tokens is not None
            and request.max_tokens > limits.max_output_tokens
        ):
            raise PolicyViolation("max_tokens_exceeds_limit", 400)
        max_output = request.max_tokens or limits.max_output_tokens or self._default_max_output

        # 2. rate limit
        rate_limit = rate_remaining = rate_reset = None
        if policy.rate_limit is not None:
            window = policy.rate_limit.window_s
            key = f"{policy.workspace_id}:{policy.key_id}:{window}"
            result = await self._incr(key, window)
            rate_limit = policy.rate_limit.requests
            rate_remaining = max(0, rate_limit - result.count)
            rate_reset = result.reset_in_s
            if result.count > rate_limit:
                raise PolicyViolation("rate_limit_exceeded", 429, retry_after_s=result.reset_in_s)

        # 3. budget reservation (worst-case cost, settled after the call)
        pid: str | None = None
        reserved = 0
        if policy.budget is not None:
            pid = period_id(policy.budget.period, self._now())
            reserved = (prices or self._prices).worst_case_micros(
                list(targets), input_tokens, max_output
            )
            hard = policy.budget.mode is EnforcementMode.HARD
            try:
                ok = await self._ledger.reserve(
                    policy.workspace_id,
                    policy.key_id,
                    pid,
                    reserved,
                    policy.budget.ceiling_micros if hard else None,
                )
            except LedgerError:
                raise PolicyViolation("policy_unavailable", 503) from None
            if not ok:
                raise PolicyViolation("budget_exhausted", 402)

        return Reservation(
            policy.workspace_id,
            policy.key_id,
            pid,
            reserved,
            max_output,
            rate_limit,
            rate_remaining,
            rate_reset,
        )

    async def settle(
        self,
        reservation: Reservation,
        usage: Usage | None,
        target: Target | None,
        prices: PriceTable | None = None,
    ) -> int:
        """Replace the reservation with the estimated actual cost. Failed calls cost 0."""
        actual = 0
        if usage is not None and target is not None:
            actual = (prices or self._prices).cost_micros(
                target, usage.input_tokens, usage.output_tokens
            )
        if reservation.period_id is not None:
            try:
                await self._ledger.settle(
                    reservation.workspace_id,
                    reservation.key_id,
                    reservation.period_id,
                    reservation.reserved_micros,
                    actual,
                )
            except LedgerError:
                # Reservation stays held (over-counts); never under-counts spend.
                return actual
        return actual

    async def _incr(self, key: str, window_s: int):  # type: ignore[no-untyped-def]
        try:
            return await self._counters.incr(key, window_s)
        except CounterStoreError:
            if self._fail_closed:
                raise PolicyViolation("policy_unavailable", 503) from None
            return await self._fallback.incr(key, window_s)
