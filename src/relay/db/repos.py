"""PostgreSQL implementations of the repository / sink / ledger interfaces.

All SQL uses bound parameters. Tenant isolation is enforced twice: explicit
workspace filters here, and RLS in the database."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from relay.auth.keys import ApiKeyRecord, DuplicatePrefixError, KeyStatus
from relay.db.engine import Database, StorageError, storage_guard
from relay.policy.ledger import LedgerError
from relay.policy.models import (
    BudgetPeriod,
    BudgetPolicy,
    EnforcementMode,
    RateLimitPolicy,
    TokenLimits,
)
from relay.routing.models import Attempt
from relay.usage.events import UsageEvent

_KEY_COLUMNS = """id, workspace_id, prefix, key_hash, scopes, status, created_at, expires_at,
    last_used_at, allowed_aliases, rate_limit_requests, rate_limit_window_s, max_input_tokens,
    max_output_tokens, budget_ceiling_micros, budget_period, budget_mode, name, max_concurrency"""


def _to_record(row: Any) -> ApiKeyRecord:
    m = row._mapping  # noqa: SLF001
    rate = (
        RateLimitPolicy(m["rate_limit_requests"], m["rate_limit_window_s"])
        if m["rate_limit_requests"] is not None
        else None
    )
    budget = (
        BudgetPolicy(
            m["budget_ceiling_micros"],
            BudgetPeriod(m["budget_period"]),
            EnforcementMode(m["budget_mode"]),
        )
        if m["budget_ceiling_micros"] is not None
        else None
    )
    aliases = m["allowed_aliases"]
    return ApiKeyRecord(
        id=m["id"],
        workspace_id=m["workspace_id"],
        prefix=m["prefix"],
        key_hash=m["key_hash"],
        scopes=frozenset(m["scopes"]),
        status=KeyStatus(m["status"]),
        created_at=m["created_at"],
        expires_at=m["expires_at"],
        last_used_at=m["last_used_at"],
        allowed_aliases=frozenset(aliases) if aliases is not None else None,
        rate_limit=rate,
        token_limits=TokenLimits(m["max_input_tokens"], m["max_output_tokens"]),
        budget=budget,
        name=m["name"],
        max_concurrency=m["max_concurrency"],
    )


class SqlKeyRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def create(self, record: ApiKeyRecord) -> None:
        rl, tl, b = record.rate_limit, record.token_limits, record.budget
        params = {
            "id": record.id,
            "ws": record.workspace_id,
            "prefix": record.prefix,
            "hash": record.key_hash,
            "scopes": sorted(record.scopes),
            "status": record.status.value,
            "created_at": record.created_at,
            "expires_at": record.expires_at,
            "aliases": sorted(record.allowed_aliases)
            if record.allowed_aliases is not None
            else None,
            "rl_req": rl.requests if rl else None,
            "rl_win": rl.window_s if rl else None,
            "max_in": tl.max_input_tokens,
            "max_out": tl.max_output_tokens,
            "b_ceiling": b.ceiling_micros if b else None,
            "b_period": b.period.value if b else None,
            "b_mode": b.mode.value if b else None,
            "name": record.name,
            "max_conc": record.max_concurrency,
        }
        try:
            with storage_guard():
                async with self._db.tenant(record.workspace_id) as conn:
                    await conn.execute(
                        text(
                            """INSERT INTO api_keys (id, workspace_id, prefix, key_hash, scopes,
                               status, created_at, expires_at, allowed_aliases,
                               rate_limit_requests, rate_limit_window_s, max_input_tokens,
                               max_output_tokens, budget_ceiling_micros, budget_period, budget_mode, name, max_concurrency)
                               VALUES (:id, :ws, :prefix, :hash, :scopes, :status, :created_at,
                               :expires_at, :aliases, :rl_req, :rl_win, :max_in, :max_out,
                               
                               :b_ceiling, :b_period, :b_mode, :name, :max_conc)"""
                        ),
                        params,
                    )
        except IntegrityError as exc:
            if "api_keys_prefix_key" in str(exc.orig):
                raise DuplicatePrefixError from None
            raise StorageError("could not create key") from None

    async def get_by_prefix(self, prefix: str) -> ApiKeyRecord | None:
        with storage_guard():
            async with self._db.key_lookup(prefix) as conn:
                row = (
                    await conn.execute(
                        text(f"SELECT {_KEY_COLUMNS} FROM api_keys WHERE prefix = :p"),
                        {"p": prefix},
                    )
                ).first()
        return _to_record(row) if row else None

    async def list_for_workspace(self, workspace_id: str) -> list[ApiKeyRecord]:
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                rows = (
                    await conn.execute(
                        text(
                            f"SELECT {_KEY_COLUMNS} FROM api_keys WHERE workspace_id = :ws "
                            "ORDER BY created_at DESC"
                        ),
                        {"ws": workspace_id},
                    )
                ).all()
        return [_to_record(r) for r in rows]

    async def revoke(self, key_id: str, workspace_id: str) -> bool:
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                result = await conn.execute(
                    text(
                        "UPDATE api_keys SET status = 'revoked' "
                        "WHERE id = :id AND workspace_id = :ws RETURNING id"
                    ),
                    {"id": key_id, "ws": workspace_id},
                )
                return result.first() is not None

    async def touch_last_used(self, key_id: str, workspace_id: str, at: datetime) -> None:
        # Throttled to one write per key per minute to keep the hot path read-mostly.
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                await conn.execute(
                    text(
                        "UPDATE api_keys SET last_used_at = CAST(:at AS timestamptz) WHERE id = :id AND workspace_id = :ws "
                        "AND (last_used_at IS NULL OR last_used_at < CAST(:at AS timestamptz) - interval '60 seconds')"
                    ),
                    {"at": at, "id": key_id, "ws": workspace_id},
                )


def _attempts_json(attempts: tuple[Attempt, ...]) -> str:
    return json.dumps(
        [
            {
                "provider": a.provider,
                "model": a.model,
                "retry_index": a.retry_index,
                "status": a.status.value,
                "error_class": a.error_class.value if a.error_class else None,
                "latency_ms": round(a.latency_ms, 3),
                "backoff_s": round(a.backoff_s, 3),
            }
            for a in attempts
        ]
    )


class SqlUsageSink:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def record(self, event: UsageEvent) -> None:
        with storage_guard():
            async with self._db.tenant(event.workspace_id) as conn:
                await conn.execute(
                    text(
                        """INSERT INTO usage_records (request_id, workspace_id, key_id, alias, status,
                           created_at, latency_ms, provider, model, error_code, input_tokens,
                           output_tokens, cost_micros, cost_source, fallback_used, attempts, routing_policy_version, pricing_entry_id, usage_source)
                           VALUES (:rid, :ws, :key, :alias, :status, :created, :lat, :prov, :model,
                           :err, :tin, :tout, :cost, :src, :fb, CAST(:attempts AS jsonb), :rpv, :pid, :usrc)"""
                    ),
                    {
                        "rid": event.request_id,
                        "ws": event.workspace_id,
                        "key": event.key_id,
                        "alias": event.alias,
                        "status": event.status.value,
                        "created": event.created_at,
                        "lat": event.latency_ms,
                        "prov": event.provider,
                        "model": event.model,
                        "err": event.error_code,
                        "tin": event.input_tokens,
                        "tout": event.output_tokens,
                        "cost": event.cost_micros,
                        "src": event.cost_source,
                        "fb": event.fallback_used,
                        "attempts": _attempts_json(event.attempts),
                        "rpv": event.routing_policy_version,
                        "pid": event.pricing_entry_id,
                        "usrc": event.usage_source,
                    },
                )

    async def recent(self, workspace_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                rows = (
                    (
                        await conn.execute(
                            text(
                                "SELECT * FROM usage_records WHERE workspace_id = :ws "
                                "ORDER BY created_at DESC LIMIT :n"
                            ),
                            {"ws": workspace_id, "n": min(max(limit, 1), 500)},
                        )
                    )
                    .mappings()
                    .all()
                )
        return [dict(r) for r in rows]


class SqlBudgetLedger:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def reserve(
        self, workspace_id: str, key_id: str, period_id: str, amount: int, ceiling: int | None
    ) -> bool:
        if ceiling is not None and amount > ceiling:
            return False
        guard = (
            "WHERE budget_usage.used_micros + EXCLUDED.used_micros <= :ceiling"
            if ceiling is not None
            else ""
        )
        sql = f"""INSERT INTO budget_usage (workspace_id, key_id, period_id, used_micros)
                  VALUES (:ws, :key, :period, :amount)
                  ON CONFLICT (workspace_id, key_id, period_id) DO UPDATE
                  SET used_micros = budget_usage.used_micros + EXCLUDED.used_micros {guard}
                  RETURNING used_micros"""
        params: dict[str, Any] = {
            "ws": workspace_id,
            "key": key_id,
            "period": period_id,
            "amount": amount,
        }
        if ceiling is not None:
            params["ceiling"] = ceiling
        try:
            with storage_guard():
                async with self._db.tenant(workspace_id) as conn:
                    return (await conn.execute(text(sql), params)).first() is not None
        except (StorageError, IntegrityError):
            raise LedgerError("ledger unavailable") from None

    async def settle(
        self, workspace_id: str, key_id: str, period_id: str, reserved: int, actual: int
    ) -> None:
        try:
            with storage_guard():
                async with self._db.tenant(workspace_id) as conn:
                    await conn.execute(
                        text(
                            "UPDATE budget_usage SET used_micros = GREATEST(0, used_micros - :r + :a) "
                            "WHERE workspace_id = :ws AND key_id = :key AND period_id = :period"
                        ),
                        {
                            "r": reserved,
                            "a": actual,
                            "ws": workspace_id,
                            "key": key_id,
                            "period": period_id,
                        },
                    )
        except StorageError:
            raise LedgerError("ledger unavailable") from None

    async def spent(self, workspace_id: str, key_id: str, period_id: str) -> int:
        try:
            with storage_guard():
                async with self._db.tenant(workspace_id) as conn:
                    row = (
                        await conn.execute(
                            text(
                                "SELECT used_micros FROM budget_usage "
                                "WHERE workspace_id = :ws AND key_id = :key AND period_id = :period"
                            ),
                            {"ws": workspace_id, "key": key_id, "period": period_id},
                        )
                    ).first()
        except StorageError:
            raise LedgerError("ledger unavailable") from None
        return int(row[0]) if row else 0
