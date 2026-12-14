# Deployment guide

**Status: not deployed.** Nothing in this repository has been deployed, so there is no live URL and no deployed smoke-test
evidence. This guide describes how to do it. Verify every vendor limit, price and term on the vendor's own site first, and
stop before enabling any paid plan.

## Components

| Component | Needs |
| --- | --- |
| API (`Dockerfile`) | Python 3.12 runtime, outbound HTTPS to providers, `RELAY_*` environment |
| Console (`web/Dockerfile`, or a Node host) | Node 22, `RELAY_API_URL` pointing at the API |
| PostgreSQL 16 | A schema-owner role and a separate runtime role; row-level security must be supported on your plan |
| Redis (optional) | Needed only for distributed rate-limit counters when running several API instances |

## Steps

1. Provision PostgreSQL. Take a backup if it already holds data.
2. Run `alembic upgrade head` with `RELAY_DATABASE_OWNER_URL` (a role that can create roles), then
   `ALTER ROLE relay_app LOGIN PASSWORD '...'`.
3. Set API environment: `RELAY_KEY_PEPPER`, `RELAY_DATABASE_URL` (runtime role), `RELAY_COOKIE_SECURE=true`, and
   `RELAY_ENCRYPTION_KEY` (URL-safe base64 encoding of 32 cryptographically random bytes) before allowing BYOK
   provider setup. Optionally set `RELAY_REDIS_URL` and `RELAY_METRICS_TOKEN`. Keep the encryption key outside the
   database and source repository; back it up securely. Losing or rotating it without re-encrypting stored credentials
   makes existing provider keys undecryptable.
4. Start the API: `uvicorn --factory relay.main:build_app --host 0.0.0.0 --port 8000`.
5. Build and run the console with `RELAY_API_URL` set. On hosts that bake rewrites at build time (for example Vercel), set it
   as a build-time variable. Keep the API reachable only through the console origin if possible.
6. Confirm HTTPS works end to end, then set `RELAY_HSTS=true` on the API and the console.
7. Create the first workspace, user and key with the CLI.
8. Smoke test (replace the host):

```bash
curl -fsS https://API_HOST/health/live
curl -fsS https://API_HOST/health/ready
curl -fsS https://API_HOST/v1/models -H "Authorization: Bearer $KEY"
curl -fsS https://API_HOST/v1/chat/completions -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model":"mock-small","messages":[{"role":"user","content":"ping"}]}'
```

Record the live URL and the command output as evidence. Do not claim a deployment succeeded without them.

## Free-tier cautions

- Free web services may sleep or restart; expect cold starts and do not promise availability.
- Some free databases do not allow creating roles or enforce RLS the same way. Confirm before relying on tenant isolation.
- Provider free tiers may process prompts under their own terms and may require a card. Do not send confidential data.
- Hobby plans of hosting products can restrict commercial use. Read the current terms.

## Operations

- Purge expired sessions regularly: `python -m relay.cli purge-sessions`.
- Scrape `/metrics` with the bearer token if Prometheus is available; metrics are per process.
- Concurrency limits and circuit state are per instance. Scale out only with that in mind.
- There is no automatic retention of usage or audit data. Plan deletion according to your privacy needs.
