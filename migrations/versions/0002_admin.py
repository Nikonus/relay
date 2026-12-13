"""admin: sessions, idempotency keys, user/session RLS, auth audit events

Revision ID: 0002
"""

from __future__ import annotations

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def _owner_policy(table: str) -> None:
    op.execute(
        f"""DO $$ BEGIN EXECUTE format(
            'CREATE POLICY owner_access ON {table} FOR ALL TO %I USING (true) WITH CHECK (true)',
            current_user); END $$"""
    )


def upgrade() -> None:
    op.execute(
        """CREATE TABLE sessions (
             token_hash text PRIMARY KEY CHECK (token_hash ~ '^[0-9a-f]{64}$'),
             user_id text NOT NULL REFERENCES users(id) ON DELETE CASCADE,
             workspace_id text NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
             csrf_hash text NOT NULL CHECK (csrf_hash ~ '^[0-9a-f]{64}$'),
             created_at timestamptz NOT NULL DEFAULT now(),
             expires_at timestamptz NOT NULL)"""
    )
    op.execute(
        """CREATE TABLE idempotency_keys (
             workspace_id text NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
             idem_key text NOT NULL CHECK (length(idem_key) BETWEEN 8 AND 128),
             api_key_id text NOT NULL,
             created_at timestamptz NOT NULL DEFAULT now(),
             PRIMARY KEY (workspace_id, idem_key),
             FOREIGN KEY (api_key_id, workspace_id) REFERENCES api_keys (id, workspace_id)
               ON DELETE CASCADE)"""
    )
    op.execute(
        "ALTER TABLE api_keys ADD COLUMN name text CHECK (char_length(name) BETWEEN 1 AND 100)"
    )
    # Pre-workspace authentication events (failed logins) have no tenant.
    op.execute("ALTER TABLE audit_events ALTER COLUMN workspace_id DROP NOT NULL")

    for table in ("users", "sessions", "idempotency_keys"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        _owner_policy(table)

    op.execute(
        """CREATE POLICY tenant_isolation ON idempotency_keys FOR ALL TO relay_app
           USING (workspace_id = current_setting('app.workspace_id', true))
           WITH CHECK (workspace_id = current_setting('app.workspace_id', true))"""
    )
    # users: readable only by the presented login email or by the authenticated user id.
    op.execute(
        """CREATE POLICY user_login ON users FOR SELECT TO relay_app
           USING (email = current_setting('app.login_email', true))"""
    )
    op.execute(
        """CREATE POLICY user_self ON users FOR SELECT TO relay_app
           USING (id = current_setting('app.user_id', true))"""
    )
    # sessions: found only by the presented token hash; created only for the acting user.
    op.execute(
        """CREATE POLICY session_lookup ON sessions FOR SELECT TO relay_app
           USING (token_hash = current_setting('app.session_hash', true))"""
    )
    op.execute(
        """CREATE POLICY session_insert ON sessions FOR INSERT TO relay_app
           WITH CHECK (user_id = current_setting('app.user_id', true)
                       AND workspace_id = current_setting('app.workspace_id', true))"""
    )
    op.execute(
        """CREATE POLICY session_delete ON sessions FOR DELETE TO relay_app
           USING (token_hash = current_setting('app.session_hash', true))"""
    )
    # a user can list their own memberships (to pick a workspace at login)
    op.execute(
        """CREATE POLICY member_self ON workspace_members FOR SELECT TO relay_app
           USING (user_id = current_setting('app.user_id', true))"""
    )
    op.execute(
        """CREATE POLICY auth_events ON audit_events FOR INSERT TO relay_app
           WITH CHECK (workspace_id IS NULL AND action LIKE 'auth.%')"""
    )
    op.execute("GRANT SELECT ON users TO relay_app")
    op.execute("GRANT SELECT, INSERT, DELETE ON sessions TO relay_app")
    op.execute("GRANT SELECT, INSERT ON idempotency_keys TO relay_app")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS idempotency_keys CASCADE")
    op.execute("DROP TABLE IF EXISTS sessions CASCADE")
    op.execute("DROP POLICY IF EXISTS user_login ON users")
    op.execute("DROP POLICY IF EXISTS user_self ON users")
    op.execute("DROP POLICY IF EXISTS member_self ON workspace_members")
    op.execute("DROP POLICY IF EXISTS auth_events ON audit_events")
