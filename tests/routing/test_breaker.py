import pytest

from relay.core.errors import ErrorClass
from relay.routing.breaker import BreakerRegistry, BreakerState, CircuitBreaker


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def st(b: CircuitBreaker) -> BreakerState:
    return b.state


def make(threshold: int = 3, duration: float = 10.0) -> tuple[CircuitBreaker, Clock]:
    clock = Clock()
    return CircuitBreaker(failure_threshold=threshold, open_duration_s=duration, clock=clock), clock


def test_starts_closed_and_allows() -> None:
    b, _ = make()
    assert st(b) is BreakerState.CLOSED
    assert b.allow()


def test_opens_after_threshold_of_transient_failures() -> None:
    b, _ = make(threshold=3)
    for _ in range(2):
        b.record_failure(ErrorClass.UNAVAILABLE)
    assert st(b) is BreakerState.CLOSED
    b.record_failure(ErrorClass.TIMEOUT)
    assert st(b) is BreakerState.OPEN
    assert not b.allow()


def test_success_resets_failure_count() -> None:
    b, _ = make(threshold=2)
    b.record_failure(ErrorClass.UNAVAILABLE)
    b.record_success()
    b.record_failure(ErrorClass.UNAVAILABLE)
    assert st(b) is BreakerState.CLOSED


@pytest.mark.parametrize("cls", [ErrorClass.AUTHENTICATION, ErrorClass.PERMISSION])
def test_auth_failures_trip_immediately(cls: ErrorClass) -> None:
    b, _ = make(threshold=99)
    b.record_failure(cls)
    assert st(b) is BreakerState.OPEN


@pytest.mark.parametrize(
    "cls", [ErrorClass.INVALID_REQUEST, ErrorClass.POLICY_REJECTION, ErrorClass.UNKNOWN]
)
def test_client_fault_errors_do_not_count(cls: ErrorClass) -> None:
    b, _ = make(threshold=1)
    b.record_failure(cls)
    assert st(b) is BreakerState.CLOSED


def test_half_open_admits_single_probe_then_closes_on_success() -> None:
    b, clock = make(threshold=1, duration=10)
    b.record_failure(ErrorClass.UNAVAILABLE)
    clock.now = 10
    assert st(b) is BreakerState.HALF_OPEN
    assert b.allow()
    assert not b.allow()
    b.record_success()
    assert st(b) is BreakerState.CLOSED
    assert b.allow()


def test_failed_probe_reopens() -> None:
    b, clock = make(threshold=5, duration=10)
    b.record_failure(ErrorClass.AUTHENTICATION)
    clock.now = 10
    assert b.allow()
    b.record_failure(ErrorClass.UNAVAILABLE)
    assert st(b) is BreakerState.OPEN
    clock.now = 19
    assert st(b) is BreakerState.OPEN
    clock.now = 20
    assert st(b) is BreakerState.HALF_OPEN


def test_ignored_error_on_probe_releases_probe_slot() -> None:
    b, clock = make(threshold=1, duration=10)
    b.record_failure(ErrorClass.UNAVAILABLE)
    clock.now = 10
    assert b.allow()
    b.record_failure(ErrorClass.INVALID_REQUEST)
    assert b.allow()


def test_registry_returns_same_breaker_per_provider() -> None:
    reg = BreakerRegistry()
    assert reg.get("a") is reg.get("a")
    assert reg.get("a") is not reg.get("b")


@pytest.mark.parametrize("kwargs", [{"failure_threshold": 0}, {"open_duration_s": 0}])
def test_invalid_config(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        CircuitBreaker(**kwargs)  # type: ignore[arg-type]
