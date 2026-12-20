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
--
-- Locks: the migration takes ACCESS EXCLUSIVE on runs before anything else,
-- because DROP INDEX needs it. Building the replacement first under only the
-- SHARE lock of CREATE INDEX and then asking for ACCESS EXCLUSIVE would be a
-- lock upgrade: a quota charge that read runs during the build (SELECT ... FOR
-- UPDATE) waits on the SHARE lock for its UPDATE, the DROP INDEX waits on the
-- charge, and PostgreSQL rolls the migration back as a deadlock. Holding the
-- strongest lock from the start, reads and writes of runs wait for the build
-- and the swap, and nothing that waits on the migration holds a lock it needs.
-- The replacement still builds under a temporary name and is then swapped in,
-- so the index keeps its name. A failure anywhere rolls the whole transaction
-- back and leaves the old index.
LOCK TABLE runs IN ACCESS EXCLUSIVE MODE;
CREATE INDEX runs_unsealed_capture_bytes_new ON runs (project_id)
    WHERE capture_status IN ('open', 'sealing');
DROP INDEX runs_unsealed_capture_bytes;
ALTER INDEX runs_unsealed_capture_bytes_new RENAME TO runs_unsealed_capture_bytes;

INSERT INTO schema_migrations (version) VALUES ('0020_hot_capture_bytes');

COMMIT;
