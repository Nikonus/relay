import asyncio
from datetime import UTC, datetime

import fakeredis
import pytest

from relay.policy.counters import (
    CounterResult,
    CounterStoreError,
    InMemoryCounterStore,
    RedisCounterStore,
)
from relay.policy.engine import PolicyEngine, PolicyViolation, estimate_input_tokens, period_id
from relay.policy.ledger import InMemoryBudgetLedger, LedgerError
from relay.policy.models import (
    BudgetPeriod,
    BudgetPolicy,
    EnforcementMode,
    KeyPolicy,
    ModelPrice,
    PriceTable,
    RateLimitPolicy,
    TokenLimits,
)
from relay.providers.types import CompletionRequest, Usage
from relay.routing.models import Target

TARGET = Target("groq", "m1")
TARGETS = [TARGET, Target("mock", "m2")]


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def req(content: str = "hello world", model: str = "smart", **kw: object) -> CompletionRequest:
    return CompletionRequest.model_validate(
        {"model": model, "messages": [{"role": "user", "content": content}], **kw}
    )


def engine(
    clock: Clock | None = None, prices: PriceTable | None = None, **kw: object
) -> PolicyEngine:
    clock = clock or Clock()
    return PolicyEngine(
        kw.pop("counters", InMemoryCounterStore(clock)),  # type: ignore[arg-type]
        kw.pop("ledger", InMemoryBudgetLedger()),  # type: ignore[arg-type]
        prices,
        **kw,  # type: ignore[arg-type]
    )


def kp(**kw: object) -> KeyPolicy:
    return KeyPolicy(key_id="k1", workspace_id="w1", **kw)  # type: ignore[arg-type]


# ---- allow-list & token limits -------------------------------------------------


async def test_allowed_alias_enforced() -> None:
    with pytest.raises(PolicyViolation) as exc:
        await engine().authorize(kp(allowed_aliases=frozenset({"other"})), req(), TARGETS)
    assert (exc.value.code, exc.value.http_status) == ("model_not_allowed", 403)


async def test_none_allow_list_allows_everything() -> None:
    res = await engine().authorize(kp(), req(), TARGETS)
    assert res.key_id == "k1"


async def test_input_token_limit() -> None:
    policy = kp(token_limits=TokenLimits(max_input_tokens=5))
    with pytest.raises(PolicyViolation) as exc:
        await engine().authorize(policy, req("x" * 400), TARGETS)
    assert exc.value.code == "input_tokens_exceed_limit"
    assert exc.value.http_status == 400


async def test_output_token_limit_rejects_oversized_request() -> None:
    policy = kp(token_limits=TokenLimits(max_output_tokens=100))
    with pytest.raises(PolicyViolation) as exc:
        await engine().authorize(policy, req(max_tokens=101), TARGETS)
    assert exc.value.code == "max_tokens_exceeds_limit"


async def test_effective_max_output_tokens() -> None:
    e = engine()
    assert (await e.authorize(kp(), req(max_tokens=50), TARGETS)).max_output_tokens == 50
    limited = kp(token_limits=TokenLimits(max_output_tokens=200))
    assert (await e.authorize(limited, req(), TARGETS)).max_output_tokens == 200
    assert (await e.authorize(kp(), req(), TARGETS)).max_output_tokens == 1024


def test_estimate_input_tokens() -> None:
    assert estimate_input_tokens(req("a" * 8)) == 2 + 4


# ---- rate limits --------------------------------------------------------------


async def test_rate_limit_boundary_and_retry_after() -> None:
    e = engine()
    policy = kp(rate_limit=RateLimitPolicy(requests=3, window_s=60))
    for expected_remaining in (2, 1, 0):
        res = await e.authorize(policy, req(), TARGETS)
        assert res.rate_remaining == expected_remaining
    with pytest.raises(PolicyViolation) as exc:
        await e.authorize(policy, req(), TARGETS)
    assert exc.value.http_status == 429
    assert exc.value.retry_after_s is not None
    assert 1 <= exc.value.retry_after_s <= 60


async def test_rate_limit_resets_after_window() -> None:
    clock = Clock()
    e = engine(clock)
    policy = kp(rate_limit=RateLimitPolicy(requests=1, window_s=10))
    await e.authorize(policy, req(), TARGETS)
    with pytest.raises(PolicyViolation):
        await e.authorize(policy, req(), TARGETS)
    clock.now = 10
    await e.authorize(policy, req(), TARGETS)


async def test_rate_limit_is_per_key_and_workspace() -> None:
    e = engine()
    rl = RateLimitPolicy(requests=1, window_s=60)
    await e.authorize(KeyPolicy("k1", "w1", rate_limit=rl), req(), TARGETS)
    await e.authorize(KeyPolicy("k2", "w1", rate_limit=rl), req(), TARGETS)
    await e.authorize(KeyPolicy("k1", "w2", rate_limit=rl), req(), TARGETS)
    with pytest.raises(PolicyViolation):
        await e.authorize(KeyPolicy("k1", "w1", rate_limit=rl), req(), TARGETS)


async def test_rate_limit_is_exact_under_concurrency() -> None:
    e = engine()
    policy = kp(rate_limit=RateLimitPolicy(requests=10, window_s=60))

    async def one() -> bool:
        try:
            await e.authorize(policy, req(), TARGETS)
        except PolicyViolation:
            return False
        return True

    results = await asyncio.gather(*(one() for _ in range(60)))
    assert sum(results) == 10


# ---- counter backend failure --------------------------------------------------


class BrokenCounters:
    async def incr(self, key: str, window_s: int) -> CounterResult:
        raise CounterStoreError("down")


async def test_counter_outage_fails_closed_by_default() -> None:
    e = engine(counters=BrokenCounters())
    with pytest.raises(PolicyViolation) as exc:
        await e.authorize(kp(rate_limit=RateLimitPolicy(5, 60)), req(), TARGETS)
    assert (exc.value.code, exc.value.http_status) == ("policy_unavailable", 503)


async def test_counter_outage_uses_bounded_local_fallback_when_configured() -> None:
    e = engine(counters=BrokenCounters(), fail_closed=False)
    policy = kp(rate_limit=RateLimitPolicy(2, 60))
    await e.authorize(policy, req(), TARGETS)
    await e.authorize(policy, req(), TARGETS)
    with pytest.raises(PolicyViolation) as exc:
        await e.authorize(policy, req(), TARGETS)
    assert exc.value.code == "rate_limit_exceeded"


async def test_no_rate_limit_means_counters_untouched() -> None:
    await engine(counters=BrokenCounters()).authorize(kp(), req(), TARGETS)


# ---- redis counter store ------------------------------------------------------


async def test_redis_store_counts_and_sets_ttl() -> None:
    store = RedisCounterStore(fakeredis.FakeAsyncRedis())
    first = await store.incr("a", 30)
    second = await store.incr("a", 30)
    assert (first.count, second.count) == (1, 2)
    assert 1 <= second.reset_in_s <= 30


async def test_redis_store_is_shared_across_clients() -> None:
    server = fakeredis.FakeServer()
    s1 = RedisCounterStore(fakeredis.FakeAsyncRedis(server=server))
    s2 = RedisCounterStore(fakeredis.FakeAsyncRedis(server=server))
    e1 = engine(counters=s1)
    e2 = engine(counters=s2)
    policy = kp(rate_limit=RateLimitPolicy(5, 60))

    async def hit(e: PolicyEngine) -> bool:
        try:
            await e.authorize(policy, req(), TARGETS)
        except PolicyViolation:
            return False
        return True

    results = await asyncio.gather(*([hit(e1) for _ in range(10)] + [hit(e2) for _ in range(10)]))
    assert sum(results) == 5


async def test_redis_store_maps_backend_errors() -> None:
    server = fakeredis.FakeServer()
    server.connected = False
    store = RedisCounterStore(fakeredis.FakeAsyncRedis(server=server))
    with pytest.raises(CounterStoreError):
        await store.incr("a", 30)


async def test_redis_store_heals_missing_ttl() -> None:
    client = fakeredis.FakeAsyncRedis()
    await client.set("relay:rl:a", 5)  # counter without TTL
    result = await RedisCounterStore(client).incr("a", 20)
    assert result.count == 6
    assert await client.ttl("relay:rl:a") > 0


# ---- budgets ------------------------------------------------------------------

PRICES = PriceTable({"groq/m1": ModelPrice(1_000_000, 2_000_000), "mock/m2": ModelPrice(0, 0)})


def test_price_math_rounds_up() -> None:
    assert PRICES.cost_micros(TARGET, 10, 5) == 20
    assert PriceTable({"groq/m1": ModelPrice(1, 1)}).cost_micros(TARGET, 1, 0) == 1
    assert PRICES.cost_micros(Target("x", "y"), 100, 100) == 0
    assert PRICES.worst_case_micros(TARGETS, 10, 5) == 20
    assert PRICES.worst_case_micros([], 10, 5) == 0


async def test_hard_budget_rejects_when_exhausted() -> None:
    e = engine(prices=PRICES)
    policy = kp(budget=BudgetPolicy(ceiling_micros=50))
    # reserve = 6*1 + 10*2 = 26 micros per call
    await e.authorize(policy, req("a" * 8, max_tokens=10), TARGETS)
    with pytest.raises(PolicyViolation) as exc:
        await e.authorize(policy, req("a" * 8, max_tokens=10), TARGETS)
    assert (exc.value.code, exc.value.http_status) == ("budget_exhausted", 402)


async def test_soft_budget_never_rejects() -> None:
    e = engine(prices=PRICES)
    policy = kp(budget=BudgetPolicy(ceiling_micros=1, mode=EnforcementMode.SOFT))
    for _ in range(3):
        await e.authorize(policy, req(max_tokens=10), TARGETS)


async def test_settle_reconciles_to_actual_usage() -> None:
    ledger = InMemoryBudgetLedger()
    e = engine(prices=PRICES, ledger=ledger)
    policy = kp(budget=BudgetPolicy(ceiling_micros=10_000))
    res = await e.authorize(policy, req("a" * 8, max_tokens=100), TARGETS)
    assert await ledger.spent("w1", "k1", res.period_id or "") == res.reserved_micros > 0
    actual = await e.settle(res, Usage(input_tokens=7, output_tokens=3), TARGET)
    assert actual == 13  # 7*1 + 3*2
    assert await ledger.spent("w1", "k1", res.period_id or "") == 13


async def test_failed_request_releases_reservation() -> None:
    ledger = InMemoryBudgetLedger()
    e = engine(prices=PRICES, ledger=ledger)
    policy = kp(budget=BudgetPolicy(ceiling_micros=10_000))
    res = await e.authorize(policy, req(max_tokens=100), TARGETS)
    await e.settle(res, None, None)
    assert await ledger.spent("w1", "k1", res.period_id or "") == 0


async def test_budget_concurrency_never_exceeds_ceiling() -> None:
    ledger = InMemoryBudgetLedger()
    e = engine(prices=PRICES, ledger=ledger)
    policy = kp(budget=BudgetPolicy(ceiling_micros=260))

    async def one() -> bool:
        try:
            await e.authorize(policy, req("a" * 8, max_tokens=10), TARGETS)
        except PolicyViolation:
            return False
        return True

    results = await asyncio.gather(*(one() for _ in range(40)))
    assert sum(results) == 10  # 26 micros each
    pid = period_id(BudgetPeriod.MONTHLY, datetime.now(UTC))
    assert await ledger.spent("w1", "k1", pid) == 260


async def test_budget_period_rollover() -> None:
    times = [datetime(2026, 12, 31, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC)]
    e = engine(prices=PRICES, now=lambda: times[0])
    policy = kp(budget=BudgetPolicy(ceiling_micros=30))
    await e.authorize(policy, req("a" * 8, max_tokens=10), TARGETS)
    with pytest.raises(PolicyViolation):
        await e.authorize(policy, req("a" * 8, max_tokens=10), TARGETS)
    times[0] = times[1]
    await e.authorize(policy, req("a" * 8, max_tokens=10), TARGETS)


def test_period_ids() -> None:
    now = datetime(2026, 12, 6, tzinfo=UTC)
    assert period_id(BudgetPeriod.MONTHLY, now) == "2026-12"
    assert period_id(BudgetPeriod.DAILY, now) == "2026-12-06"


class BrokenLedger:
    async def reserve(self, *a: object) -> bool:
        raise LedgerError("down")

    async def settle(self, *a: object) -> None:
        raise LedgerError("down")

    async def spent(self, *a: object) -> int:
        raise LedgerError("down")


async def test_ledger_outage_fails_closed() -> None:
    e = engine(prices=PRICES, ledger=BrokenLedger())
    with pytest.raises(PolicyViolation) as exc:
        await e.authorize(kp(budget=BudgetPolicy(100)), req(), TARGETS)
    assert exc.value.http_status == 503


async def test_settle_survives_ledger_outage() -> None:
    e = engine(prices=PRICES)
    res = await e.authorize(kp(budget=BudgetPolicy(10_000)), req(), TARGETS)
    e._ledger = BrokenLedger()  # noqa: SLF001
    assert await e.settle(res, Usage(input_tokens=1, output_tokens=1), TARGET) == 3


# ---- model validation ---------------------------------------------------------


@pytest.mark.parametrize("args", [(0, 60), (1, 0)])
def test_rate_limit_policy_validation(args: tuple[int, int]) -> None:
    with pytest.raises(ValueError):
        RateLimitPolicy(*args)


def test_other_policy_validation() -> None:
    with pytest.raises(ValueError):
        TokenLimits(max_input_tokens=0)
    with pytest.raises(ValueError):
        BudgetPolicy(ceiling_micros=-1)
