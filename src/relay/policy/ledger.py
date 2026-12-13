"""Budget ledger interface plus an in-memory implementation (tests, demo mode)."""

from __future__ import annotations

import asyncio
from typing import Protocol


class LedgerError(Exception):
    """The budget backend is unavailable. Budgets always fail closed."""


class BudgetLedger(Protocol):
    async def reserve(
        self, workspace_id: str, key_id: str, period_id: str, amount: int, ceiling: int | None
    ) -> bool:
        """Atomically add `amount` unless it would pass `ceiling` (None = never refuse)."""
        ...

    async def settle(
        self, workspace_id: str, key_id: str, period_id: str, reserved: int, actual: int
    ) -> None:
        """Replace a reservation with the actual cost (actual=0 releases it)."""
        ...

    async def spent(self, workspace_id: str, key_id: str, period_id: str) -> int: ...


class InMemoryBudgetLedger:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._used: dict[tuple[str, str, str], int] = {}

    async def reserve(
        self, workspace_id: str, key_id: str, period_id: str, amount: int, ceiling: int | None
    ) -> bool:
        async with self._lock:
            k = (workspace_id, key_id, period_id)
            used = self._used.get(k, 0)
            if ceiling is not None and used + amount > ceiling:
                return False
            self._used[k] = used + amount
            return True

    async def settle(
        self, workspace_id: str, key_id: str, period_id: str, reserved: int, actual: int
    ) -> None:
        async with self._lock:
            k = (workspace_id, key_id, period_id)
            self._used[k] = max(0, self._used.get(k, 0) - reserved + actual)

    async def spent(self, workspace_id: str, key_id: str, period_id: str) -> int:
        async with self._lock:
            return self._used.get((workspace_id, key_id, period_id), 0)
