"""benchmark lab: datasets, runs and results

Revision ID: 0007
"""

from __future__ import annotations

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

TABLES = ("benchmark_datasets", "benchmark_runs", "benchmark_results")


def upgrade() -> None:
    op.execute(
        """CREATE TABLE benchmark_datasets (
             id text PRIMARY KEY,
             workspace_id text NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
             name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 100),
             version integer NOT NULL CHECK (version >= 1),
             -- user-authored prompts, stored on purpose (explicit opt-in by creating a dataset)
             prompts jsonb NOT NULL CHECK (jsonb_typeof(prompts) = 'array' AND jsonb_array_length(prompts) BETWEEN 1 AND 50),
             created_by text,
             created_at timestamptz NOT NULL DEFAULT now(),
             UNIQUE (workspace_id, name, version),
             UNIQUE (id, workspace_id))"""
    )
    op.execute(
        """CREATE TABLE benchmark_runs (
             id text PRIMARY KEY,
             workspace_id text NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
             dataset_id text NOT NULL,
             dataset_name text NOT NULL,
             dataset_version integer NOT NULL,
             aliases text[] NOT NULL CHECK (cardinality(aliases) BETWEEN 2 AND 6),
             repetitions integer NOT NULL CHECK (repetitions BETWEEN 1 AND 5),
             max_tokens integer NOT NULL CHECK (max_tokens BETWEEN 1 AND 512),
             temperature double precision CHECK (temperature BETWEEN 0 AND 2),
             capture_outputs boolean NOT NULL DEFAULT false,
             cost_ceiling_micros bigint NOT NULL CHECK (cost_ceiling_micros >= 0),
             planned_requests integer NOT NULL CHECK (planned_requests BETWEEN 1 AND 200),
             completed_requests integer NOT NULL DEFAULT 0,
             spent_micros bigint NOT NULL DEFAULT 0,
             status text NOT NULL DEFAULT 'running'
               CHECK (status IN ('running', 'completed', 'cancelled', 'stopped_cost', 'interrupted', 'failed')),
             environment jsonb NOT NULL,
             created_by text,
             created_at timestamptz NOT NULL DEFAULT now(),
             finished_at timestamptz,
             UNIQUE (id, workspace_id),
             FOREIGN KEY (dataset_id, workspace_id) REFERENCES benchmark_datasets (id, workspace_id) ON DELETE RESTRICT)"""
    )
    # one active run per workspace keeps spend predictable
    op.execute(
        "CREATE UNIQUE INDEX benchmark_one_running ON benchmark_runs (workspace_id) WHERE status = 'running'"
    )
    op.execute(
        """CREATE TABLE benchmark_results (
             id text PRIMARY KEY,
             run_id text NOT NULL,
             workspace_id text NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
             alias text NOT NULL,
             prompt_id text NOT NULL,
             repetition integer NOT NULL,
             status text NOT NULL CHECK (status IN ('success', 'error')),
             request_id text,
             provider text,
             model text,
             latency_ms double precision NOT NULL DEFAULT 0,
             input_tokens integer NOT NULL DEFAULT 0,
             output_tokens integer NOT NULL DEFAULT 0,
             cost_micros bigint NOT NULL DEFAULT 0,
             cost_source text NOT NULL DEFAULT 'estimate' CHECK (cost_source IN ('estimate', 'unpriced')),
             fallback_used boolean NOT NULL DEFAULT false,
             error_code text,
             output text,
             rating smallint CHECK (rating BETWEEN 1 AND 5),
             rated_by text,
             rated_at timestamptz,
             created_at timestamptz NOT NULL DEFAULT now(),
             FOREIGN KEY (run_id, workspace_id) REFERENCES benchmark_runs (id, workspace_id) ON DELETE CASCADE)"""
    )
    op.execute(
        "CREATE INDEX benchmark_results_run_idx ON benchmark_results (run_id, prompt_id, alias)"
    )
    for table in TABLES:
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
    op.execute("GRANT SELECT, INSERT, DELETE ON benchmark_datasets TO relay_app")
    op.execute("GRANT SELECT, INSERT, DELETE ON benchmark_runs TO relay_app")
    op.execute(
        "GRANT UPDATE (status, completed_requests, spent_micros, finished_at) ON benchmark_runs TO relay_app"
    )
    op.execute("GRANT SELECT, INSERT ON benchmark_results TO relay_app")
    op.execute("GRANT UPDATE (rating, rated_by, rated_at) ON benchmark_results TO relay_app")


def downgrade() -> None:
    for table in ("benchmark_results", "benchmark_runs", "benchmark_datasets"):
        op.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
