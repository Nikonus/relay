"""versioned pricing catalog and cost provenance on usage records

Revision ID: 0004
"""

from __future__ import annotations

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """CREATE TABLE pricing_entries (
             id text PRIMARY KEY,
             workspace_id text NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
             provider text NOT NULL CHECK (provider IN ('groq', 'mock')),
             model text NOT NULL CHECK (model ~ '^[A-Za-z0-9._:/-]{1,128}$'),
             version integer NOT NULL CHECK (version >= 1),
             input_micros_per_mtok bigint NOT NULL CHECK (input_micros_per_mtok BETWEEN 0 AND 10000000000),
             output_micros_per_mtok bigint NOT NULL CHECK (output_micros_per_mtok BETWEEN 0 AND 10000000000),
             currency text NOT NULL DEFAULT 'USD' CHECK (currency = 'USD'),
             source_url text CHECK (source_url ~ '^https://' AND char_length(source_url) <= 500),
             effective_from date NOT NULL,
             created_by text,
             created_at timestamptz NOT NULL DEFAULT now(),
             UNIQUE (workspace_id, provider, model, version),
             CHECK (provider = 'mock' OR source_url IS NOT NULL))"""
    )
    op.execute(
        "CREATE INDEX pricing_lookup_idx ON pricing_entries (workspace_id, provider, model, effective_from DESC, version DESC)"
    )
    op.execute(
        "ALTER TABLE usage_records ADD COLUMN pricing_entry_id text REFERENCES pricing_entries(id) ON DELETE SET NULL"
    )
    op.execute(
        "ALTER TABLE usage_records ADD CONSTRAINT usage_cost_source_check CHECK (cost_source IN ('estimate', 'unpriced'))"
    )
    op.execute("ALTER TABLE pricing_entries ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE pricing_entries FORCE ROW LEVEL SECURITY")
    op.execute(
        """DO $$ BEGIN EXECUTE format(
            'CREATE POLICY owner_access ON pricing_entries FOR ALL TO %I USING (true) WITH CHECK (true)',
            current_user); END $$"""
    )
    op.execute(
        """CREATE POLICY tenant_isolation ON pricing_entries FOR ALL TO relay_app
           USING (workspace_id = current_setting('app.workspace_id', true))
           WITH CHECK (workspace_id = current_setting('app.workspace_id', true))"""
    )
    # append-only: prices are never edited or deleted by the application role
    op.execute("GRANT SELECT, INSERT ON pricing_entries TO relay_app")


def downgrade() -> None:
    op.execute("ALTER TABLE usage_records DROP CONSTRAINT IF EXISTS usage_cost_source_check")
    op.execute("ALTER TABLE usage_records DROP COLUMN IF EXISTS pricing_entry_id")
    op.execute("DROP TABLE IF EXISTS pricing_entries CASCADE")
