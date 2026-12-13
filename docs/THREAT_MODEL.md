# Threat model

This is a design-time analysis written by the implementer. It is not an independent review.

## Assets

Provider credentials (server environment), gateway API keys, console sessions and passwords, tenant configuration and
usage data, the budget ledger, and the availability of the gateway.

## Actors and trust boundaries

| Actor | Trust |
| --- | --- |
| Gateway client (holds an API key) | Authenticated to one workspace; scoped, rate limited, budgeted |
| Console user (viewer, admin, owner) | Authenticated by session; role re-read from the database on every request |
| Another tenant | Untrusted; must see nothing of another workspace |
| Anonymous internet caller | Untrusted; only health endpoints and sign-in are reachable |
| Operator | Trusted; provisions secrets, runs migrations and the CLI with the owner database role |
| Model provider | Third party; sees prompt content; its responses are untrusted data |

Boundaries: browser to console proxy to API; API to PostgreSQL (runtime role vs owner role); API to Redis; API to providers.

## Threats and mitigations

| Threat | Mitigation | Evidence | Residual risk |
| --- | --- | --- | --- |
| Cross-tenant data access (IDOR, SQL mistakes) | RLS forced on tenant tables with a non-owner, non-bypass role; workspace in every query; composite foreign keys; 404 for foreign IDs | `tests/db/test_rls.py`, `tests/admin/*` cross-tenant tests | A new table added without RLS; mitigated by a test that checks RLS on listed tables, not by construction |
| Stolen database dump | API keys stored as keyed HMAC; passwords Argon2; session and CSRF tokens hashed; provider secrets never stored | `tests/db/test_repos.py` plaintext checks | Attacker with both dump and server pepper can test guesses against key hashes (keys carry 192 bits of entropy) |
| Credential stuffing, brute force | Per-IP and per-account sign-in limits, indistinguishable failures, constant-work password check | `tests/admin/test_admin_api.py` | Per-process counters without Redis; distributed attackers can still try many accounts slowly |
| Session theft or CSRF | HttpOnly, SameSite=Strict, Secure cookie; server-side sessions; per-session CSRF token; Origin check; separate credential systems | admin tests for cookie flags, CSRF, origin | XSS in the console would defeat HttpOnly protections for actions; CSP limits but `unsafe-inline` scripts remain (Next.js) |
| Privilege escalation | Role from database each request; owner-only member changes; last-owner protection | role and member tests | None known |
| Secret exfiltration via provider config | Secret references restricted to `RELAY_PROVIDER_SECRET_*` by a database check and API validation | `tests/admin/test_routing_api.py` validation cases | Operator must not put unrelated secrets under that prefix |
| Budget bypass by concurrency | Atomic reserve in PostgreSQL; concurrency tests | ledger tests | Unpriced models are not counted |
| Provider abuse and cost runaway | Rate limits, token limits, budgets, concurrency caps, per-attempt and total deadlines, attempt limits, circuit breaker | policy, routing and concurrency tests | Free-tier quotas are outside Relay's control |
| Denial of service | Body size limit, input bounds, concurrency caps, deadlines | gateway tests | No network-level protection; relies on the host or a CDN |
| Prompt and output leakage | Never stored or logged; redacted metadata only; tests assert absence in logs, usage and audit rows | `tests/admin/test_routing_api.py`, gateway tests | Providers retain content under their own terms |
| Log or error leakage | Safe normalized errors; no provider text, stack traces or headers in responses | gateway tests | Operator logs at INFO contain request ID, key ID and alias only |
| Supply chain | Pinned lockfiles, `pip-audit`, `npm audit` in CI | CI configuration | Zero-day or unpatched transitive issues |
| Repudiation | Append-only audit events with actor, target, outcome and correlation ID | audit tests | Audit rows are deletable by the operator role |
| Benchmark cost abuse | Admin-only, 200-request cap, one active run per workspace (unique index), exact-count confirmation, cost ceiling, cancel, internal key with its own rate and concurrency limits | `tests/admin/test_routing_api.py` benchmark tests | Requests in flight can overshoot the ceiling; unpriced models count as zero |
| Prompt retention via benchmarks | Datasets and captured outputs are explicit opt-ins, labelled in the console, deletable, covered by the privacy notice | benchmark tests assert no output is stored unless captured | Stored text stays until an admin deletes it |
| Prompt injection | Prompt text is treated as data; Relay executes nothing from it and has no tools | by design | Downstream applications must handle model output safely |

## Out of scope

Provider-side security, host and network hardening, TLS termination, backups, and compliance certification.
