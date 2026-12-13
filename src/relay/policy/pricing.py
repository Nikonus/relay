"""Versioned pricing catalog: storage and a per-workspace cached PriceTable."""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Protocol

from sqlalchemy import text

from relay.db.engine import Database, storage_guard
from relay.policy.models import ModelPrice, PriceTable

DEFAULT_TTL_S = 30.0


@dataclass(frozen=True, slots=True)
class PricingEntry:
    id: str
    provider: str
    model: str
    version: int
    input_micros_per_mtok: int
    output_micros_per_mtok: int
    currency: str
    source_url: str | None
    effective_from: date
    created_by: str | None
    created_at: datetime


_COLS = (
    "id, provider, model, version, input_micros_per_mtok, output_micros_per_mtok, currency, "
    "source_url, effective_from, created_by, created_at"
)


def _entry(row: Any) -> PricingEntry:
    return PricingEntry(*row)


class PricingStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def add(
        self,
        workspace_id: str,
        provider: str,
        model: str,
        input_micros: int,
        output_micros: int,
        source_url: str | None,
        effective_from: date,
        actor_id: str,
    ) -> PricingEntry:
        """Append the next version for (provider, model). Existing entries are never edited."""
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                    {"k": f"price/{workspace_id}/{provider}/{model}"},
                )
                version = (
                    await conn.execute(
                        text(
                            "SELECT coalesce(max(version), 0) + 1 FROM pricing_entries "
                            "WHERE workspace_id = :w AND provider = :p AND model = :m"
                        ),
                        {"w": workspace_id, "p": provider, "m": model},
                    )
                ).scalar_one()
                row = (
                    await conn.execute(
                        text(
                            "INSERT INTO pricing_entries (id, workspace_id, provider, model, version, "
                            "input_micros_per_mtok, output_micros_per_mtok, source_url, effective_from, created_by) "
                            "VALUES (:id, :w, :p, :m, :v, :i, :o, :s, :e, :by) "
                            f"RETURNING {_COLS}"
                        ),
                        {
                            "id": f"prc_{secrets.token_hex(8)}",
                            "w": workspace_id,
                            "p": provider,
                            "m": model,
                            "v": version,
                            "i": input_micros,
                            "o": output_micros,
                            "s": source_url,
                            "e": effective_from,
                            "by": actor_id,
                        },
                    )
                ).one()
        return _entry(row)

    async def current(self, workspace_id: str, today: date) -> list[PricingEntry]:
        """The latest effective entry for each provider/model."""
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                rows = (
                    await conn.execute(
                        text(
                            f"SELECT DISTINCT ON (provider, model) {_COLS} FROM pricing_entries "
                            "WHERE workspace_id = :w AND effective_from <= :d "
                            "ORDER BY provider, model, effective_from DESC, version DESC"
                        ),
                        {"w": workspace_id, "d": today},
                    )
                ).all()
        return [_entry(r) for r in rows]

    async def history(self, workspace_id: str, provider: str, model: str) -> list[PricingEntry]:
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                rows = (
                    await conn.execute(
                        text(
                            f"SELECT {_COLS} FROM pricing_entries "
                            "WHERE workspace_id = :w AND provider = :p AND model = :m ORDER BY version DESC"
                        ),
                        {"w": workspace_id, "p": provider, "m": model},
                    )
                ).all()
        return [_entry(r) for r in rows]


class PricingSource(Protocol):
    async def for_workspace(self, workspace_id: str) -> PriceTable: ...


class PricingCache:
    """Per-workspace PriceTable built from the catalog; refreshed on TTL or invalidation."""

    def __init__(
        self,
        store: PricingStore,
        *,
        ttl_s: float = DEFAULT_TTL_S,
        clock: Callable[[], float] = time.monotonic,
        today: Callable[[], date] = lambda: datetime.now(UTC).date(),
    ) -> None:
        self._store = store
        self._ttl_s = ttl_s
        self._clock = clock
        self._today = today
        self._cache: dict[str, tuple[float, PriceTable]] = {}

    def invalidate(self, workspace_id: str) -> None:
        self._cache.pop(workspace_id, None)

    async def for_workspace(self, workspace_id: str) -> PriceTable:
        cached = self._cache.get(workspace_id)
        if cached and self._clock() - cached[0] < self._ttl_s:
            return cached[1]
        entries = await self._store.current(workspace_id, self._today())
        table = PriceTable(
            {
                f"{e.provider}/{e.model}": ModelPrice(
                    e.input_micros_per_mtok,
                    e.output_micros_per_mtok,
                    entry_id=e.id,
                    version=e.version,
                    source_url=e.source_url,
                )
                for e in entries
            }
        )
        self._cache[workspace_id] = (self._clock(), table)
        return table
