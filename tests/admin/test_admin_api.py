"""Admin API against real PostgreSQL: sessions, CSRF, roles, audit, tenant isolation."""

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from relay.admin.router import build_admin_router
from relay.admin.security import hash_password, verify_password
from relay.admin.service import AdminAuth
from relay.admin.store import AdminStore
from relay.auth.keys import SCOPE_CHAT, ApiKeyService
from relay.cli import create_user
from relay.core.config import Settings
from relay.db.engine import Database
from relay.db.repos import SqlBudgetLedger, SqlKeyRepository, SqlUsageSink
from relay.gateway.app import create_app
from relay.gateway.chat import ChatService
from relay.policy.counters import InMemoryCounterStore
from relay.policy.engine import PolicyEngine
from relay.policy.pricing import PricingCache, PricingStore
from relay.providers.mock import MockAdapter
from relay.routing.models import ModelAlias, Target
from relay.routing.resolver import DbRoutingResolver
from relay.routing.store import RoutingStore
from relay.usage.events import UsageEvent, UsageStatus
from tests.conftest import OWNER_URL, WS_A, WS_B, owner_scalar

PEPPER = SecretStr("a" * 40)
PW = "correct-horse-battery-1"
JSON_CHAT = {"model": "mock-small", "messages": [{"role": "user", "content": "private zebra"}]}


@dataclass
class Env:
    app: Any
    db: Database
    owner: AsyncEngine
    keys: ApiKeyService
    sink: SqlUsageSink
    store: AdminStore
    clients: list[httpx.AsyncClient]

    def client(self) -> httpx.AsyncClient:
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://t")
        self.clients.append(c)
        return c

    async def user(self, email: str, ws: str, role: str) -> str:
        assert OWNER_URL
        return await create_user(OWNER_URL, email, PW, ws, role)

    async def login(self, email: str, ws: str | None = None) -> tuple[httpx.AsyncClient, str]:
        c = self.client()
        r = await c.post(
            "/admin/auth/login", json={"email": email, "password": PW, "workspace_id": ws}
        )
        assert r.status_code == 200, r.text
        return c, r.json()["csrf_token"]


@pytest.fixture
async def make_env(db: Database, owner: AsyncEngine) -> AsyncIterator[Callable[..., Env]]:
    envs: list[Env] = []

    def factory(**settings_kw: Any) -> Env:
        kw = {
            "cookie_secure": False,
            "login_ip_limit": 1000,
            "login_account_limit": 1000,
            **settings_kw,
        }
        settings = Settings(key_pepper=PEPPER, **kw)
        keys = ApiKeyService(SqlKeyRepository(db), PEPPER)
        store = AdminStore(db)
        auth = AdminAuth(
            store,
            InMemoryCounterStore(),
            ttl_s=settings.session_ttl_s,
            ip_limit=settings.login_ip_limit,
            account_limit=settings.login_account_limit,
        )
        mock = MockAdapter()
        routing = DbRoutingResolver(
            RoutingStore(db),
            static_adapters={"mock": mock},
            static_aliases={
                "mock-small": ModelAlias("mock-small", (Target("mock", "mock-small"),))
            },
        )
        sink = SqlUsageSink(db)
        engine = PolicyEngine(InMemoryCounterStore(), SqlBudgetLedger(db))
        chat = ChatService(routing=routing, policy=engine, usage=sink)
        router = build_admin_router(
            settings=settings,
            store=store,
            auth=auth,
            keys=keys,
            routing_store=RoutingStore(db),
            resolver=routing,
            pricing_store=PricingStore(db),
            pricing_cache=PricingCache(PricingStore(db)),
            chat=chat,
        )
        app = create_app(
            settings=settings,
            keys=keys,
            routing=routing,
            policy=engine,
            usage=sink,
            chat=chat,
            admin_router=router,
        )
        env = Env(app, db, owner, keys, sink, store, [])
        envs.append(env)
        return env

    yield factory
    for env in envs:
        for c in env.clients:
            await c.aclose()


def h(csrf: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf}


# ---- passwords ----------------------------------------------------------------


def test_password_hashing() -> None:
    hashed = hash_password(PW)
    assert PW not in hashed and hashed.startswith("$argon2")
    assert verify_password(hashed, PW) is True
    assert verify_password(hashed, "wrong-password-123") is False
    assert verify_password(None, PW) is False
    with pytest.raises(ValueError):
        hash_password("short")


# ---- login --------------------------------------------------------------------


async def test_login_sets_hardened_cookie_and_leaks_nothing(make_env: Callable[..., Env]) -> None:
    env = make_env(cookie_secure=True)
    await env.user("owner@a.test", WS_A, "owner")
    r = await env.client().post("/admin/auth/login", json={"email": "Owner@A.test", "password": PW})
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    for flag in ("httponly", "secure", "samesite=strict", "path=/admin"):
        assert flag in cookie
    assert set(r.json()) == {"csrf_token", "user", "workspace_id", "role"}
    assert "argon2" not in r.text and "password" not in r.text.lower().replace('"password"', "")
    assert r.json()["role"] == "owner" and r.json()["workspace_id"] == WS_A


async def test_failed_logins_are_indistinguishable(
    make_env: Callable[..., Env], owner: AsyncEngine
) -> None:
    env = make_env()
    uid = await env.user("real@a.test", WS_A, "admin")
    await env.user("off@a.test", WS_A, "admin")
    async with owner.begin() as conn:
        await conn.execute(text("UPDATE users SET status = 'disabled' WHERE email = 'off@a.test'"))
    attempts = [
        {"email": "real@a.test", "password": "wrong-password-123"},
        {"email": "nobody@a.test", "password": PW},
        {"email": "off@a.test", "password": PW},
        {"email": "real@a.test", "password": PW, "workspace_id": WS_B},  # not a member
    ]
    seen = set()
    for body in attempts:
        r = await env.client().post("/admin/auth/login", json=body)
        assert r.status_code == 401
        seen.add((r.json()["error"]["code"], r.json()["error"]["message"]))
        assert "set-cookie" not in r.headers
    assert len(seen) == 1
    assert uid


async def test_login_rate_limited_per_account_and_per_ip(make_env: Callable[..., Env]) -> None:
    env = make_env(login_account_limit=3, login_ip_limit=1000)
    await env.user("rl@a.test", WS_A, "admin")
    c = env.client()
    codes = [
        (
            await c.post(
                "/admin/auth/login", json={"email": "rl@a.test", "password": "bad-password-123"}
            )
        ).status_code
        for _ in range(4)
    ]
    assert codes == [401, 401, 401, 429]
    blocked = await c.post("/admin/auth/login", json={"email": "rl@a.test", "password": PW})
    assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) >= 1

    env2 = make_env(login_ip_limit=2, login_account_limit=1000)
    c2 = env2.client()
    codes = [
        (
            await c2.post("/admin/auth/login", json={"email": f"u{i}@a.test", "password": PW})
        ).status_code
        for i in range(3)
    ]
    assert codes == [401, 401, 429]


async def test_login_validates_body_and_rejects_foreign_origin(
    make_env: Callable[..., Env],
) -> None:
    env = make_env()
    c = env.client()
    assert (
        await c.post("/admin/auth/login", json={"email": "nope", "password": "x"})
    ).status_code == 400
    assert (
        await c.post(
            "/admin/auth/login", json={"email": "a@b.co", "password": "x", "role": "owner"}
        )
    ).status_code == 400
    r = await c.post(
        "/admin/auth/login",
        json={"email": "a@b.co", "password": "x"},
        headers={"Origin": "https://evil.example"},
    )
    assert (r.status_code, r.json()["error"]["code"]) == (403, "origin_not_allowed")


# ---- Google sign-in ------------------------------------------------------------


async def test_google_login_creates_workspace_and_reuses_relay_session(
    make_env: Callable[..., Env], monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_env(google_client_id="relay-google-client")
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    class FakeJwks:
        def __init__(self, _url: str) -> None:
            pass

        def get_signing_key_from_jwt(self, _token: str) -> SimpleNamespace:
            return SimpleNamespace(key=private_key.public_key())

    monkeypatch.setattr("relay.admin.router.PyJWKClient", FakeJwks)
    client = env.client()
    nonce_response = await client.get("/admin/auth/google/nonce")
    assert nonce_response.status_code == 200
    nonce = nonce_response.json()["nonce"]
    now = int(datetime.now(UTC).timestamp())
    credential = jwt.encode(
        {
            "iss": "https://accounts.google.com",
            "aud": "relay-google-client",
            "exp": now + 600,
            "iat": now,
            "sub": "google-subject-001",
            "email": "google.user@gmail.com",
            "email_verified": True,
            "name": "Google User",
            "nonce": nonce,
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "test-key"},
    )

    response = await client.post("/admin/auth/google", json={"credential": credential})
    assert response.status_code == 200, response.text
    assert response.json()["user"]["email"] == "google.user@gmail.com"
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/admin" in cookie
    assert "relay_google_nonce" in response.headers.get("set-cookie", "")
    me = await client.get("/admin/me")
    assert me.status_code == 200
    assert me.json()["workspace"]["name"] == "Google User Workspace"
    linked = await env.store.find_user_by_google_subject(
        "google-subject-001", "google.user@gmail.com"
    )
    assert linked is not None and linked.email == "google.user@gmail.com"


async def test_google_login_rejects_a_mismatched_nonce(
    make_env: Callable[..., Env], monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_env(google_client_id="relay-google-client")
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    class FakeJwks:
        def __init__(self, _url: str) -> None:
            pass

        def get_signing_key_from_jwt(self, _token: str) -> SimpleNamespace:
            return SimpleNamespace(key=private_key.public_key())

    monkeypatch.setattr("relay.admin.router.PyJWKClient", FakeJwks)
    client = env.client()
    nonce_response = await client.get("/admin/auth/google/nonce")
    assert nonce_response.status_code == 200
    now = int(datetime.now(UTC).timestamp())
    credential = jwt.encode(
        {
            "iss": "https://accounts.google.com",
            "aud": "relay-google-client",
            "exp": now + 600,
            "iat": now,
            "sub": "google-subject-002",
            "email": "other.user@gmail.com",
            "email_verified": True,
            "nonce": "not-the-browser-nonce",
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "test-key"},
    )
    response = await client.post("/admin/auth/google", json={"credential": credential})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_google_nonce"


# ---- default deny, sessions ----------------------------------------------------


async def test_every_admin_route_requires_a_session(make_env: Callable[..., Env]) -> None:
    env = make_env()
    c = env.client()
    checked = 0
    for path, methods in env.app.openapi()["paths"].items():
        if not path.startswith("/admin") or path in {
            "/admin/auth/login",
            "/admin/auth/register",
            "/admin/auth/google",
            "/admin/auth/google/nonce",
        }:
            continue
        for method in methods:
            url = path.replace("{key_id}", "x").replace("{request_id}", "x")
            r = await c.request(method.upper(), url, json={})
            assert r.status_code == 401, (method, path)
            assert r.json()["error"]["code"] == "not_authenticated"
            checked += 1
    assert checked >= 9


async def test_logout_invalidates_session(make_env: Callable[..., Env]) -> None:
    env = make_env()
    await env.user("lo@a.test", WS_A, "admin")
    c, csrf = await env.login("lo@a.test")
    assert (await c.get("/admin/me")).status_code == 200
    token = c.cookies.get("relay_session")
    assert (await c.post("/admin/auth/logout")).status_code == 403  # CSRF required
    assert (await c.post("/admin/auth/logout", headers=h(csrf))).status_code == 200
    stolen = env.client()
    stolen.cookies.set("relay_session", token or "", path="/admin")
    assert (await stolen.get("/admin/me")).status_code == 401


async def test_expired_session_rejected(make_env: Callable[..., Env], owner: AsyncEngine) -> None:
    env = make_env()
    await env.user("ex@a.test", WS_A, "admin")
    c, _ = await env.login("ex@a.test")
    async with owner.begin() as conn:
        await conn.execute(text("UPDATE sessions SET expires_at = now() - interval '1 second'"))
    assert (await c.get("/admin/me")).status_code == 401


async def test_forged_and_garbage_cookies_rejected(make_env: Callable[..., Env]) -> None:
    env = make_env()
    for value in ("", "x", "a" * 43, "../../etc/passwd", "' OR '1'='1"):
        c = env.client()
        c.cookies.set("relay_session", value, path="/admin")
        assert (await c.get("/admin/me")).status_code == 401


async def test_membership_removed_mid_session_revokes_access(
    make_env: Callable[..., Env], owner: AsyncEngine
) -> None:
    env = make_env()
    await env.user("gone@a.test", WS_A, "admin")
    c, _ = await env.login("gone@a.test")
    async with owner.begin() as conn:
        await conn.execute(
            text("DELETE FROM workspace_members WHERE workspace_id = :w"), {"w": WS_A}
        )
    assert (await c.get("/admin/api-keys")).status_code == 401


async def test_role_change_applies_immediately(
    make_env: Callable[..., Env], owner: AsyncEngine
) -> None:
    env = make_env()
    await env.user("dem@a.test", WS_A, "admin")
    c, csrf = await env.login("dem@a.test")
    async with owner.begin() as conn:
        await conn.execute(text("UPDATE workspace_members SET role = 'viewer'"))
    r = await c.post("/admin/api-keys", json={"name": "k"}, headers=h(csrf))
    assert (r.status_code, r.json()["error"]["code"]) == (403, "forbidden")


# ---- CSRF / origin ------------------------------------------------------------


async def test_csrf_and_origin_enforced_on_mutations(make_env: Callable[..., Env]) -> None:
    env = make_env()
    await env.user("cs@a.test", WS_A, "admin")
    c, csrf = await env.login("cs@a.test")
    body = {"name": "k"}
    assert (await c.post("/admin/api-keys", json=body)).json()["error"]["code"] == "csrf_failed"
    assert (await c.post("/admin/api-keys", json=body, headers=h("wrong"))).json()["error"][
        "code"
    ] == "csrf_failed"
    evil = await c.post(
        "/admin/api-keys", json=body, headers={**h(csrf), "Origin": "https://evil.example"}
    )
    assert evil.json()["error"]["code"] == "origin_not_allowed"
    ok = await c.post("/admin/api-keys", json=body, headers={**h(csrf), "Origin": "http://t"})
    assert ok.status_code == 201
    assert (await c.get("/admin/api-keys")).status_code == 200  # safe methods need no CSRF token


async def test_csrf_token_is_bound_to_its_session(make_env: Callable[..., Env]) -> None:
    env = make_env()
    await env.user("s1@a.test", WS_A, "admin")
    await env.user("s2@a.test", WS_A, "admin")
    c1, _ = await env.login("s1@a.test")
    _, csrf2 = await env.login("s2@a.test")
    r = await c1.post("/admin/api-keys", json={"name": "k"}, headers=h(csrf2))
    assert r.json()["error"]["code"] == "csrf_failed"


# ---- roles --------------------------------------------------------------------


async def test_viewer_can_read_but_not_mutate_and_denials_are_audited(
    make_env: Callable[..., Env], owner: AsyncEngine
) -> None:
    env = make_env()
    await env.user("v@a.test", WS_A, "viewer")
    c, csrf = await env.login("v@a.test")
    for path in (
        "/admin/api-keys",
        "/admin/usage",
        "/admin/requests",
        "/admin/providers",
        "/admin/me",
    ):
        assert (await c.get(path)).status_code == 200, path
    assert (await c.get("/admin/audit")).status_code == 403
    r = await c.post("/admin/api-keys", json={"name": "k"}, headers=h(csrf))
    assert (r.status_code, r.json()["error"]["code"]) == (403, "forbidden")
    assert (await c.post("/admin/api-keys/x/revoke", headers=h(csrf))).status_code == 403
    denied = await owner_scalar(
        owner,
        "SELECT count(*) FROM audit_events WHERE action = 'admin.denied' AND outcome = 'denied'",
    )
    assert denied == 3
    assert await owner_scalar(owner, "SELECT count(*) FROM api_keys") == 0


# ---- key lifecycle ------------------------------------------------------------


async def test_key_lifecycle_and_credential_separation(make_env: Callable[..., Env]) -> None:
    env = make_env()
    await env.user("k@a.test", WS_A, "owner")
    c, csrf = await env.login("k@a.test")
    r = await c.post(
        "/admin/api-keys",
        json={
            "name": "ci",
            "scopes": ["chat:completions"],
            "rate_limit": {"requests": 5, "window_s": 60},
            "budget": {"ceiling_micros": 1000},
            "expires_in_days": 30,
        },
        headers=h(csrf),
    )
    assert r.status_code == 201
    created = r.json()
    plaintext = created["plaintext"]
    assert plaintext.startswith("rl_") and created["name"] == "ci" and created["status"] == "active"

    listed = (await c.get("/admin/api-keys")).json()["data"]
    assert [k["id"] for k in listed] == [created["id"]]
    assert (
        plaintext not in str(listed)
        and "key_hash" not in str(listed)
        and "plaintext" not in str(listed)
    )
    assert listed[0]["rate_limit"] == {"requests": 5, "window_s": 60}

    gw = env.client()
    ok = await gw.post(
        "/v1/chat/completions", json=JSON_CHAT, headers={"Authorization": f"Bearer {plaintext}"}
    )
    assert ok.status_code == 200
    # credential systems are separate
    assert (
        await gw.get("/admin/me", headers={"Authorization": f"Bearer {plaintext}"})
    ).status_code == 401
    session_only = env.client()
    session_only.cookies.set("relay_session", c.cookies.get("relay_session") or "", path="/")
    assert (await session_only.post("/v1/chat/completions", json=JSON_CHAT)).status_code == 401

    revoked = await c.post(f"/admin/api-keys/{created['id']}/revoke", headers=h(csrf))
    assert revoked.json() == {"id": created["id"], "status": "revoked"}
    again = await c.post(f"/admin/api-keys/{created['id']}/revoke", headers=h(csrf))
    assert again.status_code == 200
    blocked = await gw.post(
        "/v1/chat/completions", json=JSON_CHAT, headers={"Authorization": f"Bearer {plaintext}"}
    )
    assert blocked.json()["error"]["code"] == "api_key_revoked"
    assert (await c.post("/admin/api-keys/key_nope/revoke", headers=h(csrf))).status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"name": ""},
        {"name": "x", "scopes": ["admin:*"]},
        {"name": "x", "scopes": []},
        {"name": "x", "extra": 1},
        {"name": "x", "rate_limit": {"requests": 0, "window_s": 1}},
        {"name": "x", "expires_in_days": 0},
        {"name": "x", "budget": {"ceiling_micros": -1}},
        {"name": "x", "workspace_id": WS_B},
        {"name": "x" * 101},
    ],
)
async def test_create_key_validation(make_env: Callable[..., Env], body: dict[str, Any]) -> None:
    env = make_env()
    await env.user("val@a.test", WS_A, "admin")
    c, csrf = await env.login("val@a.test")
    r = await c.post("/admin/api-keys", json=body, headers=h(csrf))
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"


async def test_idempotent_create_returns_one_key(make_env: Callable[..., Env]) -> None:
    env = make_env()
    await env.user("id@a.test", WS_A, "admin")
    c, csrf = await env.login("id@a.test")
    headers = {**h(csrf), "Idempotency-Key": "retry-abc-12345"}
    first = await c.post("/admin/api-keys", json={"name": "k"}, headers=headers)
    second = await c.post("/admin/api-keys", json={"name": "k"}, headers=headers)
    assert (first.status_code, second.status_code) == (201, 200)
    assert second.headers["idempotent-replay"] == "true" and second.json()["plaintext"] is None
    assert first.json()["id"] == second.json()["id"]
    assert len((await c.get("/admin/api-keys")).json()["data"]) == 1
    assert (
        await c.post(
            "/admin/api-keys", json={"name": "k"}, headers={**h(csrf), "Idempotency-Key": "short"}
        )
    ).status_code == 400


async def test_idempotent_create_is_safe_under_concurrency(make_env: Callable[..., Env]) -> None:
    env = make_env()
    await env.user("cc@a.test", WS_A, "admin")
    c, csrf = await env.login("cc@a.test")
    headers = {**h(csrf), "Idempotency-Key": "parallel-key-9999"}
    results = await asyncio.gather(
        *(c.post("/admin/api-keys", json={"name": "k"}, headers=headers) for _ in range(5))
    )
    assert all(r.status_code in (200, 201) for r in results)
    assert len({r.json()["id"] for r in results}) == 1
    keys = (await c.get("/admin/api-keys")).json()["data"]
    assert [k["status"] for k in keys].count("active") == 1


# ---- tenant isolation ---------------------------------------------------------


async def seed_usage(env: Env, ws: str, key_id: str, n: int, provider: str = "mock") -> list[str]:
    ids = []
    base = datetime.now(UTC) - timedelta(minutes=n + 1)
    for i in range(n):
        rid = f"req_{ws}_{i}"
        ids.append(rid)
        await env.sink.record(
            UsageEvent(
                rid,
                ws,
                key_id,
                "mock-small",
                UsageStatus.SUCCESS if i % 2 == 0 else UsageStatus.ERROR,
                base + timedelta(minutes=i),
                10.0 + i,
                provider=provider,
                model="m",
                input_tokens=2,
                output_tokens=3,
                cost_micros=7,
                fallback_used=i == 0,
            )
        )
    return ids


async def test_cross_tenant_access_fails_closed(make_env: Callable[..., Env]) -> None:
    env = make_env()
    await env.user("a@a.test", WS_A, "owner")
    await env.user("b@b.test", WS_B, "owner")
    key_a = (await env.keys.create_key(workspace_id=WS_A, scopes=frozenset({SCOPE_CHAT}))).record
    key_b = (await env.keys.create_key(workspace_id=WS_B, scopes=frozenset({SCOPE_CHAT}))).record
    ids_a = await seed_usage(env, WS_A, key_a.id, 3)
    ids_b = await seed_usage(env, WS_B, key_b.id, 4)

    ca, csrf_a = await env.login("a@a.test")
    assert [k["id"] for k in (await ca.get("/admin/api-keys")).json()["data"]] == [key_a.id]
    assert {r["request_id"] for r in (await ca.get("/admin/requests")).json()["data"]} == set(ids_a)
    assert (await ca.get(f"/admin/requests/{ids_b[0]}")).status_code == 404
    assert (await ca.get(f"/admin/requests/{ids_a[0]}")).status_code == 200
    assert (await ca.get(f"/admin/requests?key_id={key_b.id}")).json()["data"] == []
    total = sum(r["requests"] for r in (await ca.get("/admin/usage")).json()["data"])
    assert total == 3
    assert (
        await ca.post(f"/admin/api-keys/{key_b.id}/revoke", headers=h(csrf_a))
    ).status_code == 404
    stored = await env.keys._repo.get_by_prefix(key_b.prefix)  # noqa: SLF001
    assert stored is not None and stored.status.value == "active"
    assert all(e["action"] != "x" for e in (await ca.get("/admin/audit")).json()["data"])


async def test_workspace_choice_at_login_requires_membership(make_env: Callable[..., Env]) -> None:
    env = make_env()
    await env.user("multi@a.test", WS_A, "admin")
    r = await env.client().post(
        "/admin/auth/login", json={"email": "multi@a.test", "password": PW, "workspace_id": WS_B}
    )
    assert r.status_code == 401


# ---- usage / requests ---------------------------------------------------------


async def test_usage_summary_and_validation(make_env: Callable[..., Env]) -> None:
    env = make_env()
    await env.user("u@a.test", WS_A, "viewer")
    key = (await env.keys.create_key(workspace_id=WS_A, scopes=frozenset({SCOPE_CHAT}))).record
    await seed_usage(env, WS_A, key.id, 6)
    c, _ = await env.login("u@a.test")
    data = (await c.get("/admin/usage?group_by=provider&bucket=day")).json()
    assert data["cost_is_estimate"] is True
    row = data["data"][0]
    assert (row["requests"], row["successes"], row["errors"], row["fallbacks"]) == (6, 3, 3, 1)
    assert (row["input_tokens"], row["output_tokens"], row["cost_micros"], row["dimension"]) == (
        12,
        18,
        42,
        "mock",
    )
    assert row["p95_latency_ms"] is not None
    by_key = (await c.get("/admin/usage?group_by=key")).json()["data"]
    assert by_key[0]["dimension"] == key.id
    for query in ("group_by=password", "bucket=year", "from=garbage"):
        assert (await c.get(f"/admin/usage?{query}")).status_code == 400, query
    now = datetime.now(UTC)
    for params in (
        {"from": now.isoformat(), "to": (now - timedelta(days=1)).isoformat()},
        {"from": (now - timedelta(days=200)).isoformat(), "to": now.isoformat()},
    ):
        r = await c.get("/admin/usage", params=params)
        assert (r.status_code, r.json()["error"]["code"]) == (400, "invalid_range")


async def test_requests_pagination_filters_and_redaction(make_env: Callable[..., Env]) -> None:
    env = make_env()
    await env.user("p@a.test", WS_A, "viewer")
    key = (await env.keys.create_key(workspace_id=WS_A, scopes=frozenset({SCOPE_CHAT}))).record
    ids = await seed_usage(env, WS_A, key.id, 5)
    c, _ = await env.login("p@a.test")
    seen: list[str] = []
    cursor = None
    for _ in range(5):
        r = await c.get(
            "/admin/requests", params={"limit": 2, **({"cursor": cursor} if cursor else {})}
        )
        page = r.json()
        seen += [x["request_id"] for x in page["data"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert seen == list(reversed(ids))
    errors = (await c.get("/admin/requests?status=error")).json()["data"]
    assert {e["status"] for e in errors} == {"error"} and len(errors) == 2
    sample = (await c.get(f"/admin/requests/{ids[0]}")).json()
    assert "prompt" not in sample and "output" not in sample and "content" not in str(sample.keys())
    assert sample["cost_source"] == "estimate" and sample["attempts"] == []
    assert (await c.get("/admin/requests?cursor=garbage")).json()["error"][
        "code"
    ] == "invalid_cursor"
    assert (await c.get("/admin/requests?limit=1000")).status_code == 400
    assert (await c.get("/admin/requests?status=weird")).status_code == 400


async def test_real_gateway_traffic_appears_in_admin_views_without_prompt(
    make_env: Callable[..., Env], owner: AsyncEngine
) -> None:
    env = make_env()
    await env.user("t@a.test", WS_A, "admin")
    c, csrf = await env.login("t@a.test")
    key = (await c.post("/admin/api-keys", json={"name": "t"}, headers=h(csrf))).json()
    gw = await env.client().post(
        "/v1/chat/completions",
        json=JSON_CHAT,
        headers={"Authorization": f"Bearer {key['plaintext']}"},
    )
    detail = (await c.get(f"/admin/requests/{gw.headers['x-request-id']}")).json()
    assert detail["status"] == "success" and detail["key_id"] == key["id"]
    assert "zebra" not in str((await c.get("/admin/requests")).json())


# ---- providers, audit, headers --------------------------------------------------


async def test_providers_empty_until_configured(make_env: Callable[..., Env]) -> None:
    env = make_env()
    await env.user("pr@a.test", WS_A, "viewer")
    c, _ = await env.login("pr@a.test")
    assert (await c.get("/admin/providers")).json() == {"data": []}


async def test_audit_trail_covers_auth_and_mutations_without_secrets(
    make_env: Callable[..., Env], owner: AsyncEngine
) -> None:
    env = make_env()
    await env.user("au@a.test", WS_A, "owner")
    bad = await env.client().post(
        "/admin/auth/login", json={"email": "au@a.test", "password": "wrong-password-123"}
    )
    c, csrf = await env.login("au@a.test")
    created = await c.post("/admin/api-keys", json={"name": "k"}, headers=h(csrf))
    rid_create = created.headers["x-request-id"]
    await c.post(f"/admin/api-keys/{created.json()['id']}/revoke", headers=h(csrf))
    events = (await c.get("/admin/audit")).json()["data"]
    actions = {(e["action"], e["outcome"]) for e in events}
    assert {
        ("auth.login", "success"),
        ("api_key.create", "success"),
        ("api_key.revoke", "success"),
    } <= actions
    create_event = next(e for e in events if e["action"] == "api_key.create")
    assert (
        create_event["correlation_id"] == rid_create
        and create_event["target"] == created.json()["id"]
    )
    assert create_event["actor_id"] is not None
    # failed login is recorded without a tenant, with no raw email or password
    failed = await owner_scalar(
        owner,
        "SELECT count(*) FROM audit_events WHERE action = 'auth.login' AND outcome = 'failure' AND workspace_id IS NULL",
    )
    assert failed == 1 and bad.headers["x-request-id"]
    dump = await owner_scalar(owner, "SELECT string_agg(t::text, ' ') FROM audit_events t")
    for secret in (PW, "wrong-password-123", created.json()["plaintext"], "au@a.test"):
        assert secret not in dump


async def test_admin_responses_carry_security_headers(make_env: Callable[..., Env]) -> None:
    env = make_env()
    r = await env.client().get("/admin/me")
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-request-id"].startswith("req_")


# ---- public registration -------------------------------------------------------


async def test_public_registration_creates_an_isolated_owner_workspace(
    make_env: Callable[..., Env],
) -> None:
    env = make_env()
    c = env.client()
    response = await c.post(
        "/admin/auth/register",
        json={
            "email": "new-user@example.com",
            "password": "correct-horse-battery-2",
            "workspace_name": "New User Workspace",
        },
    )
    assert response.status_code == 201, response.text
    data = response.json()
    assert data["user"]["email"] == "new-user@example.com"
    assert data["role"] == "owner"
    assert data["workspace_id"].startswith("ws_")
    assert "set-cookie" in response.headers
    assert "password_hash" not in response.text and "correct-horse" not in response.text
    me = await c.get("/admin/me")
    assert me.status_code == 200
    assert me.json()["workspace_id"] == data["workspace_id"]

    duplicate = await env.client().post(
        "/admin/auth/register",
        json={
            "email": "NEW-USER@example.com",
            "password": "correct-horse-battery-3",
            "workspace_name": "Duplicate Workspace",
        },
    )
    assert duplicate.status_code == 409


async def test_two_public_signups_cannot_access_each_others_workspace_data(
    make_env: Callable[..., Env],
) -> None:
    env = make_env()

    async def register(email: str, workspace_name: str) -> tuple[Any, str]:
        client = env.client()
        response = await client.post(
            "/admin/auth/register",
            json={
                "email": email,
                "password": "correct-horse-battery-2",
                "workspace_name": workspace_name,
            },
        )
        assert response.status_code == 201, response.text
        return client, response.json()["csrf_token"]

    first, first_csrf = await register("first-owner@example.com", "First Workspace")
    second, second_csrf = await register("second-owner@example.com", "Second Workspace")

    first_me = (await first.get("/admin/me")).json()
    second_me = (await second.get("/admin/me")).json()
    assert first_me["workspace_id"] != second_me["workspace_id"]

    first_key_response = await first.post(
        "/admin/api-keys", json={"name": "first-only"}, headers=h(first_csrf)
    )
    second_key_response = await second.post(
        "/admin/api-keys", json={"name": "second-only"}, headers=h(second_csrf)
    )
    assert first_key_response.status_code == second_key_response.status_code == 201
    first_key = first_key_response.json()
    second_key = second_key_response.json()

    first_keys = (await first.get("/admin/api-keys")).json()["data"]
    second_keys = (await second.get("/admin/api-keys")).json()["data"]
    assert [item["id"] for item in first_keys] == [first_key["id"]]
    assert [item["id"] for item in second_keys] == [second_key["id"]]

    cross_workspace_revoke = await first.post(
        f"/admin/api-keys/{second_key['id']}/revoke", headers=h(first_csrf)
    )
    assert cross_workspace_revoke.status_code == 404
