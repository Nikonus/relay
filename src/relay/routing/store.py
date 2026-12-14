"""Persistence for provider configs and versioned routing policies (RLS-scoped)."""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from relay.db.engine import Database, storage_guard
from relay.routing.models import RoutingPolicy

SECRET_REF_PATTERN = r"^RELAY_PROVIDER_SECRET_[A-Z0-9_]{1,48}$"


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    id: str
    workspace_id: str
    name: str
    provider: str
    secret_ref: str | None
    status: str
    allowed_models: tuple[str, ...]
    encrypted_api_key: bytes | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class PolicyRoute:
    provider_config_id: str
    model: str


@dataclass(frozen=True, slots=True)
class StoredPolicy:
    id: str
    workspace_id: str
    alias: str
    version: int
    is_active: bool
    routes: tuple[PolicyRoute, ...]
    policy: RoutingPolicy
    created_by: str | None
    created_at: datetime


class DuplicateNameError(Exception):
    pass


def _config(row: Any) -> ProviderConfig:
    m = row._mapping  # noqa: SLF001
    return ProviderConfig(
        m["id"],
        m["workspace_id"],
        m["name"],
        m["provider"],
        m["secret_ref"],
        m["status"],
        tuple(m["allowed_models"]),
        m["encrypted_api_key"],
        m["created_at"],
    )


def _policy(row: Any) -> StoredPolicy:
    m = row._mapping  # noqa: SLF001
    routes = tuple(PolicyRoute(r["provider_config_id"], r["model"]) for r in m["routes"])
    return StoredPolicy(
        m["id"],
        m["workspace_id"],
        m["alias"],
        m["version"],
        m["is_active"],
        routes,
        RoutingPolicy(
            max_attempts=m["max_attempts"],
            max_retries_per_target=m["max_retries_per_target"],
            total_deadline_s=m["total_deadline_s"],
            per_attempt_timeout_s=m["per_attempt_timeout_s"],
            fallback_on_auth_failure=m["fallback_on_auth_failure"],
        ),
        m["created_by"],
        m["created_at"],
    )


_CONFIG_COLS = "id, workspace_id, name, provider, secret_ref, status, allowed_models, encrypted_api_key, created_at"
_POLICY_COLS = (
    "id, workspace_id, alias, version, is_active, routes, max_attempts, max_retries_per_target, "
    "total_deadline_s, per_attempt_timeout_s, fallback_on_auth_failure, created_by, created_at"
)


class RoutingStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def create_provider(
        self,
        workspace_id: str,
        name: str,
        provider: str,
        secret_ref: str | None,
        models: list[str],
        encrypted_api_key: bytes | None = None,
    ) -> ProviderConfig:
        config_id = f"prv_{secrets.token_hex(8)}"
        try:
            with storage_guard():
                async with self._db.tenant(workspace_id) as conn:
                    row = (
                        await conn.execute(
                            text(
                                f"INSERT INTO provider_configs (id, workspace_id, name, provider, secret_ref, allowed_models, encrypted_api_key) "
                                f"VALUES (:id, :w, :n, :p, :s, :m, :e) RETURNING {_CONFIG_COLS}"
                            ),
                            {
                                "id": config_id,
                                "w": workspace_id,
                                "n": name,
                                "p": provider,
                                "s": secret_ref,
                                "m": models,
                                "e": encrypted_api_key,
                            },
                        )
                    ).one()
        except IntegrityError as exc:
            if "provider_configs_workspace_id_name_key" in str(exc.orig):
                raise DuplicateNameError from None
            raise
        return _config(row)

    async def update_provider_credential(
        self, workspace_id: str, config_id: str, encrypted_api_key: bytes
    ) -> ProviderConfig | None:
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                row = (
                    await conn.execute(
                        text(
                            f"UPDATE provider_configs SET secret_ref = NULL, encrypted_api_key = :e "
                            f"WHERE id = :i AND workspace_id = :w RETURNING {_CONFIG_COLS}"
                        ),
                        {"e": encrypted_api_key, "i": config_id, "w": workspace_id},
                    )
                ).first()
        return _config(row) if row else None

    async def provider_in_use(self, workspace_id: str, config_id: str) -> bool:
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                return bool(
                    await conn.execute(
                        text(
                            "SELECT EXISTS (SELECT 1 FROM routing_policies rp "
                            "CROSS JOIN LATERAL jsonb_array_elements(rp.routes) route "
                            "WHERE rp.workspace_id = :w AND rp.is_active "
                            "AND route->>'provider_config_id' = :i)"
                        ),
                        {"w": workspace_id, "i": config_id},
                    )
                ).scalar_one()

    async def delete_provider(self, workspace_id: str, config_id: str) -> bool:
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                result = await conn.execute(
                    text("DELETE FROM provider_configs WHERE id = :i AND workspace_id = :w"),
                    {"i": config_id, "w": workspace_id},
                )
        return result.rowcount == 1

    async def list_providers(self, workspace_id: str) -> list[ProviderConfig]:
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                rows = (
                    await conn.execute(
                        text(
                            f"SELECT {_CONFIG_COLS} FROM provider_configs WHERE workspace_id = :w ORDER BY created_at, id"
                        ),
                        {"w": workspace_id},
                    )
                ).all()
        return [_config(r) for r in rows]

    async def set_provider_status(
        self, workspace_id: str, config_id: str, status: str
    ) -> ProviderConfig | None:
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                row = (
                    await conn.execute(
                        text(
                            f"UPDATE provider_configs SET status = :s WHERE id = :i AND workspace_id = :w "
                            f"RETURNING {_CONFIG_COLS}"
                        ),
                        {"s": status, "i": config_id, "w": workspace_id},
                    )
                ).first()
        return _config(row) if row else None

    async def active_policies(self, workspace_id: str) -> list[StoredPolicy]:
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                rows = (
                    await conn.execute(
                        text(
                            f"SELECT {_POLICY_COLS} FROM routing_policies WHERE workspace_id = :w AND is_active ORDER BY alias"
                        ),
                        {"w": workspace_id},
                    )
                ).all()
        return [_policy(r) for r in rows]

    async def policy_versions(self, workspace_id: str, alias: str) -> list[StoredPolicy]:
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                rows = (
                    await conn.execute(
                        text(
                            f"SELECT {_POLICY_COLS} FROM routing_policies "
                            "WHERE workspace_id = :w AND alias = :a ORDER BY version DESC"
                        ),
                        {"w": workspace_id, "a": alias},
                    )
                ).all()
        return [_policy(r) for r in rows]

    async def put_policy(
        self,
        workspace_id: str,
        alias: str,
        routes: list[PolicyRoute],
        policy: RoutingPolicy,
        actor_id: str,
    ) -> StoredPolicy:
        """Create the next version and make it the single active one, atomically."""
        policy_id = f"rtp_{secrets.token_hex(8)}"
        with storage_guard():
            async with self._db.tenant(workspace_id) as conn:
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                    {"k": f"{workspace_id}/{alias}"},
                )
                version = (
                    await conn.execute(
                        text(
                            "SELECT coalesce(max(version), 0) + 1 FROM routing_policies WHERE workspace_id = :w AND alias = :a"
                        ),
                        {"w": workspace_id, "a": alias},
                    )
                ).scalar_one()
                await conn.execute(
                    text(
                        "UPDATE routing_policies SET is_active = false WHERE workspace_id = :w AND alias = :a AND is_active"
                    ),
                    {"w": workspace_id, "a": alias},
                )
                row = (
                    await conn.execute(
                        text(
                            f"INSERT INTO routing_policies (id, workspace_id, alias, version, is_active, routes, "
                            "max_attempts, max_retries_per_target, total_deadline_s, per_attempt_timeout_s, "
                            "fallback_on_auth_failure, created_by) "
                            "VALUES (:id, :w, :a, :v, true, CAST(:routes AS jsonb), :ma, :mr, :td, :pt, :fa, :by) "
                            f"RETURNING {_POLICY_COLS}"
                        ),
                        {
                            "id": policy_id,
                            "w": workspace_id,
                            "a": alias,
                            "v": version,
                            "routes": json.dumps(
                                [
                                    {"provider_config_id": r.provider_config_id, "model": r.model}
                                    for r in routes
                                ]
                            ),
                            "ma": policy.max_attempts,
                            "mr": policy.max_retries_per_target,
                            "td": policy.total_deadline_s,
                            "pt": policy.per_attempt_timeout_s,
                            "fa": policy.fallback_on_auth_failure,
                            "by": actor_id,
                        },
                    )
                ).one()
        return _policy(row)
