-- Copyright 2026 Anvil contributors
-- SPDX-License-Identifier: Apache-2.0

BEGIN;

-- The retention sweep looks for a project's sealed, unheld runs that finished
-- (or, unfinished, were created) before the retention window. Without an index
-- it scanned and sorted every sealed run on every sweep. The indexes are on
-- plain columns: under row-level security PostgreSQL cannot use an expression
-- such as coalesce(finished_at, created_at) to bound an index scan.
CREATE INDEX runs_retention_finished ON runs (project_id, finished_at)
    WHERE capture_status IN ('sealed_complete', 'sealed_incomplete') AND NOT retention_hold;
CREATE INDEX runs_retention_unfinished ON runs (project_id, created_at)
    WHERE capture_status IN ('sealed_complete', 'sealed_incomplete') AND NOT retention_hold
      AND finished_at IS NULL;

INSERT INTO schema_migrations (version) VALUES ('0018_retention_index');

COMMIT;
