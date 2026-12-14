"""Database-driven routing: provider configs, versioned policies, per-workspace resolution."""

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from relay.admin.router import build_admin_router
from relay.admin.service import AdminAuth
from relay.admin.store import AdminStore
from relay.auth.keys import ApiKeyService
from relay.benchmark.runner import BenchmarkRunner
from relay.benchmark.store import BenchmarkStore
from relay.cli import create_user
from relay.core.config import Settings
from relay.core.errors import ErrorClass
from relay.db.engine import Database
from relay.db.repos import SqlBudgetLedger, SqlKeyRepository, SqlUsageSink
from relay.gateway.app import create_app
from relay.gateway.chat import ChatService
from relay.policy.counters import InMemoryCounterStore
from relay.policy.engine import PolicyEngine
from relay.policy.pricing import PricingCache, PricingStore
from relay.providers.groq import DEFAULT_BASE_URL
from relay.providers.mock import MockAdapter
from relay.routing.models import ModelAlias, Target
from relay.routing.resolver import DbRoutingResolver
from relay.routing.store import RoutingStore
from tests.conftest import OWNER_URL, WS_A, WS_B, owner_scalar

PEPPER = SecretStr("r" * 40)
PW = "correct-horse-battery-1"
REF_A, REF_B = "RELAY_PROVIDER_SECRET_GROQ_A", "RELAY_PROVIDER_SECRET_GROQ_B"
SECRETS = {REF_A: "key-primary-AAAA", REF_B: "key-secondary-BBBB"}
ENCRYPTION_KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
BYOK_KEY = "sk-test-byok-secret-never-return-this"
MODEL = "llama-test"
CHAT = {"model": "prod", "messages": [{"role": "user", "content": "private zebra"}]}


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@dataclass
class Env:
    app: Any
    resolver: DbRoutingResolver
    keys: ApiKeyService
    seen: list[str]
    secrets: dict[str, str]
    clock: Clock
    clients: list[httpx.AsyncClient]

    async def login(self, email: str, ws: str) -> tuple[httpx.AsyncClient, dict[str, str]]:
        assert OWNER_URL
        await create_user(OWNER_URL, email, PW, ws, "admin")
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://t")
        self.clients.append(c)
        r = await c.post("/admin/auth/login", json={"email": email, "password": PW})
        assert r.status_code == 200, r.text
        return c, {"X-CSRF-Token": r.json()["csrf_token"]}

    def anon(self) -> httpx.AsyncClient:
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://t")
        self.clients.append(c)
        return c


def groq_ok(content: str) -> dict[str, Any]:
    return {
        "model": MODEL,
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 4, "completion_tokens": 2},
    }


@pytest.fixture
async def env(db: Database, owner: AsyncEngine) -> AsyncIterator[Env]:
    seen: list[str] = []
    secrets = dict(SECRETS)

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization", "")
        seen.append(f"{request.method} {request.url.path} {auth.removeprefix('Bearer ')}")
        if request.url.host == "openrouter.ai":
            return httpx.Response(200, json=groq_ok("hello from openrouter"))
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": []})
        if auth == f"Bearer {SECRETS[REF_A]}":
            return httpx.Response(503, json={"error": {"message": "down"}})
        if json.loads(request.content).get("stream"):
            chunks = [
                {"choices": [{"delta": {"content": "hello "}, "finish_reason": None}]},
                {"choices": [{"delta": {"content": "stream"}, "finish_reason": None}]},
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
                {"choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 2}},
            ]
            text = "".join(f"data: {json.dumps(c)}" + "\n\n" for c in chunks) + "data: [DONE]\n\n"
            return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=groq_ok("hello from B"))

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=DEFAULT_BASE_URL)
    clock = Clock()
    settings = Settings(
        key_pepper=PEPPER,
        encryption_key=SecretStr(ENCRYPTION_KEY),
        cookie_secure=False,
        login_ip_limit=1000,
        login_account_limit=1000,
    )
    keys = ApiKeyService(SqlKeyRepository(db), PEPPER)
    resolver = DbRoutingResolver(
        RoutingStore(db),
        static_adapters={"mock": MockAdapter()},
        static_aliases={"mock-small": ModelAlias("mock-small", (Target("mock", "mock-small"),))},
        http=http,
        secret_lookup=secrets.get,
        encryption_key=ENCRYPTION_KEY,
        clock=clock,
    )
    pricing_cache = PricingCache(PricingStore(db))
    store = AdminStore(db)
    auth = AdminAuth(store, InMemoryCounterStore(), ttl_s=3600, ip_limit=1000, account_limit=1000)
    engine = PolicyEngine(InMemoryCounterStore(), SqlBudgetLedger(db))
    sink = SqlUsageSink(db)
    chat = ChatService(routing=resolver, policy=engine, usage=sink, pricing=pricing_cache)
    bench_store = BenchmarkStore(db)
    bench_runner = BenchmarkRunner(chat, keys, bench_store)
    router = build_admin_router(
        settings=settings,
        store=store,
        auth=auth,
        keys=keys,
        routing_store=RoutingStore(db),
        resolver=resolver,
        pricing_store=PricingStore(db),
        pricing_cache=pricing_cache,
        chat=chat,
        bench_store=bench_store,
        bench_runner=bench_runner,
    )
    app = create_app(
        settings=settings,
        keys=keys,
        routing=resolver,
        policy=engine,
        usage=sink,
        chat=chat,
        admin_router=router,
        pricing=pricing_cache,
    )
    e = Env(app, resolver, keys, seen, secrets, clock, [])
    yield e
    await bench_runner.shutdown()
    for c in e.clients:
        await c.aclose()
    await http.aclose()


async def add_provider(c: httpx.AsyncClient, h: dict[str, str], name: str, ref: str) -> str:
    r = await c.post(
        "/admin/providers",
        json={"name": name, "provider": "groq", "secret_ref": ref, "allowed_models": [MODEL]},
        headers=h,
    )
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


def policy_body(*ids: str, **extra: Any) -> dict[str, Any]:
    return {
        "routes": [{"provider_config_id": i, "model": MODEL} for i in ids],
        "max_retries_per_target": 0,
        **extra,
    }


async def make_key(c: httpx.AsyncClient, h: dict[str, str]) -> str:
    r = await c.post("/admin/api-keys", json={"name": "k"}, headers=h)
    return str(r.json()["plaintext"])


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


# ---- provider configs ---------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"name": "x", "provider": "groq", "secret_ref": "DATABASE_URL", "allowed_models": [MODEL]},
        {
            "name": "x",
            "provider": "groq",
            "secret_ref": "RELAY_KEY_PEPPER",
            "allowed_models": [MODEL],
        },
        {
            "name": "x",
            "provider": "groq",
            "secret_ref": "relay_provider_secret_x",
            "allowed_models": [MODEL],
        },
        {
            "name": "x",
            "provider": "groq",
            "secret_ref": "RELAY_PROVIDER_SECRET_",
            "allowed_models": [MODEL],
        },
        {"name": "x", "provider": "groq", "allowed_models": [MODEL]},
        {"name": "x", "provider": "mock", "secret_ref": REF_A, "allowed_models": ["m"]},
        {"name": "x", "provider": "custom", "secret_ref": REF_A, "allowed_models": [MODEL]},
        {"name": "x", "provider": "groq", "secret_ref": REF_A, "allowed_models": []},
        {"name": "x", "provider": "groq", "secret_ref": REF_A, "allowed_models": ["bad model!"]},
        {
            "name": "x",
            "provider": "groq",
            "secret_ref": REF_A,
            "allowed_models": [MODEL],
            "api_key": "sk-live",
        },
        {"name": "", "provider": "groq", "secret_ref": REF_A, "allowed_models": [MODEL]},
    ],
)
async def test_provider_validation_blocks_secret_exfiltration(
    env: Env, body: dict[str, Any]
) -> None:
    c, h = await env.login("v@a.test", WS_A)
    r = await c.post("/admin/providers", json=body, headers=h)
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"


async def test_provider_create_list_never_exposes_secret_value(
    env: Env, owner: AsyncEngine
) -> None:
    c, h = await env.login("p@a.test", WS_A)
    pid = await add_provider(c, h, "primary", REF_A)
    listed = (await c.get("/admin/providers")).json()["data"]
    assert [p["id"] for p in listed] == [pid]
    assert listed[0]["secret_ref"] == REF_A and listed[0]["secret_configured"] is True
    assert listed[0]["health"] == "healthy" and listed[0]["circuit"] == "closed"
    dump = await owner_scalar(owner, "SELECT string_agg(t::text, ' ') FROM provider_configs t")
    audit = await owner_scalar(owner, "SELECT string_agg(t::text, ' ') FROM audit_events t")
    everything = str(listed) + dump + audit
    for value in SECRETS.values():
        assert value not in everything


async def test_duplicate_provider_name_conflicts(env: Env) -> None:
    c, h = await env.login("d@a.test", WS_A)
    await add_provider(c, h, "same", REF_A)
    r = await c.post(
        "/admin/providers",
        json={"name": "same", "provider": "groq", "secret_ref": REF_B, "allowed_models": [MODEL]},
        headers=h,
    )
    assert (r.status_code, r.json()["error"]["code"]) == (409, "name_conflict")


async def test_viewer_cannot_configure_providers(env: Env, owner: AsyncEngine) -> None:
    assert OWNER_URL
    await create_user(OWNER_URL, "view@a.test", PW, WS_A, "viewer")
    c = env.anon()
    r = await c.post("/admin/auth/login", json={"email": "view@a.test", "password": PW})
    h = {"X-CSRF-Token": r.json()["csrf_token"]}
    body = {"name": "x", "provider": "groq", "secret_ref": REF_A, "allowed_models": [MODEL]}
    assert (await c.post("/admin/providers", json=body, headers=h)).status_code == 403
    assert (
        await c.put("/admin/routing-policies/prod", json=policy_body("x"), headers=h)
    ).status_code == 403
    assert (await c.get("/admin/providers")).status_code == 200


async def test_missing_secret_is_reported_and_alias_not_served(env: Env) -> None:
    c, h = await env.login("m@a.test", WS_A)
    pid = await add_provider(c, h, "orphan", REF_B)
    assert (
        await c.put("/admin/routing-policies/prod", json=policy_body(pid), headers=h)
    ).status_code == 200
    key = await make_key(c, h)
    del env.secrets[REF_B]
    env.resolver.invalidate(WS_A)
    p = (await c.get("/admin/providers")).json()["data"][0]
    assert p["secret_configured"] is False and p["health"] == "unavailable"
    assert p["reason"] == "secret_not_provisioned"
    r = await env.anon().post("/v1/chat/completions", json=CHAT, headers=bearer(key))
    assert (r.status_code, r.json()["error"]["code"]) == (404, "model_not_found")


async def test_byok_provider_key_is_encrypted_and_never_returned(
    env: Env, owner: AsyncEngine
) -> None:
    client, headers = await env.login("byok@a.test", WS_A)
    response = await client.post(
        "/admin/providers",
        json={
            "name": "My OpenAI",
            "provider": "openai",
            "api_key": BYOK_KEY,
            "allowed_models": [MODEL],
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    provider_id = response.json()["id"]
    assert BYOK_KEY not in response.text
    assert response.json()["secret_configured"] is True

    stored = await owner_scalar(
        owner,
        "SELECT encode(encrypted_api_key, 'hex') FROM provider_configs WHERE id = :id",
        id=provider_id,
    )
    assert stored and BYOK_KEY not in str(stored)
    listed = (await client.get("/admin/providers")).json()["data"]
    assert listed[0]["secret_configured"] is True
    assert BYOK_KEY not in str(listed)
    assert "encrypted_api_key" not in str(listed)

    test_result = await client.post(f"/admin/providers/{provider_id}/test", headers=headers)
    assert test_result.status_code == 200, test_result.text
    assert test_result.json()["health"] == "healthy"

    replacement_key = "sk-test-byok-replacement"
    replaced = await client.put(
        f"/admin/providers/{provider_id}/credential",
        json={"api_key": replacement_key},
        headers=headers,
    )
    assert replaced.status_code == 200, replaced.text
    assert replacement_key not in replaced.text
    test_after_rotation = await client.post(
        f"/admin/providers/{provider_id}/test", headers=headers
    )
    assert test_after_rotation.status_code == 200
    assert any(replacement_key in item for item in env.seen)

    policy = await client.put(
        "/admin/routing-policies/prod", json=policy_body(provider_id), headers=headers
    )
    assert policy.status_code == 200, policy.text
    gateway_key = await make_key(client, headers)
    completion = await env.anon().post(
        "/v1/chat/completions", json=CHAT, headers=bearer(gateway_key)
    )
    assert completion.status_code == 200, completion.text
    assert completion.json()["choices"][0]["message"]["content"] == "hello from B"
    assert any(replacement_key in item for item in env.seen)

    other, other_headers = await env.login("other-byok@b.test", WS_B)
    assert (await other.get("/admin/providers")).json()["data"] == []
    cross_tenant = await other.put(
        f"/admin/providers/{provider_id}/credential",
        json={"api_key": "sk-tenant-escape"},
        headers=other_headers,
    )
    assert cross_tenant.status_code == 404

    in_use_delete = await client.delete(f"/admin/providers/{provider_id}", headers=headers)
    assert in_use_delete.status_code == 409
    assert in_use_delete.json()["error"]["code"] == "provider_in_use"


async def test_provider_can_be_deleted_when_not_used_by_active_policy(env: Env) -> None:
    client, headers = await env.login("provider-delete@a.test", WS_A)
    response = await client.post(
        "/admin/providers",
        json={
            "name": "Temporary",
            "provider": "openai",
            "api_key": BYOK_KEY,
            "allowed_models": [MODEL],
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    provider_id = response.json()["id"]
    deleted = await client.delete(f"/admin/providers/{provider_id}", headers=headers)
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"id": provider_id, "status": "deleted"}
    assert (await client.get("/admin/providers")).json()["data"] == []


async def test_byok_rejects_unlisted_provider_urls(env: Env) -> None:
    client, headers = await env.login("byok-validation@a.test", WS_A)
    invalid = await client.post(
        "/admin/providers",
        json={
            "name": "Bad URL",
            "provider": "custom",
            "api_key": BYOK_KEY,
            "allowed_models": [MODEL],
            "base_url": "http://127.0.0.1:5432",
        },
        headers=headers,
    )
    assert invalid.status_code == 400


# ---- routing policies ---------------------------------------------------------


async def test_policy_validation(env: Env) -> None:
    ca, ha = await env.login("a@a.test", WS_A)
    cb, hb = await env.login("b@b.test", WS_B)
    mine = await add_provider(ca, ha, "mine", REF_A)
    theirs = await add_provider(cb, hb, "theirs", REF_B)
    off = await add_provider(ca, ha, "off", REF_B)
    await ca.post(f"/admin/providers/{off}/disable", headers=ha)
    cases: list[tuple[str, dict[str, Any]]] = [
        ("prod", policy_body("prv_unknown")),
        ("prod", policy_body(theirs)),  # another workspace's provider config
        ("prod", policy_body(off)),  # disabled
        ("prod", {"routes": [{"provider_config_id": mine, "model": "not-allowed"}]}),
        ("prod", policy_body(mine, mine)),  # duplicate route
        ("prod", {**policy_body(mine), "routes": []}),
        ("prod", {**policy_body(mine), "max_attempts": 0}),
        ("prod", {**policy_body(mine), "total_deadline_s": 9999}),
        ("prod", {**policy_body(mine), "evil": True}),
        ("bad alias!", policy_body(mine)),
    ]
    for alias, body in cases:
        r = await ca.put(f"/admin/routing-policies/{alias}", json=body, headers=ha)
        assert r.status_code == 400, (alias, body, r.text)
    assert (await ca.get("/admin/routing-policies")).json()["data"] == []


async def test_policy_versioning_keeps_exactly_one_active(env: Env, owner: AsyncEngine) -> None:
    c, h = await env.login("v@a.test", WS_A)
    a, b = await add_provider(c, h, "a", REF_A), await add_provider(c, h, "b", REF_B)
    v1 = (await c.put("/admin/routing-policies/prod", json=policy_body(a), headers=h)).json()
    v2 = (
        await c.put(
            "/admin/routing-policies/prod", json=policy_body(b, a, max_attempts=4), headers=h
        )
    ).json()
    assert (v1["version"], v2["version"]) == (1, 2) and v2["max_attempts"] == 4
    active = (await c.get("/admin/routing-policies")).json()["data"]
    assert [(p["alias"], p["version"]) for p in active] == [("prod", 2)]
    versions = (await c.get("/admin/routing-policies/prod/versions")).json()["data"]
    assert [(p["version"], p["is_active"]) for p in versions] == [(2, True), (1, False)]
    assert await owner_scalar(owner, "SELECT count(*) FROM routing_policies WHERE is_active") == 1


async def test_concurrent_policy_puts_do_not_corrupt_versions(env: Env, owner: AsyncEngine) -> None:
    import asyncio

    c, h = await env.login("cc@a.test", WS_A)
    a = await add_provider(c, h, "a", REF_A)
    results = await asyncio.gather(
        *(c.put("/admin/routing-policies/prod", json=policy_body(a), headers=h) for _ in range(6))
    )
    assert sorted(r.json()["version"] for r in results) == [1, 2, 3, 4, 5, 6]
    assert await owner_scalar(owner, "SELECT count(*) FROM routing_policies WHERE is_active") == 1


# ---- gateway end to end -------------------------------------------------------


async def test_fallback_between_configured_providers_end_to_end(
    env: Env, owner: AsyncEngine
) -> None:
    c, h = await env.login("e@a.test", WS_A)
    a, b = await add_provider(c, h, "a", REF_A), await add_provider(c, h, "b", REF_B)
    await c.put("/admin/routing-policies/prod", json=policy_body(a, b), headers=h)
    key = await make_key(c, h)
    env.seen.clear()

    r = await env.anon().post("/v1/chat/completions", json=CHAT, headers=bearer(key))
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "hello from B"
    chat_calls = [s for s in env.seen if "chat/completions" in s]
    assert chat_calls == [
        f"POST /openai/v1/chat/completions {SECRETS[REF_A]}",
        f"POST /openai/v1/chat/completions {SECRETS[REF_B]}",
    ]

    detail = (await c.get(f"/admin/requests/{r.headers['x-request-id']}")).json()
    assert detail["fallback_used"] is True and detail["routing_policy_version"] == 1
    assert detail["provider"] == "groq" and [x["status"] for x in detail["attempts"]] == [
        "error",
        "success",
    ]
    assert detail["attempts"][0]["error_class"] == ErrorClass.UNAVAILABLE.value
    assert "zebra" not in str(detail)

    # a new policy version takes effect immediately and is recorded on the request
    await c.put("/admin/routing-policies/prod", json=policy_body(b), headers=h)
    env.seen.clear()
    r2 = await env.anon().post("/v1/chat/completions", json=CHAT, headers=bearer(key))
    assert r2.status_code == 200 and not any(SECRETS[REF_A] in s for s in env.seen)
    assert (await c.get(f"/admin/requests/{r2.headers['x-request-id']}")).json()[
        "routing_policy_version"
    ] == 2
    assert (
        await owner_scalar(
            owner, "SELECT count(*) FROM usage_records WHERE routing_policy_version = 2"
        )
        == 1
    )


async def test_disable_and_enable_provider_changes_serving_immediately(env: Env) -> None:
    c, h = await env.login("de@a.test", WS_A)
    b = await add_provider(c, h, "b", REF_B)
    await c.put("/admin/routing-policies/prod", json=policy_body(b), headers=h)
    key = await make_key(c, h)
    anon = env.anon()
    assert (
        await anon.post("/v1/chat/completions", json=CHAT, headers=bearer(key))
    ).status_code == 200
    assert (await c.post(f"/admin/providers/{b}/disable", headers=h)).json()["status"] == "disabled"
    r = await anon.post("/v1/chat/completions", json=CHAT, headers=bearer(key))
    assert r.json()["error"]["code"] == "model_not_found"
    assert (await c.post(f"/admin/providers/{b}/enable", headers=h)).json()["status"] == "active"
    assert (
        await anon.post("/v1/chat/completions", json=CHAT, headers=bearer(key))
    ).status_code == 200
    assert (await c.post("/admin/providers/prv_nope/disable", headers=h)).status_code == 404


async def test_circuit_state_survives_resolver_rebuilds(env: Env) -> None:
    c, h = await env.login("cb@a.test", WS_A)
    a, b = await add_provider(c, h, "a", REF_A), await add_provider(c, h, "b", REF_B)
    await c.put("/admin/routing-policies/prod", json=policy_body(a, b), headers=h)
    key = await make_key(c, h)
    env.resolver._breakers.get(a).record_failure(ErrorClass.AUTHENTICATION)  # noqa: SLF001
    env.resolver.invalidate(WS_A)
    env.seen.clear()
    r = await env.anon().post("/v1/chat/completions", json=CHAT, headers=bearer(key))
    assert r.status_code == 200
    assert not any(SECRETS[REF_A] in s for s in env.seen)
    status = (await c.get("/admin/providers")).json()["data"]
    assert {p["name"]: p["circuit"] for p in status} == {"a": "open", "b": "closed"}


async def test_workspaces_are_isolated_for_routing(env: Env) -> None:
    ca, ha = await env.login("a@a.test", WS_A)
    cb, hb = await env.login("b@b.test", WS_B)
    a = await add_provider(ca, ha, "a", REF_B)
    await ca.put("/admin/routing-policies/prod", json=policy_body(a), headers=ha)
    key_a, key_b = await make_key(ca, ha), await make_key(cb, hb)
    anon = env.anon()
    assert (
        await anon.post("/v1/chat/completions", json=CHAT, headers=bearer(key_a))
    ).status_code == 200
    r = await anon.post("/v1/chat/completions", json=CHAT, headers=bearer(key_b))
    assert r.json()["error"]["code"] == "model_not_found"
    assert (await cb.get("/admin/providers")).json()["data"] == []
    assert (await cb.get("/admin/routing-policies")).json()["data"] == []
    assert (await cb.get("/admin/routing-policies/prod/versions")).json()["data"] == []
    assert (await cb.post(f"/admin/providers/{a}/disable", headers=hb)).status_code == 404
    models_b = (await anon.get("/v1/models", headers=bearer(key_b))).json()["data"]
    models_a = (await anon.get("/v1/models", headers=bearer(key_a))).json()["data"]
    assert [m["id"] for m in models_b] == ["mock-small"]
    assert [m["id"] for m in models_a] == ["mock-small", "prod"]


async def test_resolver_caches_until_ttl_or_invalidation(env: Env) -> None:
    first = await env.resolver.for_workspace(WS_A)
    assert await env.resolver.for_workspace(WS_A) is first
    env.clock.now += 11
    second = await env.resolver.for_workspace(WS_A)
    assert second is not first
    env.resolver.invalidate(WS_A)
    assert await env.resolver.for_workspace(WS_A) is not second


async def test_config_changes_are_audited(env: Env, owner: AsyncEngine) -> None:
    c, h = await env.login("au@a.test", WS_A)
    r = await c.post(
        "/admin/providers",
        json={"name": "a", "provider": "groq", "secret_ref": REF_A, "allowed_models": [MODEL]},
        headers=h,
    )
    pid = r.json()["id"]
    put = await c.put("/admin/routing-policies/prod", json=policy_body(pid), headers=h)
    events = (await c.get("/admin/audit")).json()["data"]
    by_action = {e["action"]: e for e in events}
    assert by_action["provider.create"]["target"] == pid
    assert by_action["provider.create"]["correlation_id"] == r.headers["x-request-id"]
    assert by_action["routing_policy.put"]["target"] == "prod@v1"
    assert by_action["routing_policy.put"]["correlation_id"] == put.headers["x-request-id"]


# ---- pricing catalog ----------------------------------------------------------

PRICE = {
    "provider": "groq",
    "model": MODEL,
    "input_micros_per_mtok": 1_000_000,
    "output_micros_per_mtok": 2_000_000,
    "source_url": "https://example.com/pricing",
    "effective_from": "2026-01-01",
}


@pytest.mark.parametrize(
    "patch",
    [
        {"source_url": None},
        {"source_url": "http://insecure.example"},
        {"source_url": "javascript:alert(1)"},
        {"input_micros_per_mtok": -1},
        {"output_micros_per_mtok": 10**11},
        {"provider": "custom"},
        {"model": "bad model!"},
        {"effective_from": "2019-12-31"},
        {"effective_from": "2099-01-01"},
        {"effective_from": "garbage"},
        {"currency": "EUR"},
        {"workspace_id": WS_B},
    ],
)
async def test_pricing_validation(env: Env, patch: dict[str, Any]) -> None:
    c, h = await env.login("pv@a.test", WS_A)
    r = await c.post("/admin/pricing", json={**PRICE, **patch}, headers=h)
    assert r.status_code == 400, (patch, r.text)


async def test_pricing_versions_history_and_effective_dates(env: Env, owner: AsyncEngine) -> None:
    c, h = await env.login("pr@a.test", WS_A)
    v1 = (await c.post("/admin/pricing", json=PRICE, headers=h)).json()
    v2 = (
        await c.post(
            "/admin/pricing",
            json={**PRICE, "input_micros_per_mtok": 5, "effective_from": "2026-06-01"},
            headers=h,
        )
    ).json()
    future = (
        await c.post(
            "/admin/pricing",
            json={**PRICE, "input_micros_per_mtok": 9, "effective_from": "2027-06-01"},
            headers=h,
        )
    ).json()
    assert (v1["version"], v2["version"], future["version"]) == (1, 2, 3)
    current = (await c.get("/admin/pricing")).json()
    assert current["unit"] == "micro-USD per million tokens"
    assert [(e["version"], e["input_micros_per_mtok"]) for e in current["data"]] == [
        (2, 5)
    ]  # v3 not effective yet
    hist = (
        await c.get("/admin/pricing/history", params={"provider": "groq", "model": MODEL})
    ).json()["data"]
    assert [e["version"] for e in hist] == [3, 2, 1]
    assert (await c.get("/admin/pricing/history", params={"provider": "groq"})).status_code == 400
    # append-only for the application role
    from sqlalchemy import text as sql

    for stmt in (
        "UPDATE pricing_entries SET input_micros_per_mtok = 0",
        "DELETE FROM pricing_entries",
    ):
        with pytest.raises(Exception, match="permission denied"):
            async with env.resolver._store._db.tenant(WS_A) as conn:  # noqa: SLF001
                await conn.execute(sql(stmt))


async def test_pricing_requires_admin_csrf_and_is_audited(env: Env, owner: AsyncEngine) -> None:
    assert OWNER_URL
    await create_user(OWNER_URL, "pv@a.test", PW, WS_A, "viewer")
    v = env.anon()
    r = await v.post("/admin/auth/login", json={"email": "pv@a.test", "password": PW})
    hv = {"X-CSRF-Token": r.json()["csrf_token"]}
    assert (await v.post("/admin/pricing", json=PRICE, headers=hv)).status_code == 403
    assert (await v.get("/admin/pricing")).status_code == 200
    c, h = await env.login("pa@a.test", WS_A)
    assert (await c.post("/admin/pricing", json=PRICE)).json()["error"]["code"] == "csrf_failed"
    added = await c.post("/admin/pricing", json=PRICE, headers=h)
    events = (await c.get("/admin/audit")).json()["data"]
    ev = next(e for e in events if e["action"] == "pricing.add")
    assert (
        ev["target"] == f"groq/{MODEL}@v1" and ev["correlation_id"] == added.headers["x-request-id"]
    )


async def test_cost_estimates_carry_catalog_provenance(env: Env, owner: AsyncEngine) -> None:
    c, h = await env.login("co@a.test", WS_A)
    b = await add_provider(c, h, "b", REF_B)
    await c.put("/admin/routing-policies/prod", json=policy_body(b), headers=h)
    key = await make_key(c, h)
    anon = env.anon()

    r0 = await anon.post("/v1/chat/completions", json=CHAT, headers=bearer(key))
    d0 = (await c.get(f"/admin/requests/{r0.headers['x-request-id']}")).json()
    assert (d0["cost_micros"], d0["cost_source"], d0["pricing_entry_id"]) == (0, "unpriced", None)

    p1 = (await c.post("/admin/pricing", json=PRICE, headers=h)).json()
    r1 = await anon.post("/v1/chat/completions", json=CHAT, headers=bearer(key))
    d1 = (await c.get(f"/admin/requests/{r1.headers['x-request-id']}")).json()
    # provider reported 4 input + 2 output tokens: 4*1 + 2*2 micro-USD
    assert (d1["cost_micros"], d1["cost_source"], d1["pricing_entry_id"]) == (
        8,
        "estimate",
        p1["id"],
    )

    p2 = (
        await c.post(
            "/admin/pricing",
            json={**PRICE, "input_micros_per_mtok": 10_000_000, "output_micros_per_mtok": 0},
            headers=h,
        )
    ).json()
    r2 = await anon.post("/v1/chat/completions", json=CHAT, headers=bearer(key))
    d2 = (await c.get(f"/admin/requests/{r2.headers['x-request-id']}")).json()
    assert (d2["cost_micros"], d2["pricing_entry_id"]) == (40, p2["id"])
    # history is preserved: the earlier request still points at the earlier price
    assert (await c.get(f"/admin/requests/{r1.headers['x-request-id']}")).json()[
        "pricing_entry_id"
    ] == p1["id"]

    usage = (await c.get("/admin/usage")).json()
    row = usage["data"][0]
    assert usage["cost_is_estimate"] is True
    assert (row["requests"], row["unpriced_requests"], row["cost_micros"]) == (3, 1, 48)


async def test_budget_uses_catalog_prices(env: Env) -> None:
    c, h = await env.login("bu@a.test", WS_A)
    b = await add_provider(c, h, "b", REF_B)
    await c.put("/admin/routing-policies/prod", json=policy_body(b), headers=h)
    await c.post(
        "/admin/pricing",
        json={**PRICE, "input_micros_per_mtok": 1_000_000, "output_micros_per_mtok": 1_000_000},
        headers=h,
    )
    r = await c.post(
        "/admin/api-keys", json={"name": "b", "budget": {"ceiling_micros": 1000}}, headers=h
    )
    key = r.json()["plaintext"]
    anon = env.anon()
    body = {**CHAT, "max_tokens": 700}  # worst case ~ 700 + prompt tokens per call
    first = await anon.post("/v1/chat/completions", json=body, headers=bearer(key))
    assert first.status_code == 200
    second = await anon.post(
        "/v1/chat/completions", json={**body, "max_tokens": 700}, headers=bearer(key)
    )
    assert second.status_code in (200, 402)
    third = await anon.post(
        "/v1/chat/completions", json={**body, "max_tokens": 1000}, headers=bearer(key)
    )
    assert third.status_code == 402 and third.json()["error"]["code"] == "budget_exhausted"


async def test_pricing_is_tenant_isolated(env: Env) -> None:
    ca, ha = await env.login("a@a.test", WS_A)
    cb, hb = await env.login("b@b.test", WS_B)
    await ca.post("/admin/pricing", json=PRICE, headers=ha)
    assert (await cb.get("/admin/pricing")).json()["data"] == []
    assert (
        await cb.get("/admin/pricing/history", params={"provider": "groq", "model": MODEL})
    ).json()["data"] == []
    b = await add_provider(cb, hb, "b", REF_B)
    await cb.put("/admin/routing-policies/prod", json=policy_body(b), headers=hb)
    key = await make_key(cb, hb)
    r = await env.anon().post("/v1/chat/completions", json=CHAT, headers=bearer(key))
    d = (await cb.get(f"/admin/requests/{r.headers['x-request-id']}")).json()
    assert (d["cost_micros"], d["cost_source"]) == (0, "unpriced")  # A's price does not leak to B


# ---- second provider kind ------------------------------------------------------


async def test_openrouter_provider_is_configurable_and_routable(env: Env) -> None:
    c, h = await env.login("or@a.test", WS_A)
    r = await c.post(
        "/admin/providers",
        json={
            "name": "or",
            "provider": "openrouter",
            "secret_ref": REF_B,
            "allowed_models": [MODEL],
        },
        headers=h,
    )
    assert r.status_code == 201 and r.json()["provider"] == "openrouter"
    await c.put("/admin/routing-policies/prod", json=policy_body(r.json()["id"]), headers=h)
    key = await make_key(c, h)
    out = await env.anon().post("/v1/chat/completions", json=CHAT, headers=bearer(key))
    assert out.json()["choices"][0]["message"]["content"] == "hello from openrouter"
    detail = (await c.get(f"/admin/requests/{out.headers['x-request-id']}")).json()
    assert detail["provider"] == "openrouter"


# ---- overview -------------------------------------------------------------------


async def test_overview_metrics_definitions_and_isolation(env: Env) -> None:
    ca, ha = await env.login("a@a.test", WS_A)
    cb, hb = await env.login("b@b.test", WS_B)
    a, b = await add_provider(ca, ha, "a", REF_A), await add_provider(ca, ha, "b", REF_B)
    await ca.put("/admin/routing-policies/prod", json=policy_body(a, b), headers=ha)
    await ca.put("/admin/routing-policies/only-a", json=policy_body(a), headers=ha)
    await ca.post("/admin/pricing", json=PRICE, headers=ha)
    key = await make_key(ca, ha)
    anon = env.anon()
    for _ in range(3):
        assert (
            await anon.post("/v1/chat/completions", json=CHAT, headers=bearer(key))
        ).status_code == 200
    failing = await anon.post(
        "/v1/chat/completions", json={**CHAT, "model": "only-a"}, headers=bearer(key)
    )
    assert failing.status_code == 503

    o = (await ca.get("/admin/overview")).json()
    t = o["totals"]
    assert (t["requests"], t["successes"], t["errors"], t["fallbacks"]) == (4, 3, 1, 3)
    assert (t["success_rate"], t["error_rate"], t["fallback_rate"]) == (0.75, 0.25, 0.75)
    assert t["cost_micros"] == 24 and t["input_tokens"] == 12
    assert o["cost_is_estimate"] is True and "gateway_overhead_ms" in o["definitions"]
    assert o["latency_ms"]["p50"] is not None and o["latency_ms"]["p99"] >= o["latency_ms"]["p50"]
    assert 0 <= o["gateway_overhead_ms"]["avg"] <= o["latency_ms"]["avg"]
    assert {e["code"]: e["count"] for e in o["errors_by_code"]} == {"unavailable": 1}
    assert o["attempt_failures_by_class"]["unavailable"] >= 4
    assert {p["name"] for p in o["providers"]} == {"a", "b"}

    empty = (await cb.get("/admin/overview")).json()
    assert empty["totals"]["requests"] == 0 and empty["totals"]["success_rate"] is None
    assert empty["providers"] == [] and empty["latency_ms"]["p50"] is None
    now = datetime.now(UTC)
    bad = await ca.get(
        "/admin/overview",
        params={"from": now.isoformat(), "to": (now - timedelta(days=1)).isoformat()},
    )
    assert bad.status_code == 400


# ---- playground -----------------------------------------------------------------


async def test_playground_runs_through_gateway_path_with_trace(
    env: Env, owner: AsyncEngine
) -> None:
    c, h = await env.login("pg@a.test", WS_A)
    a, b = await add_provider(c, h, "a", REF_A), await add_provider(c, h, "b", REF_B)
    await c.put("/admin/routing-policies/prod", json=policy_body(a, b), headers=h)
    await c.post("/admin/pricing", json=PRICE, headers=h)
    r = await c.post(
        "/admin/playground/run",
        json={"model": "prod", "prompt": "private zebra", "system": "be brief", "max_tokens": 32},
        headers=h,
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert (
        d["output"] == "hello from B"
        and d["fallback_used"] is True
        and d["routing_policy_version"] == 1
    )
    assert [t["status"] for t in d["trace"]] == ["error", "success"]
    assert d["trace"][0]["error_class"] == "unavailable" and d["trace"][1]["provider"] == "groq"
    assert (d["usage"]["total_tokens"], d["estimated_cost_micros"], d["cost_source"]) == (
        6,
        8,
        "estimate",
    )
    assert d["duration_ms"] >= d["gateway_overhead_ms"] >= 0
    # it is a normal, observable request made with a dedicated workspace key
    detail = (await c.get(f"/admin/requests/{d['request_id']}")).json()
    assert detail["status"] == "success" and "zebra" not in str(detail)
    keys = (await c.get("/admin/api-keys")).json()["data"]
    assert [k["name"] for k in keys] == ["playground"] and keys[0]["max_concurrency"] == 4
    await c.post("/admin/playground/run", json={"model": "prod", "prompt": "again"}, headers=h)
    assert len((await c.get("/admin/api-keys")).json()["data"]) == 1  # reused, not recreated
    events = (await c.get("/admin/audit")).json()["data"]
    assert sum(e["action"] == "playground.run" for e in events) == 2
    assert "zebra" not in await owner_scalar(
        owner, "SELECT string_agg(t::text, ' ') FROM audit_events t"
    )


async def test_playground_validation_permissions_and_errors(env: Env) -> None:
    assert OWNER_URL
    await create_user(OWNER_URL, "v@a.test", PW, WS_A, "viewer")
    v = env.anon()
    hv = {
        "X-CSRF-Token": (
            await v.post("/admin/auth/login", json={"email": "v@a.test", "password": PW})
        ).json()["csrf_token"]
    }
    assert (
        await v.post(
            "/admin/playground/run", json={"model": "mock-small", "prompt": "x"}, headers=hv
        )
    ).status_code == 403
    c, h = await env.login("pg@a.test", WS_A)
    ok = await c.post(
        "/admin/playground/run", json={"model": "mock-small", "prompt": "hi there"}, headers=h
    )
    assert (
        ok.json()["output"] == "mock:hi there"
    )  # built-in demo alias works with no provider config
    assert (
        await c.post("/admin/playground/run", json={"model": "mock-small", "prompt": "x"})
    ).json()["error"]["code"] == "csrf_failed"
    unknown = await c.post(
        "/admin/playground/run", json={"model": "nope", "prompt": "x"}, headers=h
    )
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (404, "model_not_found")
    for bad in (
        {"model": "mock-small", "prompt": ""},
        {"model": "mock-small", "prompt": "x", "max_tokens": 5000},
        {"model": "mock-small", "prompt": "x" * 20_001},
        {"model": "mock-small", "prompt": "x", "stream": True},
        {"model": "mock-small", "prompt": "x", "temperature": 3},
    ):
        assert (await c.post("/admin/playground/run", json=bad, headers=h)).status_code == 400
    events = (await c.get("/admin/audit")).json()["data"]
    assert any(e["action"] == "playground.run" and e["outcome"] == "failure" for e in events)


# ---- CSRF refresh, workspace info, key concurrency --------------------------------


async def test_csrf_refresh_rotates_token(env: Env) -> None:
    c, old = await env.login("cs@a.test", WS_A)
    new = (await c.post("/admin/auth/csrf")).json()["csrf_token"]
    assert new != old["X-CSRF-Token"]
    body = {"name": "k"}
    assert (await c.post("/admin/api-keys", json=body, headers=old)).json()["error"][
        "code"
    ] == "csrf_failed"
    assert (
        await c.post("/admin/api-keys", json=body, headers={"X-CSRF-Token": new})
    ).status_code == 201
    assert (await env.anon().post("/admin/auth/csrf")).status_code == 401
    evil = await c.post("/admin/auth/csrf", headers={"Origin": "https://evil.example"})
    assert evil.json()["error"]["code"] == "origin_not_allowed"


async def test_me_reports_workspace_and_demo_flag(env: Env, owner: AsyncEngine) -> None:
    from sqlalchemy import text as sql

    c, _ = await env.login("me@a.test", WS_A)
    assert (await c.get("/admin/me")).json()["workspace"] == {
        "id": WS_A,
        "name": "WS_A",
        "is_demo": False,
    }
    async with owner.begin() as conn:
        await conn.execute(sql("UPDATE workspaces SET is_demo = true WHERE id = :i"), {"i": WS_A})
    assert (await c.get("/admin/me")).json()["workspace"]["is_demo"] is True


async def test_key_max_concurrency_is_validated_and_visible(env: Env) -> None:
    c, h = await env.login("kc@a.test", WS_A)
    ok = await c.post("/admin/api-keys", json={"name": "k", "max_concurrency": 3}, headers=h)
    assert ok.status_code == 201 and ok.json()["max_concurrency"] == 3
    for bad in (0, 1001, "x"):
        assert (
            await c.post("/admin/api-keys", json={"name": "k", "max_concurrency": bad}, headers=h)
        ).status_code == 400
    assert (await c.get("/admin/api-keys")).json()["data"][0]["max_concurrency"] == 3


# ---- members ----------------------------------------------------------------------


async def test_member_management_rules(env: Env, owner: AsyncEngine) -> None:
    assert OWNER_URL
    owner_id = await create_user(OWNER_URL, "own@a.test", PW, WS_A, "owner")
    admin_id = await create_user(OWNER_URL, "adm@a.test", PW, WS_A, "admin")
    viewer_id = await create_user(OWNER_URL, "vw@a.test", PW, WS_A, "viewer")
    other_id = await create_user(OWNER_URL, "x@b.test", PW, WS_B, "owner")

    co = env.anon()
    ho = {
        "X-CSRF-Token": (
            await co.post("/admin/auth/login", json={"email": "own@a.test", "password": PW})
        ).json()["csrf_token"]
    }
    ca = env.anon()
    ha = {
        "X-CSRF-Token": (
            await ca.post("/admin/auth/login", json={"email": "adm@a.test", "password": PW})
        ).json()["csrf_token"]
    }
    cv = env.anon()
    await cv.post("/admin/auth/login", json={"email": "vw@a.test", "password": PW})

    listed = (await ca.get("/admin/members")).json()["data"]
    assert {(m["email"], m["role"]) for m in listed} == {
        ("own@a.test", "owner"),
        ("adm@a.test", "admin"),
        ("vw@a.test", "viewer"),
    }
    assert "x@b.test" not in str(listed) and "password" not in str(listed)
    assert (await cv.get("/admin/members")).status_code == 403
    # only owners change roles
    assert (
        await ca.put(f"/admin/members/{viewer_id}/role", json={"role": "admin"}, headers=ha)
    ).status_code == 403
    assert (
        await co.put(f"/admin/members/{viewer_id}/role", json={"role": "admin"}, headers=ho)
    ).status_code == 200
    assert (
        await co.put(f"/admin/members/{viewer_id}/role", json={"role": "superuser"}, headers=ho)
    ).status_code == 400
    # last owner protection
    r = await co.put(f"/admin/members/{owner_id}/role", json={"role": "admin"}, headers=ho)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "last_owner")
    assert (await co.delete(f"/admin/members/{owner_id}", headers=ho)).status_code == 409
    # cross-workspace ids behave as missing
    assert (
        await co.put(f"/admin/members/{other_id}/role", json={"role": "viewer"}, headers=ho)
    ).status_code == 404
    assert (await co.delete(f"/admin/members/{other_id}", headers=ho)).status_code == 404
    # removed members lose access immediately
    assert (await co.delete(f"/admin/members/{admin_id}", headers=ho)).status_code == 200
    assert (await ca.get("/admin/me")).status_code == 401
    assert (
        await owner_scalar(
            owner, "SELECT count(*) FROM workspace_members WHERE workspace_id = 'ws_b'"
        )
        == 1
    )
    events = (await co.get("/admin/audit")).json()["data"]
    assert {(e["action"], e["outcome"]) for e in events} >= {
        ("member.role", "ok"),
        ("member.role", "last_owner"),
        ("member.remove", "ok"),
    }


# ---- streaming through database-configured providers ---------------------------------------


async def test_streaming_with_fallback_before_first_chunk_and_recorded_usage(env: Env) -> None:
    c, h = await env.login("st@a.test", WS_A)
    a, b = await add_provider(c, h, "a", REF_A), await add_provider(c, h, "b", REF_B)
    await c.put("/admin/routing-policies/prod", json=policy_body(a, b), headers=h)
    await c.post("/admin/pricing", json=PRICE, headers=h)
    key = await make_key(c, h)
    r = await env.anon().post(
        "/v1/chat/completions",
        json={**CHAT, "stream": True, "stream_options": {"include_usage": True}},
        headers=bearer(key),
    )
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    frames = [json.loads(f[6:]) for f in r.text.split("\n\n") if f.startswith("data: {")]
    content = "".join(f["choices"][0]["delta"].get("content", "") for f in frames if f["choices"])
    assert content == "hello stream"
    assert frames[-1]["usage"] == {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6}
    assert r.text.rstrip().endswith("data: [DONE]")

    d = (await c.get(f"/admin/requests/{r.headers['x-request-id']}")).json()
    assert (d["status"], d["fallback_used"], d["usage_source"], d["cost_micros"]) == (
        "success",
        True,
        "provider",
        8,
    )
    assert d["provider"] == "groq" and [x["status"] for x in d["attempts"]] == ["error", "success"]
    assert "zebra" not in str(d) and "hello stream" not in str(d)


# ---- benchmark lab ---------------------------------------------------------------------

import asyncio  # noqa: E402


def ds_body(n: int = 3, name: str = "smoke") -> dict[str, Any]:
    return {"name": name, "prompts": [{"prompt": f"question number {i}"} for i in range(n)]}


async def wait_done(c: httpx.AsyncClient, run_id: str, max_wait_s: float = 20.0) -> dict[str, Any]:
    deadline = asyncio.get_event_loop().time() + max_wait_s
    while True:
        data = (await c.get(f"/admin/benchmarks/{run_id}")).json()
        if data["run"]["status"] != "running" or asyncio.get_event_loop().time() > deadline:
            return data  # type: ignore[no-any-return]
        await asyncio.sleep(0.1)


def run_body(ds_id: str, aliases: list[str], planned: int, **kw: Any) -> dict[str, Any]:
    return {
        "dataset_id": ds_id,
        "aliases": aliases,
        "cost_ceiling_micros": 1_000_000,
        "confirm_requests": planned,
        **kw,
    }


async def bench_setup(
    env: Env, email: str = "bn@a.test"
) -> tuple[httpx.AsyncClient, dict[str, str], str]:
    c, h = await env.login(email, WS_A)
    a, b = await add_provider(c, h, "a", REF_A), await add_provider(c, h, "b", REF_B)
    await c.put("/admin/routing-policies/good", json=policy_body(b), headers=h)
    await c.put("/admin/routing-policies/bad", json=policy_body(a), headers=h)
    ds = (await c.post("/admin/benchmarks/datasets", json=ds_body(), headers=h)).json()
    return c, h, str(ds["id"])


async def test_dataset_lifecycle_versions_and_validation(env: Env) -> None:
    c, h = await env.login("ds@a.test", WS_A)
    v1 = (await c.post("/admin/benchmarks/datasets", json=ds_body(2), headers=h)).json()
    v2 = (await c.post("/admin/benchmarks/datasets", json=ds_body(4), headers=h)).json()
    assert (v1["version"], v2["version"], v2["prompt_count"]) == (1, 2, 4)
    detail = (await c.get(f"/admin/benchmarks/datasets/{v2['id']}")).json()
    assert [p["id"] for p in detail["prompts"]] == ["p1", "p2", "p3", "p4"]
    assert [d["version"] for d in (await c.get("/admin/benchmarks/datasets")).json()["data"]] == [
        2,
        1,
    ]
    bad = [
        {"name": "x", "prompts": []},
        {"name": "", "prompts": [{"prompt": "a"}]},
        {"name": "x", "prompts": [{"prompt": ""}]},
        {"name": "x", "prompts": [{"prompt": "a" * 4001}]},
        {"name": "x", "prompts": [{"prompt": "a"}] * 51},
        {"name": "x", "prompts": [{"prompt": "a", "extra": 1}]},
        {"name": "x", "prompts": [{"prompt": "a"}], "workspace_id": WS_B},
    ]
    for body in bad:
        assert (
            await c.post("/admin/benchmarks/datasets", json=body, headers=h)
        ).status_code == 400, body
    assert (await c.delete(f"/admin/benchmarks/datasets/{v1['id']}", headers=h)).status_code == 200
    assert (await c.get(f"/admin/benchmarks/datasets/{v1['id']}")).status_code == 404


async def test_benchmark_permissions_and_tenant_isolation(env: Env) -> None:
    assert OWNER_URL
    await create_user(OWNER_URL, "view@a.test", PW, WS_A, "viewer")
    v = env.anon()
    hv = {
        "X-CSRF-Token": (
            await v.post("/admin/auth/login", json={"email": "view@a.test", "password": PW})
        ).json()["csrf_token"]
    }
    assert (
        await v.post("/admin/benchmarks/datasets", json=ds_body(), headers=hv)
    ).status_code == 403
    assert (
        await v.post("/admin/benchmarks", json=run_body("x", ["a", "b"], 1), headers=hv)
    ).status_code == 403
    assert (await v.get("/admin/benchmarks")).status_code == 200
    ca, ha, ds = await bench_setup(env)
    cb, hb = await env.login("b@b.test", WS_B)
    assert (await cb.get(f"/admin/benchmarks/datasets/{ds}")).status_code == 404
    assert (await cb.delete(f"/admin/benchmarks/datasets/{ds}", headers=hb)).status_code == 404
    assert (await cb.get("/admin/benchmarks/datasets")).json()["data"] == []
    r = await cb.post("/admin/benchmarks", json=run_body(ds, ["good", "bad"], 6), headers=hb)
    assert r.status_code == 404  # another workspace's dataset does not exist for B
    run = (
        await ca.post("/admin/benchmarks", json=run_body(ds, ["good", "bad"], 6), headers=ha)
    ).json()
    assert (await cb.get(f"/admin/benchmarks/{run['id']}")).status_code == 404
    assert (await cb.get(f"/admin/benchmarks/{run['id']}/results")).status_code == 404
    assert (await cb.post(f"/admin/benchmarks/{run['id']}/cancel", headers=hb)).status_code == 404
    assert (await cb.delete(f"/admin/benchmarks/{run['id']}", headers=hb)).status_code == 404
    assert (await cb.get("/admin/benchmarks")).json()["data"] == []
    await wait_done(ca, run["id"])


async def test_run_validation_rails(env: Env) -> None:
    c, h, ds = await bench_setup(env)
    cases = [
        (run_body(ds, ["good"], 3), 400),  # fewer than two aliases
        (run_body(ds, ["good", "good"], 6), 400),  # duplicates
        (run_body(ds, ["good", "nope"], 6), 404),  # unknown alias
        (run_body(ds, ["good", "bad"], 5), 400),  # wrong confirmation
        (run_body("bds_missing", ["good", "bad"], 6), 404),
        ({**run_body(ds, ["good", "bad"], 6), "repetitions": 6}, 400),
        ({**run_body(ds, ["good", "bad"], 6), "max_tokens": 999}, 400),
        ({**run_body(ds, ["good", "bad"], 6), "cost_ceiling_micros": -1}, 400),
        ({**run_body(ds, ["good", "bad"], 6), "evil": True}, 400),
    ]
    for body, status in cases:
        assert (await c.post("/admin/benchmarks", json=body, headers=h)).status_code == status, body
    r = await c.post("/admin/benchmarks", json=run_body(ds, ["good", "bad"], 5), headers=h)
    assert r.json()["error"]["code"] == "confirmation_required"
    assert (await c.get("/admin/benchmarks")).json()["data"] == []  # nothing was started
    big = (await c.post("/admin/benchmarks/datasets", json=ds_body(50, "big"), headers=h)).json()[
        "id"
    ]
    r = await c.post(
        "/admin/benchmarks", json=run_body(big, ["good", "bad"], 300, repetitions=3), headers=h
    )
    assert r.json()["error"]["code"] == "benchmark_too_large"


async def test_run_compares_aliases_and_records_evidence(env: Env, owner: AsyncEngine) -> None:
    c, h, ds = await bench_setup(env)
    await c.post("/admin/pricing", json=PRICE, headers=h)
    r = await c.post(
        "/admin/benchmarks", json=run_body(ds, ["good", "bad"], 12, repetitions=2), headers=h
    )
    assert (
        r.status_code == 201
        and r.json()["planned_requests"] == 12
        and r.json()["status"] == "running"
    )
    data = await wait_done(c, r.json()["id"])
    run = data["run"]
    assert (run["status"], run["completed_requests"]) == ("completed", 12) and run[
        "finished_at"
    ] is not None
    agg = {a["alias"]: a for a in data["aggregates"]}
    assert (agg["good"]["successes"], agg["good"]["errors"]) == (6, 0)
    assert (agg["bad"]["successes"], agg["bad"]["errors"], agg["bad"]["error_codes"]) == (
        0,
        6,
        ["unavailable"],
    )
    assert (
        agg["good"]["cost_micros"] == 48
        and agg["good"]["latency_p50_ms"] is not None
        and agg["bad"]["latency_p50_ms"] is None
    )
    assert "do not show that one model is better" in data["note"]
    env_info = run["environment"]
    assert env_info["python"] and {
        a["alias"]: a["policy_version"] for a in env_info["aliases"]
    } == {"good": 1, "bad": 1}
    assert env_info["aliases"][0]["routes"][0]["provider"] == "groq"
    results = (await c.get(f"/admin/benchmarks/{run['id']}/results")).json()["data"]
    assert len(results) == 12 and all(x["output"] is None for x in results)  # outputs are opt-in
    only_bad = (
        await c.get(f"/admin/benchmarks/{run['id']}/results", params={"alias": "bad"})
    ).json()["data"]
    assert {x["status"] for x in only_bad} == {"error"}
    # benchmark traffic is ordinary, observable gateway traffic
    first = next(x for x in results if x["status"] == "success")
    detail = (await c.get(f"/admin/requests/{first['request_id']}")).json()
    assert detail["status"] == "success" and detail["alias"] == "good"
    assert "benchmark" in [k["name"] for k in (await c.get("/admin/api-keys")).json()["data"]]
    assert (
        await owner_scalar(owner, "SELECT count(*) FROM benchmark_results WHERE output IS NOT NULL")
        == 0
    )
    unrated = await c.put(
        f"/admin/benchmarks/{run['id']}/results/{first['id']}/rating", json={"rating": 4}, headers=h
    )
    assert (unrated.status_code, unrated.json()["error"]["code"]) == (404, "result_not_found")


async def test_captured_outputs_can_be_rated_and_summarised(env: Env) -> None:
    c, h, ds = await bench_setup(env)
    run_id = (
        await c.post(
            "/admin/benchmarks",
            json=run_body(ds, ["good", "bad"], 6, capture_outputs=True),
            headers=h,
        )
    ).json()["id"]
    data = await wait_done(c, run_id)
    ok = [
        x
        for x in (await c.get(f"/admin/benchmarks/{run_id}/results")).json()["data"]
        if x["status"] == "success"
    ]
    assert len(ok) == 3 and all(x["output"] == "hello from B" for x in ok)
    for x, score in zip(ok, (5, 4, 3), strict=True):
        assert (
            await c.put(
                f"/admin/benchmarks/{run_id}/results/{x['id']}/rating",
                json={"rating": score},
                headers=h,
            )
        ).status_code == 200
    for bad in (0, 6, "x"):
        assert (
            await c.put(
                f"/admin/benchmarks/{run_id}/results/{ok[0]['id']}/rating",
                json={"rating": bad},
                headers=h,
            )
        ).status_code == 400
    agg = {a["alias"]: a for a in (await c.get(f"/admin/benchmarks/{run_id}")).json()["aggregates"]}
    assert (agg["good"]["rated"], agg["good"]["avg_rating"]) == (3, 4.0) and agg["bad"][
        "rated"
    ] == 0
    assert data["run"]["capture_outputs"] is True
    events = (await c.get("/admin/audit")).json()["data"]
    assert {"benchmark.dataset.create", "benchmark.run.start", "benchmark.result.rate"} <= {
        e["action"] for e in events
    }


async def test_cost_ceiling_stops_the_run(env: Env) -> None:
    c, h, ds = await bench_setup(env)
    await c.post("/admin/pricing", json=PRICE, headers=h)
    r = await c.post(
        "/admin/benchmarks",
        json=run_body(ds, ["good", "bad"], 12, repetitions=2, cost_ceiling_micros=8),
        headers=h,
    )
    data = await wait_done(c, r.json()["id"])
    run = data["run"]
    assert (
        run["status"] == "stopped_cost"
        and run["completed_requests"] < 12
        and run["spent_micros"] >= 8
    )


async def test_only_one_active_run_and_cancel_stops_work(env: Env) -> None:
    c, h = await env.login("one@a.test", WS_A)
    b = await add_provider(c, h, "b", REF_B)
    await c.put("/admin/routing-policies/good", json=policy_body(b), headers=h)
    await c.put("/admin/routing-policies/good2", json=policy_body(b), headers=h)
    ds = (await c.post("/admin/benchmarks/datasets", json=ds_body(50, "large"), headers=h)).json()[
        "id"
    ]
    first = await c.post(
        "/admin/benchmarks", json=run_body(ds, ["good", "good2"], 200, repetitions=2), headers=h
    )
    assert first.status_code == 201
    second = await c.post(
        "/admin/benchmarks", json=run_body(ds, ["good", "good2"], 200, repetitions=2), headers=h
    )
    assert (second.status_code, second.json()["error"]["code"]) == (409, "benchmark_running")
    assert (
        await c.delete(f"/admin/benchmarks/{first.json()['id']}", headers=h)
    ).status_code == 409  # cannot delete while running
    assert (await c.post(f"/admin/benchmarks/{first.json()['id']}/cancel", headers=h)).json()[
        "status"
    ] == "cancelled"
    await asyncio.sleep(0.5)
    run = (await c.get(f"/admin/benchmarks/{first.json()['id']}")).json()["run"]
    assert run["status"] == "cancelled" and run["completed_requests"] < 200
    assert (await c.post(f"/admin/benchmarks/{first.json()['id']}/cancel", headers=h)).json()[
        "error"
    ]["code"] == "not_running"
    count_then = run["completed_requests"]
    await asyncio.sleep(0.5)
    assert (await c.get(f"/admin/benchmarks/{first.json()['id']}")).json()["run"][
        "completed_requests"
    ] <= count_then + 2


async def test_interrupted_runs_are_reconciled_and_deletable(env: Env, owner: AsyncEngine) -> None:
    from sqlalchemy import text as sql

    c, h, ds = await bench_setup(env)
    run_id = (
        await c.post(
            "/admin/benchmarks",
            json=run_body(ds, ["good", "bad"], 6, capture_outputs=True),
            headers=h,
        )
    ).json()["id"]
    await wait_done(c, run_id)
    async with owner.begin() as conn:  # simulate a restart that cut a run off
        await conn.execute(
            sql("UPDATE benchmark_runs SET status = 'running', finished_at = NULL WHERE id = :i"),
            {"i": run_id},
        )
    listed = (await c.get("/admin/benchmarks")).json()["data"]
    assert listed[0]["status"] == "interrupted"
    assert (
        await owner_scalar(owner, "SELECT status FROM benchmark_runs WHERE id = :i", i=run_id)
        == "interrupted"
    )
    # a dataset in use cannot be deleted until its runs are gone; deleting a run removes its captured outputs
    assert (await c.delete(f"/admin/benchmarks/datasets/{ds}", headers=h)).json()["error"][
        "code"
    ] == "dataset_in_use"
    assert (await c.delete(f"/admin/benchmarks/{run_id}", headers=h)).status_code == 200
    assert await owner_scalar(owner, "SELECT count(*) FROM benchmark_results") == 0
    assert (await c.delete(f"/admin/benchmarks/datasets/{ds}", headers=h)).status_code == 200


async def test_benchmark_tables_enforce_rls_and_narrow_grants(
    env: Env, owner: AsyncEngine, db: Database
) -> None:
    from sqlalchemy import text as sql

    c, h, ds = await bench_setup(env)
    run_id = (
        await c.post(
            "/admin/benchmarks",
            json=run_body(ds, ["good", "bad"], 6, capture_outputs=True),
            headers=h,
        )
    ).json()["id"]
    await wait_done(c, run_id)
    for table in ("benchmark_datasets", "benchmark_runs", "benchmark_results"):
        assert (
            await owner_scalar(
                owner, "SELECT relforcerowsecurity FROM pg_class WHERE relname = :t", t=table
            )
            is True
        )
        async with db.tenant(WS_B) as conn:
            assert (await conn.execute(sql(f"SELECT count(*) FROM {table}"))).scalar() == 0  # noqa: S608
    for stmt in (
        "UPDATE benchmark_results SET output = 'tampered'",
        "UPDATE benchmark_results SET latency_ms = 0",
        "DELETE FROM benchmark_results",
        "UPDATE benchmark_runs SET aliases = ARRAY['x','y']",
    ):
        async with db.tenant(WS_A) as conn:
            with pytest.raises(Exception, match="permission denied"):
                await conn.execute(sql(stmt))
