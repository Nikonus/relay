"""usage_source: provider-confirmed vs estimated token usage

Revision ID: 0006
"""

from __future__ import annotations

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE usage_records ADD COLUMN usage_source text NOT NULL DEFAULT 'provider' "
        "CHECK (usage_source IN ('provider', 'estimated'))"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE usage_records DROP COLUMN IF EXISTS usage_source")
