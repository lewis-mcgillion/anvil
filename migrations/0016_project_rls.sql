-- Copyright 2026 Anvil contributors
-- SPDX-License-Identifier: Apache-2.0

BEGIN;

-- A project row is visible to, and changeable by, only a transaction scoped to
-- that project, so a query that forgets its predicate cannot read or rewrite
-- another tenant's project (for example its retention window).
ALTER TABLE projects ENABLE ROW LEVEL SECURITY;
ALTER TABLE projects FORCE ROW LEVEL SECURITY;
CREATE POLICY projects_project_isolation ON projects
    USING (id = nullif(current_setting('anvil.project_id', true), '')::uuid)
    WITH CHECK (id = nullif(current_setting('anvil.project_id', true), '')::uuid);
-- Creating a project is not yet project-scoped: a new project has no scope.
-- The row stays invisible until a transaction is scoped to it.
CREATE POLICY projects_creation ON projects FOR INSERT
    WITH CHECK (true);

INSERT INTO schema_migrations (version) VALUES ('0016_project_rls');

COMMIT;
