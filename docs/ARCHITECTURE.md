# Architecture

Relay is a modular monolith: one API process, PostgreSQL for durable state, optional Redis for rate-limit counters,
and a separate Next.js console. Modules have narrow interfaces so they can be extracted later if scale demands it.

## Context

```mermaid
flowchart TB
  dev[Developer app] -->|HTTPS, API key| relay[Relay API]
  op[Workspace member] -->|HTTPS, session| console[Relay console]
  console --> relay
  relay --> groq[Groq API]
  relay --> orr[OpenRouter API]
  relay --> db[(PostgreSQL)]
  relay --> redis[(Redis, optional)]
```

## Containers and modules

| Module (`src/relay/...`) | Responsibility |
| --- | --- |
| `gateway/app.py` | HTTP edge: request IDs, security headers, body limit, error mapping, `/v1`, health, `/metrics` |
| `gateway/chat.py` | The inference path shared by `/v1` and the playground: route lookup, policy, concurrency, routing, settlement, usage record |
| `auth/` | Gateway API keys: generation, HMAC hashing with a server pepper, verification, revocation |
| `policy/` | Allow-lists, token limits, rate limits (memory or Redis), budgets and ledger, concurrency limiter, pricing catalog |
| `routing/` | Alias resolution, retry and fallback engine, circuit breaker, per-workspace resolver built from database config |
| `providers/` | Adapter interface, mock adapter, OpenAI-compatible base adapter, Groq and OpenRouter |
| `admin/` | Console API: sessions, CSRF, roles, audit, keys, providers, policies, pricing, usage, requests, members, playground |
| `db/` | Async engine with transaction-local RLS context, SQL repositories |
| `usage/`, `observability/` | Usage events (metadata only), Prometheus metrics |

The gateway core depends only on the `ProviderAdapter` interface and normalized request, response and error types.

## Request path

1. Middleware assigns a server-generated request ID and start time; oversized bodies are rejected.
2. API-key authentication (prefix lookup, HMAC compare, status, expiry, scope). Auth runs before body validation.
3. Body validation (unknown fields and streaming are rejected, never silently dropped).
4. Alias lookup in the workspace's routing engine; allow-list, token-limit, rate-limit and budget checks.
5. Concurrency slots for the key and workspace are taken; the routing engine runs the attempts.
6. Per attempt: provider concurrency check, circuit breaker check, adapter call under the remaining deadline, error classification.
7. Settlement against the budget ledger, then one usage record (metadata, attempts, policy version, pricing entry).

Streaming follows the same steps until the first chunk. Then the stream is committed: no fallback, failures become an error
event, and settlement plus the usage record happen exactly once when the stream ends or the client disconnects.

## Error taxonomy and fallback

| Class | Retry | Fallback |
| --- | --- | --- |
| rate_limit, timeout, unavailable | bounded, with jitter and `Retry-After` | yes |
| authentication, permission (provider) | never | only if the policy sets `fallback_on_auth_failure` |
| invalid_request, policy_rejection, unknown | never | never |

Gateway-level rejections (bad key, policy, budget, concurrency) never reach a provider.

## Tenancy

Every tenant table has `workspace_id`, forced row-level security and a policy bound to a transaction-local setting.
The runtime role is not the table owner, is not a superuser and cannot bypass RLS. Composite foreign keys keep child rows
in the same workspace as their parent. See [ADR 0002](adr/0002-rls-tenant-isolation.md).

## Data model

`users`, `workspaces`, `workspace_members`, `sessions`, `api_keys`, `provider_configs`, `routing_policies` (versioned),
`pricing_entries` (versioned, append-only), `usage_records` (append-only, per-attempt detail in JSON), `budget_usage`,
`audit_events` (append-only), `idempotency_keys`.
