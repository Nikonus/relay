"""Alembic environment. Runs as the schema OWNER role, never as the app role."""

from __future__ import annotations

import asyncio
import os

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

url = os.environ.get("RELAY_DATABASE_OWNER_URL")
if not url:
    raise SystemExit("RELAY_DATABASE_OWNER_URL is required (postgresql+asyncpg://...)")


def _run(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=None)
    with context.begin_transaction():
        context.run_migrations()


async def _main() -> None:
    engine = create_async_engine(url, poolclass=pool.NullPool)
    async with engine.connect() as conn:
        await conn.run_sync(_run)
    await engine.dispose()


asyncio.run(_main())
