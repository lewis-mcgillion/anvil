-- Copyright 2026 Anvil contributors
-- SPDX-License-Identifier: Apache-2.0

BEGIN;

-- An artifact belongs to its run. Content hashes were unique per project,
-- so the same bytes could not be attached to a second run (409), and two
-- concurrent uploads of them raced to a unique violation (500). Uniqueness
-- is now per run, which keeps a repeated identical upload idempotent.
ALTER TABLE artifacts DROP CONSTRAINT artifacts_project_id_sha256_hash_key;
ALTER TABLE artifacts ADD CONSTRAINT artifacts_project_id_run_id_sha256_hash_key
    UNIQUE (project_id, run_id, sha256_hash);

INSERT INTO schema_migrations (version) VALUES ('0015_artifact_run_scope');

COMMIT;
