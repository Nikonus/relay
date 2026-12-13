# ADR 0007: Cookie sessions behind a same-origin console proxy

**Status:** accepted

**Context.** The console needs authentication that JavaScript cannot steal, and gateway API keys must stay a separate
credential system.

**Decision.** Server-side sessions with an HttpOnly, SameSite=Strict, Secure cookie scoped to `/admin`. A per-session CSRF
token (hashed server-side, rotatable) is required on every mutation, together with an Origin check. The Next.js app
proxies `/admin/*` to the API so the cookie stays first-party. Roles are re-read from the database on every request.

**Consequences.** Sign-out and role changes take effect immediately. The console and API must be reachable under one
origin from the browser's point of view; the proxy target is fixed at build or start time. Expired sessions are purged by an
operator command.
