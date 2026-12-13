"""Async database access. Every tenant query runs inside a transaction that sets the
workspace GUC with `set_config(..., is_local=true)`, so the setting dies with the
transaction and can never leak across pooled connections. PostgreSQL RLS then
enforces isolation even if application code forgets a WHERE clause."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

_CONTEXT_KEYS = frozenset({"workspace_id", "user_id", "login_email", "session_hash", "key_prefix"})


class StorageError(Exception):
    """The database is unavailable or failed. Callers fail closed."""


@contextmanager
def storage_guard() -> Iterator[None]:
    """Map driver failures to StorageError. IntegrityError passes through for repos."""
    try:
        yield
    except IntegrityError:
        raise
    except (SQLAlchemyError, OSError):
        raise StorageError("storage unavailable") from None


class Database:
    def __init__(self, url: str, *, pool_size: int = 5) -> None:
        self._engine: AsyncEngine = create_async_engine(
            url, pool_size=pool_size, max_overflow=0, pool_pre_ping=True
        )

    @asynccontextmanager
    async def scoped(self, **context: str) -> AsyncIterator[AsyncConnection]:
        """Open a transaction with RLS context variables (transaction-local)."""
        if not context or not set(context) <= _CONTEXT_KEYS:
            raise ValueError("unsupported database context")
        async with self._engine.begin() as conn:
            for name, value in context.items():
                await conn.execute(
                    text("SELECT set_config(:n, :v, true)"), {"n": f"app.{name}", "v": value}
                )
            yield conn

    def tenant(self, workspace_id: str) -> AbstractAsyncContextManager[AsyncConnection]:
        if not workspace_id:
            raise ValueError("workspace_id is required")
        return self.scoped(workspace_id=workspace_id)

    def key_lookup(self, prefix: str) -> AbstractAsyncContextManager[AsyncConnection]:
        return self.scoped(key_prefix=prefix)

    async def ping(self) -> bool:
        try:
            async with self._engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        except (SQLAlchemyError, OSError):
            return False
        return True

    async def dispose(self) -> None:
        await self._engine.dispose()
