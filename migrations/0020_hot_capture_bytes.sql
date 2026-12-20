-- Copyright 2026 Anvil contributors
-- SPDX-License-Identifier: Apache-2.0

BEGIN;

-- Every batch and upload charges its bytes with UPDATE runs SET capture_bytes.
-- While the open-bytes index covered capture_bytes, no such update could be a
-- HOT update: each added an entry to every runs index. The open-bytes index
-- also gets no bottom-up deletion for them (a covered column changed), so it
-- bloated until the planner priced it above a full scan of
-- runs_id_project_id_key and the quota check read every run's key (#529).
-- Without the covered column the charges are HOT updates and add no index
-- entries. The check loses only its index-only scan, which saved little: the
-- open runs it reads are the rows being updated, so their pages are seldom
-- all-visible. The index keeps its name and predicate.
DROP INDEX runs_unsealed_capture_bytes;
CREATE INDEX runs_unsealed_capture_bytes ON runs (project_id)
    WHERE capture_status IN ('open', 'sealing');

INSERT INTO schema_migrations (version) VALUES ('0020_hot_capture_bytes');

COMMIT;
