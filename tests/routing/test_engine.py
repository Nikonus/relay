import random

import pytest

from relay.core.errors import ErrorClass, ProviderError
from relay.providers.mock import MockAdapter
from relay.providers.types import CompletionRequest
from relay.routing.breaker import BreakerRegistry
from relay.routing.engine import RoutingEngine
from relay.routing.models import (
    AliasNotFoundError,
    AttemptStatus,
    ModelAlias,
    RoutingError,
    RoutingPolicy,
    Target,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def err(cls: ErrorClass, provider: str = "p", **kw: float) -> ProviderError:
    return ProviderError(cls, provider, **kw)  # type: ignore[arg-type]


def req(model: str = "smart") -> CompletionRequest:
    return CompletionRequest.model_validate(
        {"model": model, "messages": [{"role": "user", "content": "hello"}]}
    )


def build(
    primary: MockAdapter,
    secondary: MockAdapter | None = None,
    policy: RoutingPolicy | None = None,
    breakers: BreakerRegistry | None = None,
) -> tuple[RoutingEngine, FakeClock]:
    clock = FakeClock()
    adapters = {"primary": primary}
    targets = [Target("primary", "mock-small")]
    if secondary is not None:
        adapters["secondary"] = secondary
        targets.append(Target("secondary", "mock-large"))
    engine = RoutingEngine(
        adapters,
        {"smart": ModelAlias("smart", tuple(targets))},
        policy or RoutingPolicy(),
        breakers or BreakerRegistry(clock=clock),
        clock=clock,
        sleep=clock.sleep,
        rng=random.Random(1),
    )
    return engine, clock


def pair(
    p: list[ProviderError | None] | None = None, s: list[ProviderError | None] | None = None
) -> tuple[MockAdapter, MockAdapter]:
    return MockAdapter(name="primary", script=p or []), MockAdapter(
        name="secondary", script=s or []
    )


async def test_success_first_attempt() -> None:
    a, b = pair()
    engine, _ = build(a, b)
    result = await engine.execute(req(), request_id="r")
    assert len(result.attempts) == 1
    assert result.attempts[0].status is AttemptStatus.SUCCESS
    assert not result.fallback_used
    assert b.calls == []


async def test_target_model_replaces_alias() -> None:
    a, b = pair(p=[err(ErrorClass.UNAVAILABLE)] * 2)
    engine, _ = build(a, b)
    result = await engine.execute(req(), request_id="r")
    assert a.models_called == ["mock-small", "mock-small"]
    assert b.models_called == ["mock-large"]
    assert result.response.model == "mock-large"


async def test_transient_error_retries_same_target() -> None:
    a, b = pair(p=[err(ErrorClass.UNAVAILABLE)])
    engine, clock = build(a, b)
    result = await engine.execute(req(), request_id="r")
    assert [x.status for x in result.attempts] == [AttemptStatus.ERROR, AttemptStatus.SUCCESS]
    assert len(clock.sleeps) == 1
    assert not result.fallback_used
    assert b.calls == []


async def test_falls_back_after_retries_exhausted() -> None:
    a, b = pair(p=[err(ErrorClass.TIMEOUT)] * 2)
    engine, _ = build(a, b)
    result = await engine.execute(req(), request_id="r")
    assert result.fallback_used
    assert result.response.provider == "secondary"
    assert len(a.calls) == 2


@pytest.mark.parametrize(
    "cls", [ErrorClass.INVALID_REQUEST, ErrorClass.POLICY_REJECTION, ErrorClass.UNKNOWN]
)
async def test_non_transient_errors_never_retry_or_fallback(cls: ErrorClass) -> None:
    a, b = pair(p=[err(cls)])
    engine, clock = build(a, b)
    with pytest.raises(RoutingError) as exc:
        await engine.execute(req(), request_id="r")
    assert exc.value.error.error_class is cls
    assert len(a.calls) == 1
    assert b.calls == []
    assert clock.sleeps == []


async def test_provider_auth_failure_raises_by_default() -> None:
    a, b = pair(p=[err(ErrorClass.AUTHENTICATION)])
    engine, _ = build(a, b)
    with pytest.raises(RoutingError) as exc:
        await engine.execute(req(), request_id="r")
    assert exc.value.error.error_class is ErrorClass.AUTHENTICATION
    assert b.calls == []


async def test_auth_fallback_only_when_allowed_and_credential_not_retried() -> None:
    a, b = pair(p=[err(ErrorClass.AUTHENTICATION)])
    engine, _ = build(a, b, policy=RoutingPolicy(fallback_on_auth_failure=True))
    result = await engine.execute(req(), request_id="r")
    assert len(a.calls) == 1
    assert result.response.provider == "secondary"


async def test_attempt_limit_is_enforced() -> None:
    a, b = pair(p=[err(ErrorClass.UNAVAILABLE)] * 5, s=[err(ErrorClass.UNAVAILABLE)] * 5)
    engine, _ = build(a, b, policy=RoutingPolicy(max_attempts=3))
    with pytest.raises(RoutingError) as exc:
        await engine.execute(req(), request_id="r")
    assert len(a.calls) + len(b.calls) == 3
    assert exc.value.error.error_class is ErrorClass.UNAVAILABLE


async def test_all_targets_fail_returns_last_error() -> None:
    a, b = pair(p=[err(ErrorClass.UNAVAILABLE)] * 2, s=[err(ErrorClass.RATE_LIMIT)] * 2)
    engine, _ = build(a, b, policy=RoutingPolicy(max_attempts=10))
    with pytest.raises(RoutingError) as exc:
        await engine.execute(req(), request_id="r")
    assert exc.value.error.error_class is ErrorClass.RATE_LIMIT
    assert len(exc.value.attempts) == 4


async def test_retry_after_is_respected() -> None:
    a, _ = pair(p=[err(ErrorClass.RATE_LIMIT, retry_after_s=3.0)])
    engine, clock = build(a)
    result = await engine.execute(req(), request_id="r")
    assert clock.sleeps[0] >= 3.0
    assert result.attempts[0].backoff_s >= 3.0


async def test_retry_after_beyond_deadline_goes_to_next_target() -> None:
    a, b = pair(p=[err(ErrorClass.RATE_LIMIT, retry_after_s=50.0)])
    engine, clock = build(a, b, policy=RoutingPolicy(total_deadline_s=10))
    result = await engine.execute(req(), request_id="r")
    assert clock.sleeps == []
    assert result.response.provider == "secondary"


async def test_jitter_is_bounded_by_cap() -> None:
    policy = RoutingPolicy(
        max_retries_per_target=5, max_attempts=6, backoff_base_s=1, backoff_cap_s=2
    )
    a, _ = pair(p=[err(ErrorClass.UNAVAILABLE)] * 5)
    engine, clock = build(a, policy=policy, breakers=BreakerRegistry(failure_threshold=99))
    await engine.execute(req(), request_id="r")
    assert len(clock.sleeps) == 5
    assert all(0 <= s <= 2 for s in clock.sleeps)


async def test_per_attempt_timeout_capped_by_remaining_deadline() -> None:
    a, _ = pair()
    engine, _ = build(a, policy=RoutingPolicy(total_deadline_s=4, per_attempt_timeout_s=10))
    await engine.execute(req(), request_id="r")
    assert a.timeouts == [4.0]


async def test_deadline_exceeded_before_attempt() -> None:
    a, b = pair(p=[err(ErrorClass.UNAVAILABLE)])
    engine, clock = build(a, b, policy=RoutingPolicy(total_deadline_s=1, backoff_base_s=0.5))
    original = clock.sleep

    async def slow_sleep(seconds: float) -> None:
        await original(seconds)
        clock.now += 5

    engine._sleep = slow_sleep  # noqa: SLF001
    with pytest.raises(RoutingError) as exc:
        await engine.execute(req(), request_id="r")
    assert exc.value.error.error_class is ErrorClass.TIMEOUT
    assert exc.value.error.provider == "gateway"


async def test_open_circuit_skips_provider() -> None:
    clock = FakeClock()
    breakers = BreakerRegistry(failure_threshold=1, clock=clock)
    breakers.get("primary").record_failure(ErrorClass.UNAVAILABLE)
    a, b = pair()
    engine, _ = build(a, b, breakers=breakers)
    result = await engine.execute(req(), request_id="r")
    assert a.calls == []
    assert result.attempts[0].status is AttemptStatus.SKIPPED_CIRCUIT_OPEN
    assert result.response.provider == "secondary"


async def test_all_circuits_open_fails_safely() -> None:
    clock = FakeClock()
    breakers = BreakerRegistry(failure_threshold=1, clock=clock)
    breakers.get("primary").record_failure(ErrorClass.UNAVAILABLE)
    a, _ = pair()
    engine, _ = build(a, breakers=breakers)
    with pytest.raises(RoutingError) as exc:
        await engine.execute(req(), request_id="r")
    assert exc.value.error.error_class is ErrorClass.UNAVAILABLE
    assert exc.value.error.provider == "gateway"
    assert a.calls == []


async def test_failures_feed_breaker() -> None:
    clock = FakeClock()
    breakers = BreakerRegistry(failure_threshold=2, clock=clock)
    a, b = pair(p=[err(ErrorClass.UNAVAILABLE)] * 2)
    engine, _ = build(a, b, breakers=breakers)
    await engine.execute(req(), request_id="r1")
    result = await engine.execute(req(), request_id="r2")
    assert len(a.calls) == 2
    assert result.attempts[0].status is AttemptStatus.SKIPPED_CIRCUIT_OPEN


async def test_unexpected_adapter_exception_is_wrapped_as_unknown() -> None:
    class Broken(MockAdapter):
        async def _complete(self, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
            raise RuntimeError("secret internal detail")

    engine, _ = build(Broken(name="primary"))
    with pytest.raises(RoutingError) as exc:
        await engine.execute(req(), request_id="r")
    assert exc.value.error.error_class is ErrorClass.UNKNOWN
    assert "secret" not in str(exc.value)


async def test_unknown_alias() -> None:
    a, _ = pair()
    engine, _ = build(a)
    with pytest.raises(AliasNotFoundError):
        await engine.execute(req("nope"), request_id="r")


def test_config_rejects_unknown_provider() -> None:
    with pytest.raises(ValueError, match="unknown provider"):
        RoutingEngine({}, {"x": ModelAlias("x", (Target("ghost", "m"),))}, RoutingPolicy())


def test_config_rejects_model_not_served() -> None:
    with pytest.raises(ValueError, match="not served"):
        RoutingEngine(
            {"primary": MockAdapter(name="primary")},
            {"x": ModelAlias("x", (Target("primary", "absent"),))},
            RoutingPolicy(),
        )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_attempts": 0},
        {"max_retries_per_target": -1},
        {"total_deadline_s": 0},
        {"per_attempt_timeout_s": 0},
        {"backoff_base_s": 2, "backoff_cap_s": 1},
    ],
)
def test_policy_validation(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        RoutingPolicy(**kwargs)  # type: ignore[arg-type]


def test_alias_validation() -> None:
    with pytest.raises(ValueError):
        ModelAlias("a", ())
    with pytest.raises(ValueError):
        ModelAlias("", (Target("p", "m"),))
