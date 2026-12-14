"""Public self-service workspace registration.

Revision ID: 0008
"""

from __future__ import annotations

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION relay_register_workspace(
            p_user_id text,
            p_email text,
            p_password_hash text,
            p_workspace_id text,
            p_workspace_name text
        ) RETURNS void
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        BEGIN
            INSERT INTO users (id, email, password_hash)
            VALUES (p_user_id, lower(trim(p_email)), p_password_hash);

            INSERT INTO workspaces (id, name)
            VALUES (p_workspace_id, p_workspace_name);

            INSERT INTO workspace_members (workspace_id, user_id, role)
            VALUES (p_workspace_id, p_user_id, 'owner');
        END;
        $$
    """)
    op.execute(
        "REVOKE ALL ON FUNCTION relay_register_workspace(text, text, text, text, text) FROM PUBLIC"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION relay_register_workspace(text, text, text, text, text) TO relay_app"
    )


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS relay_register_workspace(text, text, text, text, text)")
