-- Manual fallback for Supabase SQL Editor.
-- Run exactly once, only when public.alembic_version currently contains '0008'.
-- Prefer `alembic upgrade head` with the schema-owner connection when available.

BEGIN;

ALTER TABLE provider_configs ADD COLUMN encrypted_api_key bytea;
ALTER TABLE provider_configs DROP CONSTRAINT provider_configs_check;
ALTER TABLE provider_configs ADD CONSTRAINT provider_configs_secret_source_check
CHECK (
  (provider = 'mock' AND secret_ref IS NULL AND encrypted_api_key IS NULL)
  OR
  (provider <> 'mock' AND (
    (secret_ref IS NOT NULL AND encrypted_api_key IS NULL)
    OR (secret_ref IS NULL AND encrypted_api_key IS NOT NULL)
  ))
);

ALTER TABLE provider_configs DROP CONSTRAINT provider_configs_provider_check;
ALTER TABLE provider_configs ADD CONSTRAINT provider_configs_provider_check
CHECK (provider IN (
  'groq', 'openrouter', 'mock', 'openai', 'gemini', 'deepseek',
  'xai', 'mistral', 'together', 'fireworks', 'cerebras'
));

ALTER TABLE pricing_entries DROP CONSTRAINT pricing_entries_provider_check;
ALTER TABLE pricing_entries ADD CONSTRAINT pricing_entries_provider_check
CHECK (provider IN (
  'groq', 'mock', 'openrouter', 'openai', 'gemini', 'deepseek',
  'xai', 'mistral', 'together', 'fireworks', 'cerebras'
));

GRANT UPDATE (encrypted_api_key) ON provider_configs TO relay_app;

DO $$
DECLARE
  changed integer;
BEGIN
  UPDATE alembic_version SET version_num = '0009' WHERE version_num = '0008';
  GET DIAGNOSTICS changed = ROW_COUNT;
  IF changed <> 1 THEN
    RAISE EXCEPTION 'Expected exactly one Alembic version row at 0008; changed % rows. Transaction rolled back.', changed;
  END IF;
END $$;

COMMIT;
