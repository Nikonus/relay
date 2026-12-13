import httpx
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from relay.auth.keys import SCOPE_CHAT
from relay.cli import create_key, create_workspace
from relay.core.config import Settings
from relay.main import build_app
from tests.conftest import APP_URL, OWNER_URL, owner_scalar

PEPPER = SecretStr("m" * 40)


async def test_cli_then_app_serves_a_real_request(owner: AsyncEngine) -> None:
    assert OWNER_URL and APP_URL
    await create_workspace(OWNER_URL, "ws_cli", "CLI")
    plaintext = await create_key(APP_URL, PEPPER, "ws_cli", frozenset({SCOPE_CHAT}))
    settings = Settings(key_pepper=PEPPER, database_url=SecretStr(APP_URL), mock_enabled=True)
    app = build_app(settings)
    async with app.router.lifespan_context(app):
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        assert (await client.get("/health/ready")).json() == {"status": "ready"}
        r = await client.post(
            "/v1/chat/completions",
            json={"model": "mock-small", "messages": [{"role": "user", "content": "hello"}]},
            headers={"Authorization": f"Bearer {plaintext}"},
        )
        assert r.status_code == 200
        assert r.json()["choices"][0]["message"]["content"] == "mock:hello"
        await client.aclose()
    assert (
        await owner_scalar(
            owner, "SELECT count(*) FROM usage_records WHERE workspace_id = 'ws_cli'"
        )
        == 1
    )


def test_app_requires_database_url() -> None:
    import pytest

    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        build_app(Settings(key_pepper=PEPPER))
