BEGIN;

-- FORCE row-level security hides every row from an owner with no anvil.project_id set.
ALTER TABLE idempotency_keys NO FORCE ROW LEVEL SECURITY;
UPDATE idempotency_keys SET response = response - 'secret' WHERE response ? 'secret';
ALTER TABLE idempotency_keys FORCE ROW LEVEL SECURITY;

INSERT INTO schema_migrations (version) VALUES ('0012_scrub_key_secrets');

COMMIT;
