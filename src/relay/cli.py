"""Operator CLI. Plaintext keys are printed once to the operator's terminal only."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from relay.admin.security import hash_password
from relay.auth.keys import ALL_SCOPES, ApiKeyService
from relay.db.engine import Database
from relay.db.repos import SqlKeyRepository
from relay.policy.models import BudgetPolicy, RateLimitPolicy


async def create_workspace(owner_url: str, workspace_id: str, name: str) -> None:
    engine = create_async_engine(owner_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO workspaces (id, name) VALUES (:i, :n)"),
                {"i": workspace_id, "n": name},
            )
    finally:
        await engine.dispose()


async def create_user(
    owner_url: str, email: str, password: str, workspace_id: str, role: str
) -> str:
    import secrets

    user_id = f"usr_{secrets.token_hex(8)}"
    engine = create_async_engine(owner_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO users (id, email, password_hash) VALUES (:i, :e, :h)"),
                {"i": user_id, "e": email.strip().lower(), "h": hash_password(password)},
            )
            await conn.execute(
                text(
                    "INSERT INTO workspace_members (workspace_id, user_id, role) VALUES (:w, :u, :r)"
                ),
                {"w": workspace_id, "u": user_id, "r": role},
            )
    finally:
        await engine.dispose()
    return user_id


async def purge_sessions(owner_url: str) -> int:
    engine = create_async_engine(owner_url)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text("DELETE FROM sessions WHERE expires_at < now()"))
            return int(result.rowcount)
    finally:
        await engine.dispose()


async def seed_demo(
    owner_url: str, app_url: str, pepper: SecretStr, workspace_id: str = "demo"
) -> int:
    """Create a clearly labelled demo workspace with SYNTHETIC usage. Returns events created."""
    import random
    from datetime import UTC, datetime, timedelta

    from relay.core.errors import ErrorClass
    from relay.db.repos import SqlUsageSink
    from relay.policy.pricing import PricingStore
    from relay.routing.models import Attempt, AttemptStatus, RoutingPolicy
    from relay.routing.store import PolicyRoute, RoutingStore
    from relay.usage.events import UsageEvent, UsageStatus

    engine = create_async_engine(owner_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO workspaces (id, name, is_demo) VALUES (:i, :n, true)"),
                {"i": workspace_id, "n": "Demo workspace (synthetic data)"},
            )
    finally:
        await engine.dispose()

    db = Database(app_url)
    try:
        routes = RoutingStore(db)
        cfg = await routes.create_provider(workspace_id, "demo-mock", "mock", None, ["demo-model"])
        await routes.put_policy(
            workspace_id, "demo", [PolicyRoute(cfg.id, "demo-model")], RoutingPolicy(), "seed"
        )
        await PricingStore(db).add(
            workspace_id,
            "mock",
            "demo-model",
            500_000,
            1_500_000,
            None,
            datetime(2026, 1, 1).date(),
            "seed",
        )
        service = ApiKeyService(SqlKeyRepository(db), pepper)
        key = await service.create_key(
            workspace_id=workspace_id, name="demo-seed", scopes=frozenset({"chat:completions"})
        )
        await service.revoke(key.record.id, workspace_id)
        sink, rng, now, count = SqlUsageSink(db), random.Random(7), datetime.now(UTC), 0  # noqa: S311
        for i in range(240):
            when = now - timedelta(minutes=rng.randint(1, 7 * 24 * 60))
            roll = rng.random()
            tin, tout = rng.randint(20, 400), rng.randint(10, 300)
            lat = rng.uniform(80, 900)
            if roll < 0.06:
                ev = UsageEvent(
                    f"req_demo_{i:04d}",
                    workspace_id,
                    key.record.id,
                    "demo",
                    UsageStatus.REJECTED,
                    when,
                    rng.uniform(1, 6),
                    error_code="rate_limit_exceeded",
                )
            elif roll < 0.12:
                att: tuple[Attempt, ...] = (
                    Attempt(
                        cfg.id,
                        "demo-model",
                        0,
                        AttemptStatus.ERROR,
                        ErrorClass.UNAVAILABLE,
                        lat,
                        0.2,
                    ),
                )
                ev = UsageEvent(
                    f"req_demo_{i:04d}",
                    workspace_id,
                    key.record.id,
                    "demo",
                    UsageStatus.ERROR,
                    when,
                    lat + 20,
                    error_code="unavailable",
                    attempts=att,
                    routing_policy_version=1,
                )
            else:
                fb = roll < 0.2
                att = (
                    (
                        Attempt(
                            cfg.id,
                            "demo-model",
                            0,
                            AttemptStatus.ERROR,
                            ErrorClass.TIMEOUT,
                            1000.0,
                            0.2,
                        ),
                    )
                    if fb
                    else ()
                ) + (
                    Attempt(cfg.id, "demo-model", 1 if fb else 0, AttemptStatus.SUCCESS, None, lat),
                )
                total = sum(a.latency_ms for a in att) + rng.uniform(2, 9)
                cost = -(-(tin * 500_000 + tout * 1_500_000) // 1_000_000)
                ev = UsageEvent(
                    f"req_demo_{i:04d}",
                    workspace_id,
                    key.record.id,
                    "demo",
                    UsageStatus.SUCCESS,
                    when,
                    total,
                    provider="mock",
                    model="demo-model",
                    input_tokens=tin,
                    output_tokens=tout,
                    cost_micros=cost,
                    fallback_used=False,
                    attempts=att,
                    routing_policy_version=1,
                )
            await sink.record(ev)
            count += 1
        return count
    finally:
        await db.dispose()


async def create_key(
    app_url: str,
    pepper: SecretStr,
    workspace_id: str,
    scopes: frozenset[str],
    rate_limit: RateLimitPolicy | None = None,
    budget: BudgetPolicy | None = None,
) -> str:
    db = Database(app_url)
    try:
        service = ApiKeyService(SqlKeyRepository(db), pepper)
        created = await service.create_key(
            workspace_id=workspace_id, scopes=scopes, rate_limit=rate_limit, budget=budget
        )
        return created.plaintext
    finally:
        await db.dispose()


def _env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"{name} is required")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="relay")
    sub = parser.add_subparsers(dest="command", required=True)
    ws = sub.add_parser("create-workspace", help="needs RELAY_DATABASE_OWNER_URL")
    ws.add_argument("workspace_id")
    ws.add_argument("name")
    user = sub.add_parser(
        "create-user",
        help="needs RELAY_DATABASE_OWNER_URL; password via prompt or RELAY_NEW_USER_PASSWORD",
    )
    user.add_argument("email")
    user.add_argument("workspace_id")
    user.add_argument("--role", choices=["owner", "admin", "viewer"], default="owner")
    sub.add_parser(
        "purge-sessions", help="needs RELAY_DATABASE_OWNER_URL; deletes expired sessions"
    )
    sub.add_parser(
        "seed-demo", help="needs owner + app URLs and RELAY_KEY_PEPPER; creates workspace 'demo'"
    )
    key = sub.add_parser("create-key", help="needs RELAY_DATABASE_URL and RELAY_KEY_PEPPER")
    key.add_argument("workspace_id")
    key.add_argument("--scopes", nargs="+", default=sorted(ALL_SCOPES))
    key.add_argument("--rate-limit", help="REQUESTS/WINDOW_SECONDS, e.g. 60/60")
    key.add_argument("--budget-micros", type=int, help="monthly hard ceiling in micro-USD")
    args = parser.parse_args(argv)

    if args.command == "create-workspace":
        asyncio.run(
            create_workspace(_env("RELAY_DATABASE_OWNER_URL"), args.workspace_id, args.name)
        )
        print(f"workspace {args.workspace_id} created")
        return 0

    if args.command == "create-user":
        import getpass

        password = os.environ.get("RELAY_NEW_USER_PASSWORD") or getpass.getpass("Password: ")
        user_id = asyncio.run(
            create_user(
                _env("RELAY_DATABASE_OWNER_URL"), args.email, password, args.workspace_id, args.role
            )
        )
        print(f"user {user_id} created as {args.role} in {args.workspace_id}")
        return 0

    if args.command == "purge-sessions":
        print(
            f"{asyncio.run(purge_sessions(_env('RELAY_DATABASE_OWNER_URL')))} expired sessions deleted"
        )
        return 0
    if args.command == "seed-demo":
        n = asyncio.run(
            seed_demo(
                _env("RELAY_DATABASE_OWNER_URL"),
                _env("RELAY_DATABASE_URL"),
                SecretStr(_env("RELAY_KEY_PEPPER")),
            )
        )
        print(f"demo workspace created with {n} synthetic requests")
        return 0

    rate = None
    if args.rate_limit:
        requests, _, window = args.rate_limit.partition("/")
        rate = RateLimitPolicy(int(requests), int(window))
    budget = BudgetPolicy(args.budget_micros) if args.budget_micros is not None else None
    plaintext = asyncio.run(
        create_key(
            _env("RELAY_DATABASE_URL"),
            SecretStr(_env("RELAY_KEY_PEPPER")),
            args.workspace_id,
            frozenset(args.scopes),
            rate,
            budget,
        )
    )
    print("API key (shown once, store it now):", file=sys.stderr)
    print(plaintext)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
