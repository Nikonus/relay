# Coverage of the Relay v2.0 specification

Status words: **Done** (implemented and tested), **Partial**, **Deferred** (intentionally not built), **Needs you** (cannot be done from
the development environment).

| Spec area | Status | Notes |
| --- | --- | --- |
| Gateway: `/v1/chat/completions`, `/v1/models`, health | Done | Includes streaming |
| Provider abstraction, two real adapters plus mock | Done | Groq and OpenRouter tested against mocked transports only |
| Routing, retry, fallback, circuit breaker, deadlines | Done | ADR 0004 |
| Concurrency limits (key, workspace, provider) | Done | Per process |
| Policy: allow-lists, token limits, rate limits, budgets | Done | Redis counters optional |
| Pricing catalog with source and version | Done | Budgets count priced models only |
| Observability: usage, attempts, overview, `/metrics` | Done | Attempts stored as JSON per request, not a separate table |
| Routing-policy version stored per request | Done | |
| Dashboard: overview, keys, providers, routing, pricing, usage, requests, playground, audit/settings | Done | Not checked in a real browser |
| Benchmarks | Done | ADR 0008; human-rated quality only |
| Admin API: keys, providers, policies, usage, requests, playground, benchmarks | Done | |
| Roles, member management, audit events | Done | Invitations are CLI-only |
| Idempotency for admin mutations | Done | Key creation |
| Tenant isolation in the database | Done | Forced RLS, composite foreign keys |
| Security baseline (19 controls) | Partial | See SECURITY_CHECKLIST.md; independent review is open |
| Frontend design rules and states | Done | Skeletons, empty, error, permission-denied |
| Terms and Privacy pages | Done | Truthful, not legally reviewed |
| CI, Docker Compose, `.env.example`, README, OpenAPI, ADRs, threat model | Done | Docker files not run here |
| Load test with environment disclosed | Done | One small machine; streaming not load tested |
| Demo workspace with labelled synthetic data | Done | `seed-demo` |
| Prompt versioning | Deferred | Spec priority P2 |
| Latency-aware routing | Deferred | Spec priority P2; needs trustworthy metrics first |
| Semantic caching | Deferred | Spec says last, with tenant-isolation and invalidation design |
| Provider config via `POST /admin/providers` with secret references | Done | Only `RELAY_PROVIDER_SECRET_*` names accepted |
| Live deployment, URL and smoke evidence | Needs you | `scripts/smoke.py` and `docs/DEPLOYMENT.md` |
| Independent security review | Needs you | |
| Live provider smoke test | Needs you | |
