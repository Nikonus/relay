"""Write docs/openapi.json from the real FastAPI app (no database connection needed)."""

import json
from pathlib import Path

from pydantic import SecretStr

from relay.admin.router import build_admin_router
from relay.auth.keys import ApiKeyService, InMemoryKeyRepository
from relay.core.config import Settings
from relay.gateway.app import create_app
from relay.policy.counters import InMemoryCounterStore
from relay.policy.engine import PolicyEngine
from relay.policy.ledger import InMemoryBudgetLedger
from relay.routing.engine import RoutingEngine
from relay.routing.models import RoutingPolicy
from relay.usage.events import InMemoryUsageSink


def build():
    settings = Settings(key_pepper=SecretStr("x" * 32), docs_enabled=True)
    keys = ApiKeyService(InMemoryKeyRepository(), settings.key_pepper)
    routing = RoutingEngine({}, {}, RoutingPolicy())
    policy = PolicyEngine(InMemoryCounterStore(), InMemoryBudgetLedger())
    usage = InMemoryUsageSink()
    # The admin router only needs its collaborators at request time, not to build the schema.
    router = build_admin_router(
        settings=settings,
        store=None,
        auth=None,
        keys=keys,
        routing_store=None,  # type: ignore[arg-type]
        resolver=None,
        pricing_store=None,
        pricing_cache=None,
        chat=None,  # type: ignore[arg-type]
        bench_store=object(),  # type: ignore[arg-type]
        bench_runner=object(),  # type: ignore[arg-type]
    )
    return create_app(
        settings=settings,
        keys=keys,
        routing=routing,
        policy=policy,
        usage=usage,
        admin_router=router,
    )


if __name__ == "__main__":
    out = Path(__file__).resolve().parents[1] / "docs" / "openapi.json"
    out.write_text(json.dumps(build().openapi(), indent=2, sort_keys=True) + "\n")
    print(f"wrote {out}")
