-- Copyright 2026 Anvil contributors
-- SPDX-License-Identifier: Apache-2.0

BEGIN;

-- Audit rows are the evidence that a deletion happened, so unlike events and
-- recordings they have no deletion exception: anvil.deletion does not apply.
CREATE OR REPLACE FUNCTION reject_audit_change()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'immutable row cannot be changed in %', TG_TABLE_NAME
        USING ERRCODE = '55000';
END;
$$;

CREATE TRIGGER audit_events_are_immutable
    BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION reject_audit_change();

-- A held run, and the recording sealed from it, is skipped by the retention
-- sweep. A user-requested deletion still removes it.
ALTER TABLE runs ADD COLUMN retention_hold boolean NOT NULL DEFAULT false;

ALTER TABLE deletion_requests
    ADD COLUMN reason text NOT NULL DEFAULT 'user_request'
        CHECK (reason IN ('user_request', 'retention'));

INSERT INTO schema_migrations (version) VALUES ('0010_background_jobs');

COMMIT;
