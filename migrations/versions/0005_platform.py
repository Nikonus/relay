"""openrouter provider kind, demo workspaces, key concurrency, CSRF rotation, member management

Revision ID: 0005
"""

from __future__ import annotations

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE provider_configs DROP CONSTRAINT provider_configs_provider_check")
    op.execute(
        "ALTER TABLE provider_configs ADD CONSTRAINT provider_configs_provider_check CHECK (provider IN ('groq', 'openrouter', 'mock'))"
    )
    op.execute("ALTER TABLE pricing_entries DROP CONSTRAINT pricing_entries_provider_check")
    op.execute(
        "ALTER TABLE pricing_entries ADD CONSTRAINT pricing_entries_provider_check CHECK (provider IN ('groq', 'openrouter', 'mock'))"
    )
    op.execute("ALTER TABLE workspaces ADD COLUMN is_demo boolean NOT NULL DEFAULT false")
    op.execute(
        "ALTER TABLE api_keys ADD COLUMN max_concurrency integer CHECK (max_concurrency BETWEEN 1 AND 1000)"
    )
    # CSRF token rotation: a session may replace only its own csrf_hash
    op.execute("GRANT UPDATE (csrf_hash) ON sessions TO relay_app")
    op.execute(
        """CREATE POLICY session_update ON sessions FOR UPDATE TO relay_app
           USING (token_hash = current_setting('app.session_hash', true))
           WITH CHECK (token_hash = current_setting('app.session_hash', true))"""
    )
    # member management inside the current workspace
    op.execute("GRANT UPDATE (role), DELETE ON workspace_members TO relay_app")
    op.execute(
        """CREATE POLICY users_in_workspace ON users FOR SELECT TO relay_app
           USING (EXISTS (SELECT 1 FROM workspace_members m
                          WHERE m.user_id = users.id
                            AND m.workspace_id = current_setting('app.workspace_id', true)))"""
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS users_in_workspace ON users")
    op.execute("DROP POLICY IF EXISTS session_update ON sessions")
    op.execute("ALTER TABLE api_keys DROP COLUMN IF EXISTS max_concurrency")
    op.execute("ALTER TABLE workspaces DROP COLUMN IF EXISTS is_demo")
