import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from relay.auth.keys import (
    SCOPE_CHAT,
    SCOPE_MODELS,
    ApiKeyService,
    AuthError,
    DuplicatePrefixError,
    KeyStatus,
)
from relay.core.config import Settings
from relay.db.engine import Database, StorageError
from relay.db.repos import SqlBudgetLedger, SqlKeyRepository, SqlUsageSink
from relay.gateway.app import create_app
from relay.policy.counters import InMemoryCounterStore
from relay.policy.engine import PolicyEngine
from relay.policy.ledger import LedgerError
from relay.policy.models import (
    BudgetPeriod,
    BudgetPolicy,
    EnforcementMode,
    ModelPrice,
    PriceTable,
    RateLimitPolicy,
    TokenLimits,
)
from relay.providers.mock import MockAdapter
from relay.routing.engine import RoutingEngine
from relay.routing.models import Attempt, AttemptStatus, ModelAlias, RoutingPolicy, Target
from relay.usage.events import UsageEvent, UsageStatus
from tests.conftest import WS_A, WS_B, owner_scalar

PEPPER = SecretStr("p" * 40)


def service(db: Database) -> ApiKeyService:
    return ApiKeyService(SqlKeyRepository(db), PEPPER)


# ---- keys ---------------------------------------------------------------------


async def test_key_roundtrip_preserves_policy(db: Database) -> None:
    svc = service(db)
    created = await svc.create_key(
        workspace_id=WS_A,
        scopes=frozenset({SCOPE_CHAT, SCOPE_MODELS}),
        expires_at=datetime.now(UTC) + timedelta(days=1),
        allowed_aliases=frozenset({"smart"}),
        rate_limit=RateLimitPolicy(10, 60),
        token_limits=TokenLimits(100, 200),
        budget=BudgetPolicy(5000, BudgetPeriod.DAILY, EnforcementMode.SOFT),
    )
    loaded = await SqlKeyRepository(db).get_by_prefix(created.record.prefix)
    assert loaded is not None
    assert loaded.id == created.record.id
    assert loaded.scopes == created.record.scopes
    assert loaded.allowed_aliases == frozenset({"smart"})
    assert loaded.rate_limit == RateLimitPolicy(10, 60)
    assert loaded.token_limits == TokenLimits(100, 200)
    assert loaded.budget == BudgetPolicy(5000, BudgetPeriod.DAILY, EnforcementMode.SOFT)
    assert loaded.status is KeyStatus.ACTIVE


async def test_plaintext_key_never_stored(db: Database, owner: AsyncEngine) -> None:
    created = await service(db).create_key(workspace_id=WS_A, scopes=frozenset({SCOPE_CHAT}))
    secret = created.plaintext.rsplit("_", 1)[1]
    dump = await owner_scalar(owner, "SELECT string_agg(t::text, ' ') FROM api_keys t")
    assert created.plaintext not in dump
    assert secret not in dump


async def test_authenticate_revoke_flow_against_postgres(db: Database) -> None:
    svc = service(db)
    created = await svc.create_key(workspace_id=WS_A, scopes=frozenset({SCOPE_CHAT}))
    header = f"Bearer {created.plaintext}"
    record = await svc.authenticate(header, required_scope=SCOPE_CHAT)
    assert record.workspace_id == WS_A
    stored = await SqlKeyRepository(db).get_by_prefix(created.record.prefix)
    assert stored is not None and stored.last_used_at is not None
    assert await svc.revoke(created.record.id, WS_A) is True
    assert await svc.revoke(created.record.id, WS_A) is True
    with pytest.raises(AuthError) as exc:
        await svc.authenticate(header, required_scope=SCOPE_CHAT)
    assert exc.value.code == "api_key_revoked"


async def test_duplicate_prefix_maps_to_domain_error(db: Database) -> None:
    repo = SqlKeyRepository(db)
    created = await service(db).create_key(workspace_id=WS_A, scopes=frozenset({SCOPE_CHAT}))
    with pytest.raises(DuplicatePrefixError):
        await repo.create(replace(created.record, id="key_other"))


async def test_last_used_write_is_throttled(db: Database, owner: AsyncEngine) -> None:
    repo = SqlKeyRepository(db)
    created = await service(db).create_key(workspace_id=WS_A, scopes=frozenset({SCOPE_CHAT}))
    t0 = datetime.now(UTC)
    await repo.touch_last_used(created.record.id, WS_A, t0)
    await repo.touch_last_used(created.record.id, WS_A, t0 + timedelta(seconds=10))
    got = await owner_scalar(
        owner, "SELECT last_used_at FROM api_keys WHERE id = :i", i=created.record.id
    )
    assert got == t0
    await repo.touch_last_used(created.record.id, WS_A, t0 + timedelta(seconds=61))
    got = await owner_scalar(
        owner, "SELECT last_used_at FROM api_keys WHERE id = :i", i=created.record.id
    )
    assert got == t0 + timedelta(seconds=61)


async def test_list_is_workspace_scoped(db: Database) -> None:
    svc = service(db)
    await svc.create_key(workspace_id=WS_A, scopes=frozenset({SCOPE_CHAT}))
    await svc.create_key(workspace_id=WS_B, scopes=frozenset({SCOPE_CHAT}))
    repo = SqlKeyRepository(db)
    assert [k.workspace_id for k in await repo.list_for_workspace(WS_A)] == [WS_A]


async def test_database_outage_raises_storage_error() -> None:
    dead = Database("postgresql+asyncpg://relay_app:x@127.0.0.1:1/none")
    with pytest.raises(StorageError):
        await SqlKeyRepository(dead).get_by_prefix("aaaaaaaa")
    with pytest.raises(LedgerError):
        await SqlBudgetLedger(dead).reserve(WS_A, "k", "2026-12", 1, 10)
    assert await dead.ping() is False
    await dead.dispose()


# ---- usage --------------------------------------------------------------------


async def test_usage_event_persisted_with_attempts_and_no_content(db: Database) -> None:
    created = await service(db).create_key(workspace_id=WS_A, scopes=frozenset({SCOPE_CHAT}))
    attempts = (
        Attempt("p", "m", 0, AttemptStatus.ERROR, None, 5.0, 0.2),
        Attempt("s", "m2", 0, AttemptStatus.SUCCESS, None, 7.5),
    )
    sink = SqlUsageSink(db)
    await sink.record(
        UsageEvent(
            "req_1",
            WS_A,
            created.record.id,
            "smart",
            UsageStatus.SUCCESS,
            datetime.now(UTC),
            12.5,
            provider="s",
            model="m2",
            input_tokens=3,
            output_tokens=4,
            cost_micros=9,
            fallback_used=True,
            attempts=attempts,
        )
    )
    (row,) = await sink.recent(WS_A)
    assert (row["provider"], row["input_tokens"], row["cost_micros"], row["cost_source"]) == (
        "s",
        3,
        9,
        "estimate",
    )
    assert row["fallback_used"] is True
    assert [a["status"] for a in row["attempts"]] == ["error", "success"]
    assert await sink.recent(WS_B) == []


async def test_duplicate_request_id_is_rejected(db: Database) -> None:
    created = await service(db).create_key(workspace_id=WS_A, scopes=frozenset({SCOPE_CHAT}))
    sink = SqlUsageSink(db)
    ev = UsageEvent(
        "req_dup", WS_A, created.record.id, "a", UsageStatus.ERROR, datetime.now(UTC), 1.0
    )
    await sink.record(ev)
    with pytest.raises(IntegrityError):
        await sink.record(ev)


# ---- ledger -------------------------------------------------------------------


async def make_key(db: Database, ws: str = WS_A) -> str:
    return (await service(db).create_key(workspace_id=ws, scopes=frozenset({SCOPE_CHAT}))).record.id


async def test_ledger_reserve_settle_spent(db: Database) -> None:
    ledger, key = SqlBudgetLedger(db), await make_key(db)
    assert await ledger.reserve(WS_A, key, "2026-12", 40, 100) is True
    assert await ledger.reserve(WS_A, key, "2026-12", 60, 100) is True
    assert await ledger.reserve(WS_A, key, "2026-12", 1, 100) is False
    assert await ledger.spent(WS_A, key, "2026-12") == 100
    await ledger.settle(WS_A, key, "2026-12", 60, 10)
    assert await ledger.spent(WS_A, key, "2026-12") == 50
    await ledger.settle(WS_A, key, "2026-12", 500, 0)
    assert await ledger.spent(WS_A, key, "2026-12") == 0


async def test_ledger_rejects_first_reservation_over_ceiling(db: Database) -> None:
    ledger, key = SqlBudgetLedger(db), await make_key(db)
    assert await ledger.reserve(WS_A, key, "2026-12", 101, 100) is False
    assert await ledger.spent(WS_A, key, "2026-12") == 0


async def test_ledger_soft_mode_never_refuses(db: Database) -> None:
    ledger, key = SqlBudgetLedger(db), await make_key(db)
    for _ in range(3):
        assert await ledger.reserve(WS_A, key, "2026-12", 100, None) is True
    assert await ledger.spent(WS_A, key, "2026-12") == 300


async def test_ledger_is_exact_under_concurrency(db: Database) -> None:
    ledger, key = SqlBudgetLedger(db), await make_key(db)
    results = await asyncio.gather(
        *(ledger.reserve(WS_A, key, "2026-12", 10, 100) for _ in range(30))
    )
    assert sum(results) == 10
    assert await ledger.spent(WS_A, key, "2026-12") == 100


async def test_ledger_is_tenant_isolated(db: Database) -> None:
    ledger, key_a = SqlBudgetLedger(db), await make_key(db, WS_A)
    await ledger.reserve(WS_A, key_a, "2026-12", 50, 100)
    assert await ledger.spent(WS_B, key_a, "2026-12") == 0
    with pytest.raises(LedgerError):  # B cannot create rows pointing at A's key
        await ledger.reserve(WS_B, key_a, "2026-12", 1, 100)
    assert await ledger.spent(WS_A, key_a, "2026-12") == 50


async def test_usage_cannot_reference_another_workspaces_key(db: Database) -> None:
    key_a = await make_key(db, WS_A)
    ev = UsageEvent("req_x", WS_B, key_a, "a", UsageStatus.ERROR, datetime.now(UTC), 1.0)
    with pytest.raises(IntegrityError):
        await SqlUsageSink(db).record(ev)


# ---- end to end ---------------------------------------------------------------


async def test_gateway_end_to_end_on_postgres(db: Database, owner: AsyncEngine) -> None:
    settings = Settings(key_pepper=PEPPER)
    keys = ApiKeyService(SqlKeyRepository(db), settings.key_pepper)
    primary = MockAdapter(name="primary")
    routing = RoutingEngine(
        {"primary": primary},
        {"smart": ModelAlias("smart", (Target("primary", "mock-small"),))},
        RoutingPolicy(),
    )
    prices = PriceTable({"primary/mock-small": ModelPrice(1_000_000, 1_000_000)})
    policy = PolicyEngine(InMemoryCounterStore(), SqlBudgetLedger(db), prices)
    app = create_app(
        settings=settings,
        keys=keys,
        routing=routing,
        policy=policy,
        usage=SqlUsageSink(db),
        readiness=[db.ping],
    )
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
    created = await keys.create_key(
        workspace_id=WS_A, scopes=frozenset({SCOPE_CHAT}), budget=BudgetPolicy(10_000)
    )
    headers = {"Authorization": f"Bearer {created.plaintext}"}
    payload = {"model": "smart", "messages": [{"role": "user", "content": "private zebra prompt"}]}

    assert (await client.get("/health/ready")).json() == {"status": "ready"}
    r = await client.post("/v1/chat/completions", json=payload, headers=headers)
    assert r.status_code == 200

    (row,) = await SqlUsageSink(db).recent(WS_A)
    assert row["request_id"] == r.headers["x-request-id"]
    assert row["status"] == "success" and row["cost_micros"] > 0
    spent = await SqlBudgetLedger(db).spent(
        WS_A, created.record.id, datetime.now(UTC).strftime("%Y-%m")
    )
    assert spent == row["cost_micros"]

    everything = await owner_scalar(
        owner,
        "SELECT coalesce((SELECT string_agg(t::text, ' ') FROM usage_records t), '') "
        "|| coalesce((SELECT string_agg(t::text, ' ') FROM audit_events t), '')",
    )
    assert "zebra" not in everything

    await keys.revoke(created.record.id, WS_A)
    again = await client.post("/v1/chat/completions", json=payload, headers=headers)
    assert (again.status_code, again.json()["error"]["code"]) == (401, "api_key_revoked")
    await client.aclose()


async def test_readiness_fails_when_database_down() -> None:
    dead = Database("postgresql+asyncpg://relay_app:x@127.0.0.1:1/none")
    settings = Settings(key_pepper=PEPPER)
    app = create_app(
        settings=settings,
        keys=ApiKeyService(SqlKeyRepository(dead), PEPPER),
        routing=RoutingEngine({}, {}, RoutingPolicy()),
        policy=PolicyEngine(InMemoryCounterStore(), SqlBudgetLedger(dead)),
        usage=SqlUsageSink(dead),
        readiness=[dead.ping],
    )
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
    r = await client.get("/health/ready")
    assert (r.status_code, r.json()) == (503, {"status": "unavailable"})
    auth = await client.post(
        "/v1/chat/completions",
        json={"model": "x", "messages": [{"role": "user", "content": "hi"}]},
        headers={"Authorization": "Bearer rl_aaaaaaaa_" + "a" * 48},
    )
    assert (auth.status_code, auth.json()["error"]["code"]) == (503, "service_unavailable")
    await client.aclose()
    await dead.dispose()


# keep text import used for linters when tests are trimmed
_ = text
