# Relay

Relay is a self-hostable AI gateway. Applications call one OpenAI-compatible endpoint; Relay authenticates
the API key, applies limits and budgets, routes the request to a configured provider, retries or falls back
within strict bounds, and records redacted usage metadata. A web console manages keys, providers, routing
policies, pricing, usage and request logs.

It is a portfolio-grade project. It has not been deployed by this repository, has not had an independent
security review, and makes no uptime or throughput promises. See [Limitations](#limitations).

## What it does

- **One API.** `POST /v1/chat/completions` and `GET /v1/models`, authenticated with gateway API keys.
- **Routing.** Model aliases map to ordered routes across provider configs (Groq, OpenRouter, or a deterministic mock).
  Policies are versioned and every request records the policy version that served it.
- **Streaming.** `stream: true` returns OpenAI-style server-sent events. Retry and fallback apply until the first chunk;
  after that a provider failure is reported as an error event and never replayed ([ADR 0006](docs/adr/0006-streaming.md)).
- **Bounded reliability.** Deadline, attempt limit, jittered retry, `Retry-After` support, per-provider circuit breaker,
  and per-key, per-workspace and per-provider concurrency limits. Invalid requests, content rejections, budget
  exhaustion and unknown errors are never retried or routed around.
- **Policy.** Model allow-lists, token limits, rate limits (in-memory or Redis), and hard or soft budgets.
- **Cost estimates.** A versioned pricing catalog with source URL and effective date. Every request records which
  catalog entry priced it, or `unpriced`. Costs are estimates, never invoices.
- **Multi-tenancy.** PostgreSQL row-level security isolates workspaces in the database, not only in application code.
- **Observability.** Redacted request records with per-attempt timing, gateway overhead measured separately from provider
  time, an overview endpoint, and optional Prometheus metrics.
- **Benchmark lab.** Run one fixed prompt dataset through 2 to 6 model aliases and compare latency, errors, tokens and estimated
  cost, with blind human rating of captured outputs. Capped at 200 requests per run, one active run per workspace, an explicit
  confirmation of the request count, and a cost ceiling ([ADR 0008](docs/adr/0008-benchmark-lab.md)).
- **Console.** Next.js dashboard: overview, playground, API keys, providers, routing, pricing, usage, requests, audit log, settings.

Prompts and completions are never stored or logged, with one explicit exception: benchmark datasets (prompts you write) and,
only if you choose it for a run, captured outputs. See the privacy notice.

## Architecture

```mermaid
flowchart LR
  client[Client app] -->|Bearer API key| gw
  browser[Browser] --> web[Next.js console]
  web -->|/admin proxy, session cookie| gw
  subgraph api [FastAPI modular monolith]
    gw[Edge: auth, validation] --> chat[Chat service]
    chat --> pol[Policy engine]
    chat --> rt[Routing engine + circuit breaker]
    rt --> ad[Provider adapters]
    gw --> adm[Admin API]
  end
  pol --> redis[(Redis: counters)]
  pol --> pg[(PostgreSQL + RLS)]
  adm --> pg
  chat --> pg
  ad --> prov[Groq / OpenRouter]
```

More detail: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [threat model](docs/THREAT_MODEL.md),
[security checklist](docs/SECURITY_CHECKLIST.md), [ADRs](docs/adr), [spec coverage](docs/SPEC_COVERAGE.md), [metrics](docs/METRICS.md),
[load test](docs/LOADTEST.md), [deployment](docs/DEPLOYMENT.md), [OpenAPI](docs/openapi.json).

## Stack

Python 3.12, FastAPI, SQLAlchemy (asyncpg), Alembic, PostgreSQL 16, Redis (optional), httpx, Argon2, prometheus-client.
Next.js 16, React 19, TypeScript, plain CSS design tokens. Tests: pytest, Vitest and Testing Library.

## Quick start (Docker Compose)

```bash
cp .env.example .env     # set DB_OWNER_PASSWORD, DB_APP_PASSWORD, RELAY_KEY_PEPPER (32+ random characters)
docker compose up --build
# create a workspace, a user and a key (the key is printed once)
docker compose run --rm -e RELAY_DATABASE_OWNER_URL=postgresql+asyncpg://relay_owner:$DB_OWNER_PASSWORD@db/relay \
  api python -m relay.cli create-workspace demo "My workspace"
```

The compose file has not been run in the environment where this repository was written (no Docker there).
The same steps were exercised without Docker as shown below.

## Quick start (local, without Docker)

```bash
pip install -e ".[dev]"
export RELAY_KEY_PEPPER=$(python -c "import secrets; print(secrets.token_hex(32))")
export RELAY_DATABASE_OWNER_URL=postgresql+asyncpg://relay_owner:...@localhost/relay   # schema owner
export RELAY_DATABASE_URL=postgresql+asyncpg://relay_app:...@localhost/relay           # runtime role
alembic upgrade head                                   # creates the relay_app role (NOLOGIN)
psql ... -c "ALTER ROLE relay_app LOGIN PASSWORD '...'"
python -m relay.cli create-workspace demo "My workspace"
python -m relay.cli create-user you@example.com demo --role owner     # prompts for a password
KEY=$(python -m relay.cli create-key demo)                            # printed once
RELAY_COOKIE_SECURE=false uvicorn --factory relay.main:build_app &    # false only for local HTTP

curl localhost:8000/v1/models -H "Authorization: Bearer $KEY"
curl localhost:8000/v1/chat/completions -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model":"mock-small","messages":[{"role":"user","content":"hello"}]}'
```

Streaming: add `"stream": true` and `curl -N` to see events arrive.

Smoke test any running deployment (also used for post-deploy evidence): `python scripts/smoke.py --api URL --key "$KEY" --console URL --email ... --password ...`.

Console: `cd web && npm ci && RELAY_API_URL=http://127.0.0.1:8000 npm run dev`, then open http://localhost:3000.
Demo data: `python -m relay.cli seed-demo` creates a workspace named "Demo workspace (synthetic data)" with
clearly labelled synthetic usage records.

## Using a real provider

1. The operator sets a server environment variable named `RELAY_PROVIDER_SECRET_<NAME>` to the provider key.
2. In the console (Providers) add a provider that references that variable name. Relay never stores or shows the value.
3. In Routing, create an alias that points at the provider and one of its allowed models.
4. In Pricing, add the provider's published rates with a source link (otherwise costs show as unpriced).

Free tiers change often. Check the provider's current limits and data-use terms before sending real prompts.

## Configuration

| Variable | Purpose | Default |
| --- | --- | --- |
| `RELAY_KEY_PEPPER` | Server secret for API-key hashing, 32+ characters (required) | none |
| `RELAY_DATABASE_URL` | Runtime database URL, as the unprivileged `relay_app` role (required) | none |
| `RELAY_DATABASE_OWNER_URL` | Schema owner URL for migrations and CLI admin commands | none |
| `RELAY_REDIS_URL` | Distributed rate-limit counters; without it counters are per process | none |
| `RELAY_COOKIE_SECURE` | `Secure` flag on the session cookie; only disable for local HTTP | `true` |
| `RELAY_HSTS` | Send Strict-Transport-Security; enable only once HTTPS is confirmed | `false` |
| `RELAY_CORS_ORIGINS` | JSON list of explicit origins; `*` is rejected | `[]` |
| `RELAY_DOCS_ENABLED` | Serve `/docs` and `/openapi.json` | `false` |
| `RELAY_METRICS_TOKEN` | Enables `GET /metrics` with this bearer token | unset (404) |
| `RELAY_MOCK_ENABLED` | Built-in demo aliases `mock-small` and `mock-large` | `true` |
| `RELAY_SESSION_TTL_S` | Console session lifetime | `28800` |
| `RELAY_LOGIN_IP_LIMIT` / `RELAY_LOGIN_ACCOUNT_LIMIT` | Sign-in attempts per 5 minutes per IP / per account | `30` / `5` |
| `RELAY_STREAM_MAX_S` | Hard cap on one streamed response's duration (seconds) | `300` |
| `RELAY_WORKSPACE_MAX_CONCURRENCY` / `RELAY_PROVIDER_MAX_CONCURRENCY` | In-flight caps, per process | `100` / `50` |
| `RELAY_MAX_BODY_BYTES` | Request body limit | `1000000` |
| `RELAY_PROVIDER_SECRET_*` | Provider credentials, referenced by name from provider configs | none |
| `RELAY_API_URL` (web) | API origin the console proxies `/admin` to | `http://127.0.0.1:8000` |

## Migrations

`alembic upgrade head` as the schema owner. It creates tables, row-level-security policies, grants and the
`relay_app` role. Run it as a controlled release step; take a backup before upgrading a database that holds data.

## Tests and checks

```bash
export RELAY_TEST_OWNER_URL=postgresql+asyncpg://relay_owner:...@localhost/relay_test
export RELAY_TEST_APP_URL=postgresql+asyncpg://relay_app:app_pw@localhost/relay_test
ruff check . && ruff format --check . && mypy src tests && pytest -q      # 388 tests
cd web && npm run lint && npm test && npm run build                       # 68 tests
```

Database tests drop and recreate the `public` schema of the test database. Without the two URLs they are skipped.
A green run proves only what these checks cover. It does not prove production reliability or security.

## Limitations

- Not deployed by this repository; no live URL, no uptime claim.
- No independent security review. [docs/SECURITY_CHECKLIST.md](docs/SECURITY_CHECKLIST.md) lists what is tested and what is not.
- Streaming covers plain chat deltas. No tool calls, multiple choices or resumable streams, and the console playground does not stream.
- Groq and OpenRouter adapters are tested against mocked transports only; no live provider smoke test has been run.
- Concurrency limits and circuit breaker state are per process. Several instances need Redis-backed variants for global caps.
- Budgets count only models that have a catalog price.
- New workspace members are added by an operator with the CLI; there is no invitation flow.
- The console was type-checked, unit-tested, built and exercised over HTTP, but not checked in a real browser or by automated end-to-end tests.
- Load numbers are from one small machine with the client, API and database together ([docs/LOADTEST.md](docs/LOADTEST.md)).
- Benchmark runs execute in the API process: a restart marks a running benchmark `interrupted` rather than resuming it. The cost
  ceiling can be overshot by the few requests in flight. Quality is measured only by human ratings; there is no automatic scoring.
- No automatic data retention or deletion; see the privacy notice in the console.
- Prompt versioning, latency-aware routing and semantic caching are intentionally not built.
