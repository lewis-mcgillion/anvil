-- Copyright 2026 Anvil contributors
-- SPDX-License-Identifier: Apache-2.0

BEGIN;

CREATE TABLE suites (
    id uuid PRIMARY KEY CHECK (is_uuidv7(id)),
    project_id uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 128),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (id, project_id)
);

-- A version is the strictly parsed suite, normalized. Its hash covers the
-- whole definition, so the same document compiled twice is one version.
CREATE TABLE suite_versions (
    id uuid PRIMARY KEY CHECK (is_uuidv7(id)),
    project_id uuid NOT NULL,
    suite_id uuid NOT NULL,
    version integer NOT NULL CHECK (version >= 1),
    definition jsonb NOT NULL CHECK (jsonb_typeof(definition) = 'object'),
    definition_sha256 char(64) NOT NULL CHECK (definition_sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (id, project_id),
    UNIQUE (suite_id, version),
    UNIQUE (suite_id, definition_sha256),
    FOREIGN KEY (suite_id, project_id) REFERENCES suites (id, project_id) ON DELETE CASCADE
);

-- The run's own job evaluates assertions once every case job has finished.
CREATE TABLE suite_runs (
    id uuid PRIMARY KEY CHECK (is_uuidv7(id)),
    project_id uuid NOT NULL,
    suite_version_id uuid NOT NULL,
    job_id uuid NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (id, project_id),
    FOREIGN KEY (suite_version_id, project_id)
        REFERENCES suite_versions (id, project_id) ON DELETE CASCADE,
    FOREIGN KEY (job_id, project_id) REFERENCES jobs (id, project_id)
);

-- Each case runs as its own re-execution job. Status stays NULL until the
-- suite run's job has evaluated the case's assertions.
CREATE TABLE case_results (
    suite_run_id uuid NOT NULL,
    project_id uuid NOT NULL,
    case_id text NOT NULL CHECK (case_id ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$'),
    position integer NOT NULL CHECK (position >= 0),
    -- Deleting a recording for privacy removes its re-executions and so the
    -- cases that ran them.
    reexecution_id uuid NOT NULL UNIQUE REFERENCES reexecution_requests(id) ON DELETE CASCADE,
    status text CHECK (status IN ('pass', 'fail', 'inconclusive', 'cancelled', 'error')),
    detail text CHECK (char_length(detail) <= 4096),
    PRIMARY KEY (suite_run_id, case_id),
    UNIQUE (suite_run_id, position),
    FOREIGN KEY (suite_run_id, project_id) REFERENCES suite_runs (id, project_id) ON DELETE CASCADE
);

ALTER TABLE suites ENABLE ROW LEVEL SECURITY;
ALTER TABLE suites FORCE ROW LEVEL SECURITY;
CREATE POLICY suites_project_isolation ON suites
    USING (project_id = nullif(current_setting('anvil.project_id', true), '')::uuid)
    WITH CHECK (project_id = nullif(current_setting('anvil.project_id', true), '')::uuid);

ALTER TABLE suite_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE suite_versions FORCE ROW LEVEL SECURITY;
CREATE POLICY suite_versions_project_isolation ON suite_versions
    USING (project_id = nullif(current_setting('anvil.project_id', true), '')::uuid)
    WITH CHECK (project_id = nullif(current_setting('anvil.project_id', true), '')::uuid);

ALTER TABLE suite_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE suite_runs FORCE ROW LEVEL SECURITY;
CREATE POLICY suite_runs_project_isolation ON suite_runs
    USING (project_id = nullif(current_setting('anvil.project_id', true), '')::uuid)
    WITH CHECK (project_id = nullif(current_setting('anvil.project_id', true), '')::uuid);

ALTER TABLE case_results ENABLE ROW LEVEL SECURITY;
ALTER TABLE case_results FORCE ROW LEVEL SECURITY;
CREATE POLICY case_results_project_isolation ON case_results
    USING (project_id = nullif(current_setting('anvil.project_id', true), '')::uuid)
    WITH CHECK (project_id = nullif(current_setting('anvil.project_id', true), '')::uuid);

INSERT INTO schema_migrations (version) VALUES ('0014_suites');

COMMIT;
