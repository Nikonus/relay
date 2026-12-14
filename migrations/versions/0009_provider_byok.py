"""Encrypted workspace BYOK credentials and expanded provider catalog.

Revision ID: 0009
"""
from __future__ import annotations

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE provider_configs ADD COLUMN encrypted_api_key bytea")
    op.execute(
        "ALTER TABLE provider_configs DROP CONSTRAINT provider_configs_check"
    )
    op.execute(
        """ALTER TABLE provider_configs ADD CONSTRAINT provider_configs_secret_source_check
        CHECK (
          (provider = 'mock' AND secret_ref IS NULL AND encrypted_api_key IS NULL)
          OR
          (provider <> 'mock' AND (
            (secret_ref IS NOT NULL AND encrypted_api_key IS NULL)
            OR (secret_ref IS NULL AND encrypted_api_key IS NOT NULL)
          ))
        )"""
    )
    op.execute(
        """ALTER TABLE provider_configs DROP CONSTRAINT provider_configs_provider_check"""
    )
    op.execute(
        """ALTER TABLE provider_configs ADD CONSTRAINT provider_configs_provider_check
        CHECK (provider IN (
          'groq', 'openrouter', 'mock', 'openai', 'gemini', 'deepseek',
          'xai', 'mistral', 'together', 'fireworks', 'cerebras'
        ))"""
    )
    op.execute(
        "ALTER TABLE pricing_entries DROP CONSTRAINT pricing_entries_provider_check"
    )
    op.execute(
        """ALTER TABLE pricing_entries ADD CONSTRAINT pricing_entries_provider_check
        CHECK (provider IN (
          'groq', 'mock', 'openrouter', 'openai', 'gemini', 'deepseek',
          'xai', 'mistral', 'together', 'fireworks', 'cerebras'
        ))"""
    )
    op.execute("GRANT UPDATE (encrypted_api_key) ON provider_configs TO relay_app")


def downgrade() -> None:
    op.execute("REVOKE UPDATE (encrypted_api_key) ON provider_configs FROM relay_app")
    op.execute("ALTER TABLE pricing_entries DROP CONSTRAINT pricing_entries_provider_check")
    op.execute(
        """ALTER TABLE pricing_entries ADD CONSTRAINT pricing_entries_provider_check
        CHECK (provider IN ('groq', 'mock'))"""
    )
    op.execute("ALTER TABLE provider_configs DROP CONSTRAINT provider_configs_provider_check")
    op.execute(
        """ALTER TABLE provider_configs ADD CONSTRAINT provider_configs_provider_check
        CHECK (provider IN ('groq', 'mock'))"""
    )
    op.execute("ALTER TABLE provider_configs DROP CONSTRAINT provider_configs_secret_source_check")
    op.execute(
        """ALTER TABLE provider_configs ADD CONSTRAINT provider_configs_check
        CHECK ((provider = 'mock') = (secret_ref IS NULL))"""
    )
    op.execute("ALTER TABLE provider_configs DROP COLUMN encrypted_api_key")
