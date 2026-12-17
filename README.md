<!--
  Relay README — maintained by Nikhil Dubey.
  Keep capabilities and operational claims aligned with the code and test evidence.
-->

<div align="center">

<img src="assets/relay-flow.svg" alt="Animated Relay request-routing architecture" width="100%" />

# Relay

### One gateway. Many models. Clear control.

**A self-hostable, OpenAI-compatible AI gateway for routing, policy enforcement, cost visibility, and operational control.**

<p>
  <a href="https://github.com/Nikonus/relay"><img src="https://img.shields.io/badge/project-Relay-0ea5e9?style=for-the-badge&logo=github&logoColor=white" alt="Relay project" /></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/FastAPI-API-009688?style=for-the-badge&logo=fastapi&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/Next.js-16-black?style=for-the-badge&logo=nextdotjs" alt="Next.js 16" />
  <img src="https://img.shields.io/badge/PostgreSQL-16-4169E1?style=for-the-badge&logo=postgresql&logoColor=white" alt="PostgreSQL 16" />
</p>

[Architecture](docs/ARCHITECTURE.md) · [Deployment](docs/DEPLOYMENT.md) · [Threat model](docs/THREAT_MODEL.md) · [API specification](docs/openapi.json)

</div>

---

## The idea

Integrating multiple LLM providers should not mean scattering provider credentials, retry logic, rate limits, and usage tracking across every application.

Relay puts those responsibilities behind one controlled gateway. A client sends an OpenAI-compatible request; Relay authenticates it, evaluates workspace policy, selects a provider route, applies bounded retry/fallback behavior, and records redacted operational metadata.

The result is one integration point with explicit controls over **who can call models, which routes they can use, and what those calls are estimated to cost.**

## What Relay provides

| Capability | What it does |
| --- | --- |
| **Unified API** | OpenAI-compatible `/v1/chat/completions` and `/v1/models` endpoints |
| **Provider routing** | Model aliases map to ordered provider routes, with versioned routing policies |
| **Bounded resilience** | Deadlines, attempt caps, jittered retries, `Retry-After`, and per-provider circuit breakers |
| **Streaming** | Server-sent events with an explicit no-replay boundary after the first chunk |
| **Workspace isolation** | PostgreSQL row-level security, not just application-level tenant filters |
| **Policy enforcement** | Model allow-lists, token limits, rate limits, concurrency controls, and budgets |
| **Cost visibility** | Versioned pricing catalog with source and effective date; estimates are not invoices |
| **Operational insight** | Redacted request history, per-attempt timing, gateway overhead, and optional Prometheus metrics |
| **Benchmark lab** | Compare 2–6 model aliases against a fixed prompt set with capped runs and optional blind human ratings |
| **Admin console** | Next.js dashboard for keys, providers, routing, pricing, usage, requests, audit log, and settings |

### Request lifecycle

```mermaid
flowchart LR
    A[Client application] -->|Bearer key| B[Relay API]
    B --> C[Authentication & validation]
    C --> D[Workspace policy]
    D --> E[Routing engine]
    E --> F{Provider route}
    F --> G[Provider adapter]
    G --> H[LLM provider]
    H --> I[Response / stream]
    B --> J[(PostgreSQL + RLS)]
    D --> K[(Redis counters)]
    E --> J
    B --> L[Redacted telemetry]
```

For the deeper design, see [Architecture](docs/ARCHITECTURE.md) and the [Architecture Decision Records](docs/adr/).

## Built with

| Layer | Technologies |
| --- | --- |
| API | Python 3.11+, FastAPI, Pydantic, HTTPX |
| Data | PostgreSQL 16, SQLAlchemy async, asyncpg, Alembic |
| Coordination | Redis (optional; distributed rate-limit counters) |
| Security | Argon2, hashed gateway keys, session cookies, PostgreSQL RLS |
| Web console | Next.js 16, React 19, TypeScript, CSS design tokens |
| Quality | pytest, Ruff, mypy, Vitest, Testing Library |

## Run locally

### Prerequisites

- Docker Engine and Docker Compose **or** Python 3.11+ and Node.js for the console.
- PostgreSQL 16.
- Redis is optional for local single-process rate-limit counters.
- Provider credentials are optional when using the built-in mock provider. For dashboard BYOK, configure `RELAY_ENCRYPTION_KEY` as a URL-safe base64 encoding of 32 random bytes.

### Docker Compose

```bash
git clone https://github.com/Nikonus/relay.git
cd relay
cp .env.example .env
```

Set the required values in `.env`:

- `DB_OWNER_PASSWORD`
- `DB_APP_PASSWORD`
- `RELAY_KEY_PEPPER` — use at least 32 random characters.

Then start the stack:

```bash
docker compose up --build
```

Create a workspace and its first owner key:

```bash
docker compose run --rm \
  -e RELAY_DATABASE_OWNER_URL="postgresql+asyncpg://relay_owner:$DB_OWNER_PASSWORD@db/relay" \
  api python -m relay.cli create-workspace demo "My workspace"
```

The key is printed once. Store it securely.

### Local API setup (without Docker)

Install the project and its development dependencies:

```bash
pip install -e ".[dev]"
export RELAY_KEY_PEPPER="$(python -c 'import secrets; print(secrets.token_hex(32))')"
```

Configure `RELAY_DATABASE_OWNER_URL` and `RELAY_DATABASE_URL` for separate schema-owner and runtime roles, then run:

```bash
alembic upgrade head
python -m relay.cli create-workspace demo "My workspace"
python -m relay.cli create-user you@example.com demo --role owner
KEY=$(python -m relay.cli create-key demo)
RELAY_COOKIE_SECURE=false uvicorn --factory relay.main:build_app
```

Use `RELAY_COOKIE_SECURE=false` only for local HTTP development.

### Verify the API

With the API running:

```bash
curl http://localhost:8000/v1/models \
  -H "Authorization: Bearer $KEY"

curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "mock-small",
    "messages": [{"role": "user", "content": "Explain what Relay does."}]
  }'
```

To test streaming, add `"stream": true` and use `curl -N`.

### Start the web console

```bash
cd web
npm ci
RELAY_API_URL=http://127.0.0.1:8000 npm run dev
```

Open [http://localhost:3000](http://localhost:3000).

For complete environment and production deployment guidance, read [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) and [.env.example](.env.example).

## Connect a real provider

The dashboard supports workspace-owned API credentials (BYOK). Configure `RELAY_ENCRYPTION_KEY` on the API service
before users add credentials. The key must be a URL-safe base64 encoding of 32 random bytes, must not be committed, and
must be backed up securely. Losing it makes saved provider credentials unrecoverable.

Initial catalog: OpenAI, Google Gemini, DeepSeek, xAI (Grok), Mistral AI, Together AI, Fireworks AI, Cerebras, Groq,
and OpenRouter. In **Providers**, choose a provider, enter its API key and allowed model IDs. Relay encrypts the key
before database storage. Arbitrary provider URLs are deliberately not accepted. Claude/Anthropic native API support is
not part of this first batch.

In **Routing**, create a model alias and point it to an allowed provider model. In **Pricing**, enter the published rates
with their source URL and effective date. The shared adapter currently implements the supported OpenAI-compatible
chat-completions subset; provider-specific features and parameter differences are not implied. Provider adapters are
tested with mocked transports; live smoke tests against paid/free provider accounts remain outstanding. Check each
provider's current limits and data-use terms before sending real traffic.

## Quality checks

Backend:

```bash
ruff check .
ruff format --check .
mypy src tests
pytest -q
```

Web console:

```bash
cd web
npm run lint
npm test
npm run build
```

The backend and web test suites are run in CI. Test counts can change as coverage evolves; check the latest [GitHub Actions runs](https://github.com/Nikonus/relay/actions) for the current results. Database-backed tests require the two test database URLs described in the project configuration; without them, those tests are skipped.

A passing test suite demonstrates only the behavior covered by those tests. It is not a production security certification or a substitute for live infrastructure testing.

## Security and privacy

- Gateway API keys are stored as hashes; the key is shown only when created.
- Workspace BYOK provider credentials are encrypted with an application-managed Fernet key before database storage and are never returned by the API; legacy environment-variable references remain supported.
- PostgreSQL row-level security enforces workspace isolation at the database layer.
- Request and usage records are redacted; prompts and completions are not stored in ordinary request logs.
- Benchmark prompts are user-authored datasets. Captured benchmark outputs are retained only when explicitly selected for a run.

Read the [Threat Model](docs/THREAT_MODEL.md), [Security Checklist](docs/SECURITY_CHECKLIST.md), and [Privacy notice in the console](web/).

## Honest project status

Relay is a substantial engineering project, but it should not be mistaken for a hosted production service.

- **Deployment:** the console is deployed at [relay-console-smoky.vercel.app](https://relay-console-smoky.vercel.app) and the API at [relay-api-t4en.onrender.com](https://relay-api-t4en.onrender.com). The API runs on Render's free tier and may cold-start after inactivity.
- **Security:** no independent security audit has been completed.
- **Provider verification:** the catalog uses a shared OpenAI-compatible transport and mocked tests; live verification for each provider remains outstanding.
- **Browser verification:** the console has been type-checked, unit-tested, built, and its deployed registration route has been checked over HTTP. A full real-browser end-to-end suite has not been run.
- **Scaling:** concurrency limits and circuit-breaker state are per process; global multi-instance behavior needs distributed implementations.
- **Streaming:** plain chat deltas are supported; tool calls, multiple choices, resumable streams, and streaming in the console playground are not implemented.
- **Benchmarks:** runs execute in the API process and do not resume after a restart.

More detail: [spec coverage](docs/SPEC_COVERAGE.md), [load-test notes](docs/LOADTEST.md), and [security checklist](docs/SECURITY_CHECKLIST.md).

## Engineering notes

Relay was built around a few deliberate trade-offs:

- A **modular monolith** keeps deployment and operations simpler while preserving clear domain boundaries.
- **Database-enforced tenant isolation** reduces reliance on every application query being perfectly scoped.
- **Bounded retries and explicit streaming semantics** avoid turning transient failures into duplicate or unbounded work.
- **Versioned routing and pricing policies** make operational decisions explainable after a request has completed.

Those decisions are documented in the project's [ADRs](docs/adr/).

---

<div align="center">

### Built with intent by Nikhil Dubey

A hands-on project in backend systems, AI infrastructure, multi-tenant architecture, and full-stack engineering.

[GitHub](https://github.com/Nikonus) · [Repository](https://github.com/Nikonus/relay)

<sub>Designed, implemented, and documented as an independent engineering project. Feature and deployment claims are intentionally limited to what the repository can demonstrate.</sub>

</div>


## Google sign-in configuration

Relay supports Google Identity Services on both the login and registration pages. Configure one **OAuth 2.0 Client ID (Web application)** in Google Cloud Console; a client secret is not used by this ID-token flow.

1. Add the production console URL (for example, `https://relay-console-smoky.vercel.app`) and local development URL (if needed) under **Authorized JavaScript origins** on the Google web client.
2. Set `NEXT_PUBLIC_GOOGLE_CLIENT_ID` to that client ID in the Vercel project for the web app.
3. Set `RELAY_GOOGLE_CLIENT_ID` to the same client ID in the Render API service.
4. Ensure the API's `RELAY_CORS_ORIGINS` includes the exact console origin, then redeploy both services.
5. Apply the database migration with the normal release migration command (`alembic upgrade head`).

The browser sends Google's ID token to the API. The API verifies its signature, issuer, audience, expiry, verified email and one-time nonce before linking the Google subject to a Relay user and creating the existing HTTP-only session cookie. Gmail and verified Google Workspace identities are accepted. No Google client secret belongs in the frontend or repository.
