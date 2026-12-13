"""database-driven routing: provider configs, versioned routing policies

Revision ID: 0003
"""

from __future__ import annotations

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """CREATE TABLE provider_configs (
             id text PRIMARY KEY,
             workspace_id text NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
             name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 64),
             provider text NOT NULL CHECK (provider IN ('groq', 'mock')),
             -- the NAME of a server-side environment variable, never the secret itself
             secret_ref text CHECK (secret_ref ~ '^RELAY_PROVIDER_SECRET_[A-Z0-9_]{1,48}$'),
             status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
             allowed_models text[] NOT NULL CHECK (cardinality(allowed_models) > 0),
             created_at timestamptz NOT NULL DEFAULT now(),
             UNIQUE (workspace_id, name),
             UNIQUE (id, workspace_id),
             CHECK ((provider = 'mock') = (secret_ref IS NULL)))"""
    )
    op.execute(
        """CREATE TABLE routing_policies (
             id text PRIMARY KEY,
             workspace_id text NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
             alias text NOT NULL CHECK (alias ~ '^[A-Za-z0-9._:-]{1,64}$'),
             version integer NOT NULL CHECK (version >= 1),
             is_active boolean NOT NULL,
             routes jsonb NOT NULL CHECK (jsonb_typeof(routes) = 'array' AND jsonb_array_length(routes) BETWEEN 1 AND 8),
             max_attempts integer NOT NULL CHECK (max_attempts BETWEEN 1 AND 10),
             max_retries_per_target integer NOT NULL CHECK (max_retries_per_target BETWEEN 0 AND 5),
             total_deadline_s double precision NOT NULL CHECK (total_deadline_s > 0 AND total_deadline_s <= 120),
             per_attempt_timeout_s double precision NOT NULL CHECK (per_attempt_timeout_s > 0 AND per_attempt_timeout_s <= 60),
             fallback_on_auth_failure boolean NOT NULL DEFAULT false,
             created_by text,
             created_at timestamptz NOT NULL DEFAULT now(),
             UNIQUE (workspace_id, alias, version))"""
    )
    op.execute(
        "CREATE UNIQUE INDEX routing_policies_one_active ON routing_policies (workspace_id, alias) WHERE is_active"
    )
    op.execute("ALTER TABLE usage_records ADD COLUMN routing_policy_version integer")

    for table in ("provider_configs", "routing_policies"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"""DO $$ BEGIN EXECUTE format(
                'CREATE POLICY owner_access ON {table} FOR ALL TO %I USING (true) WITH CHECK (true)',
                current_user); END $$"""
        )
        op.execute(
            f"""CREATE POLICY tenant_isolation ON {table} FOR ALL TO relay_app
                USING (workspace_id = current_setting('app.workspace_id', true))
                WITH CHECK (workspace_id = current_setting('app.workspace_id', true))"""
        )
    op.execute("GRANT SELECT, INSERT ON provider_configs, routing_policies TO relay_app")
    op.execute("GRANT UPDATE (status) ON provider_configs TO relay_app")
    op.execute("GRANT UPDATE (is_active) ON routing_policies TO relay_app")


def downgrade() -> None:
    op.execute("ALTER TABLE usage_records DROP COLUMN IF EXISTS routing_policy_version")
    op.execute("DROP TABLE IF EXISTS routing_policies CASCADE")
    op.execute("DROP TABLE IF EXISTS provider_configs CASCADE")
