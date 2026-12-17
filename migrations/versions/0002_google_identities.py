"""Persist external login identities.

Revision ID: 0002
"""

from __future__ import annotations

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """CREATE TABLE user_identities (
             provider text NOT NULL CHECK (provider = 'google'),
             subject text NOT NULL,
             user_id text NOT NULL REFERENCES users(id) ON DELETE CASCADE,
             created_at timestamptz NOT NULL DEFAULT now(),
             PRIMARY KEY (provider, subject),
             UNIQUE (provider, user_id))"""
    )
    op.execute("CREATE INDEX user_identities_user_idx ON user_identities (user_id)")
    op.execute("GRANT SELECT, INSERT ON user_identities TO relay_app")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS user_identities CASCADE")
