"""Database-enforced tenant isolation, checked as the unprivileged application role."""

from datetime import UTC, datetime

import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from relay.auth.keys import SCOPE_CHAT, ApiKeyService
from relay.db.engine import Database
from relay.db.repos import SqlKeyRepository, SqlUsageSink
from relay.usage.events import UsageEvent, UsageStatus
from tests.conftest import APP_URL, TABLES, WS_A, WS_B, owner_scalar

TENANT_TABLES = [
    "workspaces",
    "workspace_members",
    "api_keys",
    "usage_records",
    "budget_usage",
    "audit_events",
]


@pytest.fixture
async def seeded(db: Database, owner: AsyncEngine) -> dict[str, str]:
    svc = ApiKeyService(SqlKeyRepository(db), SecretStr("p" * 40))
    a = await svc.create_key(workspace_id=WS_A, scopes=frozenset({SCOPE_CHAT}))
    b = await svc.create_key(workspace_id=WS_B, scopes=frozenset({SCOPE_CHAT}))
    sink = SqlUsageSink(db)
    for ws, key, rid in ((WS_A, a.record.id, "req_a"), (WS_B, b.record.id, "req_b")):
        await sink.record(
            UsageEvent(
                rid, ws, key, "smart", UsageStatus.SUCCESS, datetime.now(UTC), 1.0, input_tokens=1
            )
        )
    async with owner.begin() as conn:
        for ws, key in ((WS_A, a.record.id), (WS_B, b.record.id)):
            await conn.execute(
                text("INSERT INTO users (id, email, password_hash) VALUES (:u, :e, 'x')"),
                {"u": f"u_{ws}", "e": f"{ws}@example.com"},
            )
            await conn.execute(
                text(
                    "INSERT INTO workspace_members (workspace_id, user_id, role) VALUES (:w, :u, 'owner')"
                ),
                {"w": ws, "u": f"u_{ws}"},
            )
            await conn.execute(
                text("INSERT INTO budget_usage VALUES (:w, :k, '2026-12', 5)"), {"w": ws, "k": key}
            )
            await conn.execute(
                text(
                    "INSERT INTO audit_events (id, workspace_id, action, outcome) VALUES (:i, :w, 'x', 'ok')"
                ),
                {"i": f"aud_{ws}", "w": ws},
            )
    return {
        "a_key": a.record.id,
        "b_key": b.record.id,
        "a_prefix": a.record.prefix,
        "b_prefix": b.record.prefix,
    }


async def test_rls_enabled_and_forced_on_every_tenant_table(owner: AsyncEngine) -> None:
    for table in TENANT_TABLES:
        enabled = await owner_scalar(
            owner, "SELECT relrowsecurity FROM pg_class WHERE relname = :t", t=table
        )
        forced = await owner_scalar(
            owner, "SELECT relforcerowsecurity FROM pg_class WHERE relname = :t", t=table
        )
        assert (enabled, forced) == (True, True), table


async def test_app_role_is_unprivileged(owner: AsyncEngine) -> None:
    assert (
        await owner_scalar(owner, "SELECT rolsuper FROM pg_roles WHERE rolname = 'relay_app'")
        is False
    )
    assert (
        await owner_scalar(owner, "SELECT rolbypassrls FROM pg_roles WHERE rolname = 'relay_app'")
        is False
    )
    for table in TENANT_TABLES:
        assert (
            await owner_scalar(
                owner, "SELECT tableowner FROM pg_tables WHERE tablename = :t", t=table
            )
            != "relay_app"
        )


async def test_no_workspace_context_means_no_rows(seeded: dict[str, str]) -> None:
    assert APP_URL
    engine = create_async_engine(APP_URL)
    async with engine.connect() as conn:
        for table in TENANT_TABLES:
            count = (await conn.execute(text(f"SELECT count(*) FROM {table}"))).scalar()  # noqa: S608
            assert count == 0, table
    await engine.dispose()


async def test_tenant_sees_only_its_own_rows(db: Database, seeded: dict[str, str]) -> None:
    for ws in (WS_A, WS_B):
        async with db.tenant(ws) as conn:
            for table in TENANT_TABLES:
                col = "id" if table == "workspaces" else "workspace_id"
                total = (await conn.execute(text(f"SELECT count(*) FROM {table}"))).scalar()  # noqa: S608
                foreign = (
                    await conn.execute(
                        text(f"SELECT count(*) FROM {table} WHERE {col} <> :w"), {"w": ws}
                    )  # noqa: S608
                ).scalar()
                assert (total, foreign) == (1, 0), (ws, table)


async def test_cannot_insert_into_another_workspace(db: Database, seeded: dict[str, str]) -> None:
    async with db.tenant(WS_A) as conn:
        with pytest.raises(DBAPIError, match="row-level security"):
            await conn.execute(
                text(
                    "INSERT INTO audit_events (id, workspace_id, action, outcome) VALUES ('evil', :w, 'x', 'ok')"
                ),
                {"w": WS_B},
            )


async def test_cannot_update_or_revoke_another_workspaces_key(
    db: Database, seeded: dict[str, str], owner: AsyncEngine
) -> None:
    repo = SqlKeyRepository(db)
    assert await repo.revoke(seeded["b_key"], WS_A) is False
    assert (
        await owner_scalar(owner, "SELECT status FROM api_keys WHERE id = :i", i=seeded["b_key"])
        == "active"
    )
    async with db.tenant(WS_A) as conn:
        result = await conn.execute(
            text("UPDATE api_keys SET status = 'revoked' WHERE id = :i"), {"i": seeded["b_key"]}
        )
        assert result.rowcount == 0


async def test_usage_and_audit_are_append_only(db: Database, seeded: dict[str, str]) -> None:
    for sql in (
        "UPDATE usage_records SET cost_micros = 0",
        "DELETE FROM usage_records",
        "UPDATE audit_events SET outcome = 'x'",
        "DELETE FROM audit_events",
        "DELETE FROM api_keys",
        "UPDATE api_keys SET key_hash = repeat('0', 64)",
        "UPDATE api_keys SET workspace_id = 'ws_b'",
    ):
        async with db.tenant(WS_A) as conn:
            with pytest.raises(DBAPIError, match="permission denied"):
                await conn.execute(text(sql))


async def test_key_lookup_exposes_only_the_presented_prefix(
    db: Database, seeded: dict[str, str]
) -> None:
    async with db.key_lookup(seeded["a_prefix"]) as conn:
        rows = (await conn.execute(text("SELECT id FROM api_keys"))).all()
        assert [r[0] for r in rows] == [seeded["a_key"]]
        assert (await conn.execute(text("SELECT count(*) FROM usage_records"))).scalar() == 0


async def test_workspace_setting_does_not_leak_through_the_pool(
    owner: AsyncEngine, seeded: dict[str, str]
) -> None:
    assert APP_URL
    single = Database(APP_URL, pool_size=1)
    async with single.tenant(WS_A) as conn:
        assert (await conn.execute(text("SELECT count(*) FROM api_keys"))).scalar() == 1
    async with single._engine.connect() as conn:  # noqa: SLF001 - same pooled connection, no context
        assert (await conn.execute(text("SELECT count(*) FROM api_keys"))).scalar() == 0
    await single.dispose()


@pytest.mark.parametrize(
    "payload",
    ["' OR '1'='1", "x'; DROP TABLE api_keys; --", "ws_a' OR workspace_id <> '", "%", "\x00"],
)
async def test_injection_payloads_are_inert(
    db: Database, seeded: dict[str, str], owner: AsyncEngine, payload: str
) -> None:
    repo = SqlKeyRepository(db)
    try:
        assert await repo.get_by_prefix(payload) is None
        assert await repo.list_for_workspace(payload) == []
        assert await repo.revoke(payload, payload) is False
    except Exception as exc:  # NUL bytes are rejected by the driver, never executed
        assert "\x00" in payload, exc
    assert await owner_scalar(owner, "SELECT count(*) FROM api_keys") == 2


async def test_all_expected_tables_exist(owner: AsyncEngine) -> None:
    for table in TABLES:
        assert await owner_scalar(owner, "SELECT to_regclass(:t)", t=f"public.{table}") is not None
