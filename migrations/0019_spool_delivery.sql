-- Copyright 2026 Anvil contributors
-- SPDX-License-Identifier: Apache-2.0

BEGIN;

-- Whether the uploader reported the event's batch as a spool drain (#514).
-- It is recovery evidence shown next to a run's capture gaps, never proof:
-- drains renumber, and any capture:write client can set it. Sealing, replay
-- eligibility and gap records never read it. Events stored before this
-- migration, and events from SDKs that do not report delivery, read false.
-- A constant default adds the column without rewriting the table.
ALTER TABLE events ADD COLUMN delivered_from_spool boolean NOT NULL DEFAULT false;

INSERT INTO schema_migrations (version) VALUES ('0019_spool_delivery');

COMMIT;
