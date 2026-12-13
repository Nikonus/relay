import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from relay.admin.router import build_admin_router  # noqa: F401
from relay.cli import create_user, purge_sessions, seed_demo
from tests.conftest import APP_URL, OWNER_URL, owner_scalar


async def test_seed_demo_is_labelled_and_synthetic(owner: AsyncEngine) -> None:
    assert OWNER_URL and APP_URL
    n = await seed_demo(OWNER_URL, APP_URL, SecretStr("s" * 40))
    assert n == 240
    assert await owner_scalar(owner, "SELECT is_demo FROM workspaces WHERE id = 'demo'") is True
    assert "synthetic" in await owner_scalar(owner, "SELECT name FROM workspaces WHERE id = 'demo'")
    assert (
        await owner_scalar(
            owner,
            "SELECT count(*) FROM usage_records WHERE workspace_id = 'demo' AND request_id NOT LIKE 'req_demo_%'",
        )
        == 0
    )
    with pytest.raises(Exception):  # noqa: B017 - second seed must not duplicate the workspace
        await seed_demo(OWNER_URL, APP_URL, SecretStr("s" * 40))


async def test_purge_sessions_removes_only_expired(owner: AsyncEngine) -> None:
    from sqlalchemy import text

    assert OWNER_URL
    uid = await create_user(OWNER_URL, "p@a.test", "correct-horse-battery-1", "ws_a", "owner")
    async with owner.begin() as conn:
        for i, delta in enumerate((-3600, 3600)):
            await conn.execute(
                text(
                    "INSERT INTO sessions (token_hash, user_id, workspace_id, csrf_hash, expires_at) VALUES (:t, :u, 'ws_a', :c, now() + make_interval(secs => :d))"
                ),
                {"t": f"{i}" * 64, "u": uid, "c": "a" * 64, "d": delta},
            )
    assert await purge_sessions(OWNER_URL) == 1
    assert await owner_scalar(owner, "SELECT count(*) FROM sessions") == 1
    _ = httpx
