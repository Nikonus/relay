"""In-flight request limits per workspace, key and provider.

Counters are per process (asyncio is single-threaded, so check-and-increment between
awaits is atomic). With several instances the effective limit is limit x instances;
a Redis-backed limiter would be needed for a global cap."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager


class ConcurrencyExceededError(Exception):
    def __init__(self, scope: str) -> None:
        super().__init__("concurrency limit exceeded")
        self.scope = scope


class ConcurrencyLimiter:
    def __init__(self) -> None:
        self._active: dict[str, int] = {}

    def active(self, key: str) -> int:
        return self._active.get(key, 0)

    def try_acquire(self, key: str, limit: int) -> bool:
        if self._active.get(key, 0) >= limit:
            return False
        self._active[key] = self._active.get(key, 0) + 1
        return True

    def release(self, key: str) -> None:
        remaining = self._active.get(key, 0) - 1
        if remaining > 0:
            self._active[key] = remaining
        else:
            self._active.pop(key, None)

    @asynccontextmanager
    async def slots(self, scopes: Sequence[tuple[str, int | None]]) -> AsyncIterator[None]:
        """All-or-nothing acquisition; slots are always released, including on cancellation."""
        held: list[str] = []
        try:
            for key, limit in scopes:
                if limit is None:
                    continue
                if not self.try_acquire(key, limit):
                    raise ConcurrencyExceededError(key)
                held.append(key)
            yield
        finally:
            for key in held:
                self.release(key)
