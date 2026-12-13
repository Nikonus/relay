"""In-process circuit breaker, one per provider.

State is per process. A multi-instance deployment would move this to Redis; the
interface (allow / record_*) is kept small so that swap is local.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from enum import StrEnum

from relay.core.errors import RETRYABLE_CLASSES, ErrorClass

_TRIP_IMMEDIATELY = frozenset({ErrorClass.AUTHENTICATION, ErrorClass.PERMISSION})


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    def __init__(
        self,
        *,
        failure_threshold: int = 5,
        open_duration_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1 or open_duration_s <= 0:
            raise ValueError("invalid breaker configuration")
        self._threshold = failure_threshold
        self._open_duration = open_duration_s
        self._clock = clock
        self._failures = 0
        self._opened_at: float | None = None
        self._probe_in_flight = False

    @property
    def state(self) -> BreakerState:
        if self._opened_at is None:
            return BreakerState.CLOSED
        if self._clock() - self._opened_at >= self._open_duration:
            return BreakerState.HALF_OPEN
        return BreakerState.OPEN

    def allow(self) -> bool:
        """True if a call may proceed. Half-open admits exactly one probe."""
        state = self.state
        if state is BreakerState.CLOSED:
            return True
        if state is BreakerState.OPEN:
            return False
        if self._probe_in_flight:
            return False
        self._probe_in_flight = True
        return True

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None
        self._probe_in_flight = False

    def record_failure(self, error_class: ErrorClass) -> None:
        """Only provider-health failures count; client-fault errors do not."""
        was_probe = self._probe_in_flight
        self._probe_in_flight = False
        if error_class in _TRIP_IMMEDIATELY:
            self._trip()
            return
        if error_class not in RETRYABLE_CLASSES:
            return
        self._failures += 1
        if was_probe or self._failures >= self._threshold:
            self._trip()

    def _trip(self) -> None:
        self._opened_at = self._clock()
        self._failures = 0


class BreakerRegistry:
    def __init__(
        self,
        *,
        failure_threshold: int = 5,
        open_duration_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._kwargs = {
            "failure_threshold": failure_threshold,
            "open_duration_s": open_duration_s,
            "clock": clock,
        }
        self._breakers: dict[str, CircuitBreaker] = {}

    def get(self, provider: str) -> CircuitBreaker:
        breaker = self._breakers.get(provider)
        if breaker is None:
            breaker = CircuitBreaker(**self._kwargs)  # type: ignore[arg-type]
            self._breakers[provider] = breaker
        return breaker
