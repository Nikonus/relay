"""Allow BYOK rotation to replace legacy secret references.

Revision ID: 0011
"""

from __future__ import annotations

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("GRANT UPDATE (secret_ref) ON provider_configs TO relay_app")


def downgrade() -> None:
    op.execute("REVOKE UPDATE (secret_ref) ON provider_configs FROM relay_app")
