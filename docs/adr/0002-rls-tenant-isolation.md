# ADR 0002: Tenant isolation with PostgreSQL row-level security

**Status:** accepted

**Context.** Application-level filters alone fail open when a query forgets a `WHERE` clause.

**Decision.** Tenant tables have forced RLS. Each transaction sets `app.workspace_id` with `set_config(..., is_local => true)`,
so the setting cannot leak across pooled connections. The runtime role is neither owner nor superuser nor BYPASSRLS.
Pre-tenant lookups (API key by prefix, user by email, session by token hash) use narrow policies that expose only the
presented row. Composite foreign keys `(id, workspace_id)` prevent a child row from pointing at another workspace's parent.
Queries still filter by workspace explicitly (defense in depth).

**Consequences.** A missing filter returns nothing instead of leaking. Migrations and operator commands run as a separate
owner role with explicit policies. Tests must run against real PostgreSQL. Row-level security is not available on every
managed database plan; the deployment guide notes this.
