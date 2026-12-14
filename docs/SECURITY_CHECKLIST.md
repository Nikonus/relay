# Security checklist (19 controls)

Status values: **Tested** (automated test exists), **Configured** (implemented, depends on deployment settings),
**N/A** (with reason), **Open** (not done). This is a self-assessment. An AI-assisted or self-written review is
supplementary and is not proof of security.

| # | Control | Status | Implementation and evidence |
| --- | --- | --- | --- |
| 1 | Row-level security | Tested | Forced RLS on tenant tables, non-owner role without BYPASSRLS, composite FKs. `tests/db/test_rls.py`, `tests/db/test_repos.py`, cross-tenant tests in `tests/admin/` |
| 2 | Authentication on every API route | Tested | `/v1` requires a key (auth before validation); every `/admin` route requires a session, checked by enumerating the OpenAPI paths. Public: `/health/*`, `/admin/auth/login`, `/admin/auth/register`, `/metrics` (own bearer token, disabled by default) |
| 3 | Never trust the frontend | Tested | Identity, role, workspace, budgets and prices come from the server; body models forbid extra fields (a `workspace_id` in a body is rejected). Role re-read each request |
| 4 | Rate limiting | Tested | Per-key and per-IP sign-in limits, per-key gateway limits with `Retry-After`, concurrency caps. Redis-backed counters tested with fakeredis; per-process without Redis |
| 5 | Sanitize and validate input | Tested | Pydantic schemas with length and range limits, allow-listed enums, body size cap, safe output encoding by React. Prompt text is data, never executed |
| 6 | Parameterized queries | Tested | All SQL uses bound parameters; allow-listed identifiers only where needed. Injection payload tests in `tests/db/test_rls.py` |
| 7 | Lock down CORS | Tested | Off by default; explicit http(s) origins only, `*` rejected, no credentials. Console uses a same-origin proxy |
| 8 | HTTPS everywhere | Configured | Secure cookie default on, HSTS option, no secrets in URLs. TLS termination depends on the host and is **not verified** until deployed |
| 9 | Prevent IDOR / BOLA | Tested | Every object lookup is workspace-scoped; foreign IDs return 404; read, update, revoke and detail paths covered |
| 10 | Disable debug mode in production | Tested | `debug=False`, docs off by default, generic 500 body, no stack traces |
| 11 | CAPTCHA / abuse protection | Open | Public self-registration is enabled. Sign-in and registration are protected by per-IP and per-account limits; CAPTCHA, email verification and signup abuse monitoring are not implemented. Add layered abuse controls before broad public promotion |
| 12 | Log privileged/admin actions | Tested | Append-only `audit_events` with actor, action, target, outcome, correlation ID. No secrets or prompts in audit rows |
| 13 | Private storage buckets | N/A | Relay stores no files |
| 14 | Protect admin routes and actions | Tested | Server-side role checks, CSRF token, Origin check, audit of denials. Hiding UI controls is cosmetic only |
| 15 | Update vulnerable dependencies | Tested | Pinned `requirements.lock` and `package-lock.json`; `pip-audit` and `npm audit` clean at the time of writing and run in CI |
| 16 | Validate file upload types | N/A | No uploads |
| 17 | Independent security review | **Open** | Not performed. Needed before any public release |
| 18 | Security headers | Tested | API: nosniff, no-referrer, CSP `default-src 'none'; frame-ancestors 'none'`, no-store. Console: CSP, nosniff, no-referrer, X-Frame-Options; HSTS option. Console CSP allows inline scripts because Next.js emits them without nonces |
| 19 | Verify webhook signatures | N/A | Relay receives no webhooks |

## Benchmark lab (added control surface)

Admin-only mutations with CSRF and audit events (`benchmark.dataset.create`, `benchmark.run.start`, `benchmark.run.cancel`, `benchmark.result.rate`, deletions). Tenant tables have forced RLS and column-level update grants (a result's measurements cannot be edited, only its rating); cross-tenant reads, cancels, deletes and ratings return 404. Evidence: benchmark tests in `tests/admin/test_routing_api.py`.

## Release gate status

- Cross-tenant access tests return 404 or 403 and reveal nothing: passing.
- Secrets only in environment or secret storage; none in source control, logs, URLs or API responses: tested for keys, provider secrets and passwords.
- Dependency scans: clean at the time of writing.
- Threat-model review: [docs/THREAT_MODEL.md](THREAT_MODEL.md), written by the implementer.
- Second-person review: **not done**.
