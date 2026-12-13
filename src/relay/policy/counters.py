"""Fixed-window request counters: in-memory (single process) and Redis (distributed)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from redis.exceptions import RedisError


class CounterStoreError(Exception):
    """The counter backend is unavailable. Callers decide fail-closed vs bounded fallback."""


@dataclass(frozen=True, slots=True)
class CounterResult:
    count: int
    reset_in_s: int  # whole seconds until this window resets (>= 1)


class CounterStore(Protocol):
    async def incr(self, key: str, window_s: int) -> CounterResult: ...


class InMemoryCounterStore:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = asyncio.Lock()
        self._windows: dict[str, tuple[int, float]] = {}

    async def incr(self, key: str, window_s: int) -> CounterResult:
        async with self._lock:
            now = self._clock()
            count, reset_at = self._windows.get(key, (0, 0.0))
            if now >= reset_at:
                count, reset_at = 0, now + window_s
            count += 1
            self._windows[key] = (count, reset_at)
            self._evict(now)
            return CounterResult(count, max(1, int(reset_at - now + 0.999)))

    def _evict(self, now: float) -> None:
        if len(self._windows) < 10_000:
            return
        self._windows = {k: v for k, v in self._windows.items() if v[1] > now}


# INCR + EXPIRE in one atomic step; self-heals a counter that lost its TTL.
_LUA = """
local c = redis.call('INCR', KEYS[1])
local ttl = redis.call('TTL', KEYS[1])
if c == 1 or ttl < 0 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
  ttl = tonumber(ARGV[1])
end
return {c, ttl}
"""


class RedisCounterStore:
    def __init__(self, client: Any, prefix: str = "relay:rl:") -> None:
        self._prefix = prefix
        self._script = client.register_script(_LUA)

    async def incr(self, key: str, window_s: int) -> CounterResult:
        try:
            count, ttl = await self._script(keys=[self._prefix + key], args=[window_s])
        except (RedisError, OSError):
            raise CounterStoreError("counter backend unavailable") from None
        return CounterResult(int(count), max(1, int(ttl)))
