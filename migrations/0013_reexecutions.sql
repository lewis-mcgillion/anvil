-- Copyright 2026 Anvil contributors
-- SPDX-License-Identifier: Apache-2.0

BEGIN;

CREATE TABLE reexecution_requests (
    id uuid PRIMARY KEY CHECK (is_uuidv7(id)),
    project_id uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    job_id uuid NOT NULL UNIQUE,
    -- Deleting a recording for privacy also removes the requests that name it.
    recording_id uuid NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    agent_version_id uuid NOT NULL,
    request jsonb NOT NULL CHECK (jsonb_typeof(request) = 'object'),
    request_digest char(64) NOT NULL CHECK (request_digest ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (job_id, project_id) REFERENCES jobs (id, project_id),
    FOREIGN KEY (agent_version_id, project_id) REFERENCES agent_versions (id, project_id)
);

ALTER TABLE reexecution_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE reexecution_requests FORCE ROW LEVEL SECURITY;
CREATE POLICY reexecution_requests_project_isolation ON reexecution_requests
    USING (project_id = nullif(current_setting('anvil.project_id', true), '')::uuid)
    WITH CHECK (project_id = nullif(current_setting('anvil.project_id', true), '')::uuid);

INSERT INTO schema_migrations (version) VALUES ('0013_reexecutions');

COMMIT;
