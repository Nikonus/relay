"""Grant safe provider config deletion.

Revision ID: 0010
"""

from __future__ import annotations

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("GRANT DELETE ON provider_configs TO relay_app")


def downgrade() -> None:
    op.execute("REVOKE DELETE ON provider_configs FROM relay_app")
