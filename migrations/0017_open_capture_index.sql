-- Copyright 2026 Anvil contributors
-- SPDX-License-Identifier: Apache-2.0

BEGIN;

-- The open-bytes quota check sums capture_bytes over a project's open and
-- sealing runs on every batch and upload. runs_open_capture_bytes covered only
-- 'open', so the check scanned every run; this index covers both states.
CREATE INDEX runs_unsealed_capture_bytes ON runs (project_id) INCLUDE (capture_bytes)
    WHERE capture_status IN ('open', 'sealing');
DROP INDEX runs_open_capture_bytes;

INSERT INTO schema_migrations (version) VALUES ('0017_open_capture_index');

COMMIT;
