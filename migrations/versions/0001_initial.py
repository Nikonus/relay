"""initial schema with row-level security

Revision ID: 0001
"""

from __future__ import annotations

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

TENANT_TABLES = {
    "workspaces": "id",
    "workspace_members": "workspace_id",
    "api_keys": "workspace_id",
    "usage_records": "workspace_id",
    "budget_usage": "workspace_id",
    "audit_events": "workspace_id",
}

STATEMENTS = [
    """DO $$ BEGIN
         IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'relay_app') THEN
           CREATE ROLE relay_app NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
         END IF;
       END $$""",
    "GRANT USAGE ON SCHEMA public TO relay_app",
    """CREATE TABLE users (
         id text PRIMARY KEY,
         email text NOT NULL UNIQUE CHECK (email = lower(email)),
         password_hash text NOT NULL,
         status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
         created_at timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE workspaces (
         id text PRIMARY KEY CHECK (id <> ''),
         name text NOT NULL,
         created_at timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE workspace_members (
         workspace_id text NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
         user_id text NOT NULL REFERENCES users(id) ON DELETE CASCADE,
         role text NOT NULL CHECK (role IN ('owner', 'admin', 'viewer')),
         created_at timestamptz NOT NULL DEFAULT now(),
         PRIMARY KEY (workspace_id, user_id))""",
    """CREATE TABLE api_keys (
         id text PRIMARY KEY,
         workspace_id text NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
         prefix text NOT NULL UNIQUE CHECK (prefix ~ '^[0-9a-f]{8}$'),
         key_hash text NOT NULL CHECK (key_hash ~ '^[0-9a-f]{64}$'),
         scopes text[] NOT NULL CHECK (cardinality(scopes) > 0),
         status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),
         created_at timestamptz NOT NULL,
         expires_at timestamptz,
         last_used_at timestamptz,
         allowed_aliases text[],
         rate_limit_requests integer CHECK (rate_limit_requests > 0),
         rate_limit_window_s integer CHECK (rate_limit_window_s > 0),
         max_input_tokens integer CHECK (max_input_tokens > 0),
         max_output_tokens integer CHECK (max_output_tokens > 0),
         budget_ceiling_micros bigint CHECK (budget_ceiling_micros >= 0),
         budget_period text CHECK (budget_period IN ('daily', 'monthly')),
         budget_mode text CHECK (budget_mode IN ('hard', 'soft')),
         UNIQUE (id, workspace_id),
         CHECK ((rate_limit_requests IS NULL) = (rate_limit_window_s IS NULL)),
         CHECK ((budget_ceiling_micros IS NULL) = (budget_period IS NULL)
            AND (budget_period IS NULL) = (budget_mode IS NULL)))""",
    "CREATE INDEX api_keys_workspace_idx ON api_keys (workspace_id)",
    """CREATE TABLE usage_records (
         request_id text PRIMARY KEY,
         workspace_id text NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
         key_id text NOT NULL,
         alias text NOT NULL,
         status text NOT NULL CHECK (status IN ('success', 'error', 'rejected')),
         created_at timestamptz NOT NULL,
         latency_ms double precision NOT NULL,
         provider text,
         model text,
         error_code text,
         input_tokens integer NOT NULL DEFAULT 0,
         output_tokens integer NOT NULL DEFAULT 0,
         cost_micros bigint NOT NULL DEFAULT 0,
         cost_source text NOT NULL DEFAULT 'estimate',
         fallback_used boolean NOT NULL DEFAULT false,
         attempts jsonb NOT NULL DEFAULT '[]'::jsonb,
         FOREIGN KEY (key_id, workspace_id) REFERENCES api_keys (id, workspace_id) ON DELETE CASCADE)""",
    "CREATE INDEX usage_records_ws_time_idx ON usage_records (workspace_id, created_at DESC)",
    """CREATE TABLE budget_usage (
         workspace_id text NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
         key_id text NOT NULL,
         period_id text NOT NULL,
         used_micros bigint NOT NULL DEFAULT 0 CHECK (used_micros >= 0),
         PRIMARY KEY (workspace_id, key_id, period_id),
         FOREIGN KEY (key_id, workspace_id) REFERENCES api_keys (id, workspace_id) ON DELETE CASCADE)""",
    """CREATE TABLE audit_events (
         id text PRIMARY KEY,
         workspace_id text NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
         actor_id text,
         action text NOT NULL,
         target text,
         outcome text NOT NULL,
         correlation_id text,
         created_at timestamptz NOT NULL DEFAULT now())""",
]

GRANTS = [
    "GRANT SELECT ON workspaces, workspace_members TO relay_app",
    "GRANT SELECT, INSERT ON api_keys TO relay_app",
    "GRANT UPDATE (status, last_used_at) ON api_keys TO relay_app",
    "GRANT SELECT, INSERT ON usage_records, audit_events TO relay_app",
    "GRANT SELECT, INSERT, UPDATE ON budget_usage TO relay_app",
]


def upgrade() -> None:
    for stmt in STATEMENTS:
        op.execute(stmt)
    for table, column in TENANT_TABLES.items():
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"""CREATE POLICY tenant_isolation ON {table} FOR ALL TO relay_app
                USING ({column} = current_setting('app.workspace_id', true))
                WITH CHECK ({column} = current_setting('app.workspace_id', true))"""
        )
        # FORCE makes the owner subject to RLS too; give the trusted schema-owner role
        # (the role running this migration) an explicit policy for admin/bootstrap work.
        op.execute(
            f"""DO $$ BEGIN EXECUTE format(
                'CREATE POLICY owner_access ON {table} FOR ALL TO %I USING (true) WITH CHECK (true)',
                current_user); END $$"""
        )
    # Authentication must find a key by its prefix before the workspace is known.
    # This policy exposes exactly the one row whose prefix the caller presented.
    op.execute(
        """CREATE POLICY key_lookup ON api_keys FOR SELECT TO relay_app
           USING (prefix = current_setting('app.key_prefix', true))"""
    )
    for stmt in GRANTS:
        op.execute(stmt)


def downgrade() -> None:
    for table in (
        "audit_events",
        "budget_usage",
        "usage_records",
        "api_keys",
        "workspace_members",
        "workspaces",
        "users",
    ):
        op.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
