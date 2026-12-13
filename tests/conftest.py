"""PostgreSQL tests. Set RELAY_TEST_OWNER_URL and RELAY_TEST_APP_URL (asyncpg URLs) to run."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from relay.db.engine import Database

OWNER_URL = os.environ.get("RELAY_TEST_OWNER_URL")
APP_URL = os.environ.get("RELAY_TEST_APP_URL")
ROOT = Path(__file__).resolve().parents[1]
APP_PASSWORD = "app_pw"  # noqa: S105 - throwaway test-database credential

TABLES = [
    "audit_events",
    "budget_usage",
    "usage_records",
    "api_keys",
    "workspace_members",
    "workspaces",
    "users",
]
WS_A, WS_B = "ws_a", "ws_b"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if OWNER_URL and APP_URL:
        return
    skip = pytest.mark.skip(reason="RELAY_TEST_OWNER_URL / RELAY_TEST_APP_URL not set")
    for item in items:
        if {"migrated", "owner", "db"} & set(getattr(item, "fixturenames", ())):
            item.add_marker(skip)


async def _reset_schema() -> None:
    assert OWNER_URL
    engine = create_async_engine(OWNER_URL)
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    await engine.dispose()


async def _enable_app_login() -> None:
    assert OWNER_URL
    engine = create_async_engine(OWNER_URL)
    async with engine.begin() as conn:
        await conn.execute(text(f"ALTER ROLE relay_app LOGIN PASSWORD '{APP_PASSWORD}'"))
    await engine.dispose()


@pytest.fixture(scope="session")
def migrated() -> None:
    if not (OWNER_URL and APP_URL):
        pytest.skip("database URLs not configured")
    asyncio.run(_reset_schema())
    env = {**os.environ, "RELAY_DATABASE_OWNER_URL": OWNER_URL or ""}
    subprocess.run(  # noqa: S603
        [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT, env=env, check=True
    )
    asyncio.run(_enable_app_login())


@pytest.fixture
async def owner(migrated: None) -> AsyncIterator[AsyncEngine]:
    """Schema-owner connection (bypasses nothing it shouldn't, used only for seeding/inspection)."""
    assert OWNER_URL
    engine = create_async_engine(OWNER_URL)
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {', '.join(TABLES)} CASCADE"))
        for ws in (WS_A, WS_B):
            await conn.execute(
                text("INSERT INTO workspaces (id, name) VALUES (:i, :n)"),
                {"i": ws, "n": ws.upper()},
            )
    yield engine
    await engine.dispose()


@pytest.fixture
async def db(owner: AsyncEngine) -> AsyncIterator[Database]:
    assert APP_URL
    database = Database(APP_URL, pool_size=3)
    yield database
    await database.dispose()


async def owner_scalar(engine: AsyncEngine, sql: str, **params: Any) -> Any:
    async with engine.connect() as conn:
        return (await conn.execute(text(sql), params)).scalar()
